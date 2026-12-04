"""Quick-pairing queue for instant guests (Human vs Human, Israelis / Israelis Hold'em).

The queue lives in the shared Django cache and every change is made under one short cache lock,
so pairing is atomic even with several processes. The functions here are synchronous (cache and
database); async callers run them with ``database_sync_to_async``.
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

GAME_TYPES = ("israelis", "israelis_holdem")
TIME_CONTROL = "10+0"  # fixed for instant games
BASE_SECONDS = 600.0
INCREMENT_SECONDS = 0
# A waiting entry is refreshed by its socket; one that is not refreshed any more is dropped.
STALE_SECONDS = 45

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


def _create_game(first_id: int, second_id: int, game_type: str) -> Game:
    from . import israelis_engine as isr
    from . import israelis_holdem_engine as holdem

    white_id, black_id = (first_id, second_id) if random.random() < 0.5 else (second_id, first_id)
    # Human table: the undealt STARTING_FEN, never AI_STARTING_FEN (no model plays).
    fen = holdem.STARTING_FEN if game_type == Game.GameType.ISRAELIS_HOLDEM else isr.STARTING_FEN
    return Game.objects.create(
        white_id=white_id, black_id=black_id, host=None,
        game_type=game_type, current_fen=fen,
        time_control=TIME_CONTROL, white_time=BASE_SECONDS, black_time=BASE_SECONDS,
        increment=INCREMENT_SECONDS, status=Game.Status.WAITING,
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
        now = time.time()
        removed = False
        for gt in GAME_TYPES:
            entries = _load(gt, now)
            kept = [e for e in entries if e["uid"] != user_id]
            if len(kept) != len(entries):
                removed = True
                _save(gt, kept)
        return removed
