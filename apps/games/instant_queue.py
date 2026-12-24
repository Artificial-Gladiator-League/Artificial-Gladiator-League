"""Quick-pairing queue and friend invites for instant guests (Human vs Human, Israelis / Israelis Hold'em
/ Ishkuka).

The queue and the invites live in the shared Django cache and every change is made under one short cache
lock, so pairing is atomic even with several processes. The functions here are synchronous (cache and
database); async callers run them with ``database_sync_to_async``.

An invite is a secret link for one friend: its creator waits on the invite page (which refreshes ``seen``,
like a queue entry), and the first other guest to accept while the creator is there gets the game.
"""
from __future__ import annotations

import logging
import random
import secrets
import time
from contextlib import contextmanager

from django.core.cache import cache
from django.db.models import Q

from .models import Game

log = logging.getLogger(__name__)

GAME_TYPES = ("israelis", "israelis_holdem", "ishkuka")
TIME_CONTROL = "10+0"  # fixed for quick pairing; an invite's creator picks it
# A waiting entry is refreshed by its socket; one that is not refreshed any more is dropped.
STALE_SECONDS = 45
INVITE_SECONDS = 600  # an unused invite link expires after this long
_INVITE_KEEP_SECONDS = 3600  # a closed link is remembered this long, to say why it is closed
_LOCK_KEY = "instant:queue-lock"
_LOCK_TTL = 10
_LOCK_WAIT = 5.0
_QUEUE_TTL = 3600


class QueueBusy(Exception):
    """The queue lock could not be taken in time."""


def _queue_key(game_type: str) -> str:
    return f"instant:queue:{game_type}"


@contextmanager
def _lock():
    token = secrets.token_hex(8)
    deadline = time.monotonic() + _LOCK_WAIT
    while not cache.add(_LOCK_KEY, token, timeout=_LOCK_TTL):
        if time.monotonic() > deadline:
            raise QueueBusy
        time.sleep(0.02)
    try:
        yield
    finally:
        if cache.get(_LOCK_KEY) == token:
            cache.delete(_LOCK_KEY)


def _load(game_type: str, now: float) -> list[dict]:
    entries = cache.get(_queue_key(game_type)) or []
    return [e for e in entries if now - e["at"] <= STALE_SECONDS]


def _save(game_type: str, entries: list[dict]) -> None:
    cache.set(_queue_key(game_type), entries, timeout=_QUEUE_TTL)


def _unfinished_game(user_id: int):
    return (
        Game.objects.filter(is_instant_game=True)
        .filter(Q(white_id=user_id) | Q(black_id=user_id))
        .exclude(status__in=list(Game.TERMINAL_STATUSES))
        .only("pk")
        .first()
    )


def _create_game(first_id: int, second_id: int, game_type: str, time_control: str = TIME_CONTROL) -> Game:
    from . import ishkuka_engine as ishkuka
    from . import israelis_engine as isr
    from . import israelis_holdem_engine as holdem

    white_id, black_id = (first_id, second_id) if random.random() < 0.5 else (second_id, first_id)
    # Human table: the undealt STARTING_FEN, never AI_STARTING_FEN (no model plays).
    fen = {
        Game.GameType.ISRAELIS: isr.STARTING_FEN,
        Game.GameType.ISRAELIS_HOLDEM: holdem.STARTING_FEN,
        Game.GameType.ISHKUKA: ishkuka.STARTING_FEN,
    }[game_type]
    minutes, increment = (int(part) for part in time_control.split("+"))
    return Game.objects.create(
        white_id=white_id, black_id=black_id, host=None,
        game_type=game_type, current_fen=fen,
        time_control=time_control, white_time=minutes * 60.0, black_time=minutes * 60.0,
        increment=increment, status=Game.Status.WAITING,
        is_guest_game=True, is_instant_game=True,
    )


def join(user_id: int, game_type: str) -> dict:
    """Queue ``user_id`` or pair it with the oldest waiting guest. Safe to call again as a heartbeat.

    Returns one of:
      {"status": "queued", "game_type": ...}   waiting (possibly in the other game type's queue)
      {"status": "in_game", "game_id": ...}    already in an unfinished instant game
      {"status": "matched", "game_id", "white_id", "black_id"}
    """
    if game_type not in GAME_TYPES:
        raise ValueError(game_type)
    with _lock():
        now = time.time()
        queues = {gt: _load(gt, now) for gt in GAME_TYPES}

        for gt, entries in queues.items():  # already waiting: refresh (one queue at a time)
            for entry in entries:
                if entry["uid"] == user_id:
                    entry["at"] = now
                    _save(gt, entries)
                    return {"status": "queued", "game_type": gt}

        current = _unfinished_game(user_id)
        if current is not None:
            return {"status": "in_game", "game_id": current.pk}

        entries = queues[game_type]
        while entries:
            opponent = entries.pop(0)
            if opponent["uid"] == user_id:
                continue  # never pair a guest with themselves
            if _unfinished_game(opponent["uid"]) is not None:
                continue
            try:
                game = _create_game(user_id, opponent["uid"], game_type)
            except Exception:
                log.warning("Instant pairing: could not create a game for %s/%s", user_id, opponent["uid"], exc_info=True)
                continue  # e.g. the waiting guest was deleted
            _save(game_type, entries)
            return {
                "status": "matched", "game_id": game.pk,
                "white_id": game.white_id, "black_id": game.black_id,
            }

        entries.append({"uid": user_id, "at": now})
        _save(game_type, entries)
        return {"status": "queued", "game_type": game_type, "new": True}


def waiting_entries() -> list[dict]:
    """Guests currently waiting for a pairing (fresh entries only), oldest first. Read-only."""
    now = time.time()
    out = [
        {"uid": e["uid"], "game_type": gt, "at": e["at"]}
        for gt in GAME_TYPES for e in _load(gt, now)
    ]
    return sorted(out, key=lambda e: e["at"])


def cancel(user_id: int) -> bool:
    """Remove ``user_id`` from every queue. True if it was waiting."""
    with _lock():
        return _drop_from_queues({user_id}, time.time())


def _drop_from_queues(user_ids: set, now: float) -> bool:
    """The caller holds the lock."""
    removed = False
    for gt in GAME_TYPES:
        entries = _load(gt, now)
        kept = [e for e in entries if e["uid"] not in user_ids]
        if len(kept) != len(entries):
            removed = True
            _save(gt, kept)
    return removed


# ── Friend invites ─────────────────────────────
def _invite_key(token: str) -> str:
    return f"instant:invite:{token}"


def _host_key(user_id: int) -> str:
    return f"instant:invite-host:{user_id}"


def _save_invite(token: str, invite: dict) -> None:
    cache.set(_invite_key(token), invite, timeout=_INVITE_KEEP_SECONDS)


def get_invite(token: str) -> dict | None:
    """The invite with its status now: "open", "used", "cancelled" or "expired". None if unknown."""
    invite = cache.get(_invite_key(token))
    if invite is not None and invite["status"] == "open" and time.time() >= invite["expires_at"]:
        invite["status"] = "expired"
    return invite


def _invited(token: str, invite: dict) -> dict:
    return {
        "status": "invited", "token": token, "game_type": invite["game_type"],
        "time_control": invite["time_control"],
        "seconds_left": max(0, int(invite["expires_at"] - time.time())),
    }


def create_invite(user_id: int, game_type: str, time_control: str) -> dict:
    """A new link for ``user_id``; its earlier open link stops working.

    Returns "invited" (token, seconds_left, ...) or "in_game" (game_id)."""
    if game_type not in GAME_TYPES:
        raise ValueError(game_type)
    with _lock():
        current = _unfinished_game(user_id)
        if current is not None:
            return {"status": "in_game", "game_id": current.pk}
        old_token = cache.get(_host_key(user_id))
        old = get_invite(old_token) if old_token else None
        if old is not None and old["status"] == "open":
            _save_invite(old_token, {**old, "status": "cancelled"})
        now = time.time()
        token = secrets.token_urlsafe(16)
        invite = {
            "host": user_id, "game_type": game_type, "time_control": time_control,
            "expires_at": now + INVITE_SECONDS, "seen": now, "status": "open", "game_id": None,
        }
        _save_invite(token, invite)
        cache.set(_host_key(user_id), token, timeout=_INVITE_KEEP_SECONDS)
        return _invited(token, invite)


def watch_invite(user_id: int, token: str) -> dict:
    """The creator is on the waiting page. Returns "invited", "in_game" (accepted), "cancelled" or "expired"."""
    with _lock():
        invite = get_invite(token)
        if invite is None or invite["host"] != user_id:
            return {"status": "expired"}
        if invite["status"] == "used":
            return {"status": "in_game", "game_id": invite["game_id"]}
        if invite["status"] != "open":
            return {"status": invite["status"]}
        invite["seen"] = time.time()
        _save_invite(token, invite)
        return _invited(token, invite)


def leave_invite(user_id: int, token: str) -> None:
    """The creator left the waiting page: the link stays, but cannot be accepted until they are back."""
    with _lock():
        invite = get_invite(token)
        if invite is not None and invite["host"] == user_id and invite["status"] == "open":
            _save_invite(token, {**invite, "seen": 0})


def cancel_invite(user_id: int, token: str) -> bool:
    with _lock():
        invite = get_invite(token)
        if invite is None or invite["host"] != user_id or invite["status"] != "open":
            return False
        _save_invite(token, {**invite, "status": "cancelled"})
        return True


def accept_invite(user_id: int, token: str) -> dict:
    """Use the link. Only "matched" (same shape as ``join``) consumes it.

    Other results: "own", "used", "cancelled", "expired", "away" (the creator is not on the waiting page),
    "busy" (the creator is in another game) and "in_game" (the friend is)."""
    with _lock():
        now = time.time()
        invite = get_invite(token)
        if invite is None:
            return {"status": "expired"}
        if invite["host"] == user_id:
            return {"status": "own"}
        current = _unfinished_game(user_id)
        if invite["status"] == "used":
            if current is not None and current.pk == invite["game_id"]:
                return {"status": "in_game", "game_id": current.pk}  # the friend came back to the link
            return {"status": "used"}
        if invite["status"] != "open":
            return {"status": invite["status"]}
        if current is not None:
            return {"status": "in_game", "game_id": current.pk}
        if now - invite["seen"] > STALE_SECONDS:
            return {"status": "away"}
        if _unfinished_game(invite["host"]) is not None:
            return {"status": "busy"}
        game = _create_game(invite["host"], user_id, invite["game_type"], invite["time_control"])
        _save_invite(token, {**invite, "status": "used", "game_id": game.pk})
        _drop_from_queues({invite["host"], user_id}, now)
        return {"status": "matched", "game_id": game.pk, "white_id": game.white_id, "black_id": game.black_id}
