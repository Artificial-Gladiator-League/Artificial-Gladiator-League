"""Runtime support for instant games: who is connected, auto-start, and the background sweep.

Presence is kept in this process (the WebSocket server is one daphne process, as in the Procfile).
The sweep runs as a background task inside that process, started lazily by the first consumer
that needs it, and is guarded by a short-lived cache lock so two sweeps never run at once.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .models import Game

log = logging.getLogger(__name__)

NO_SHOW_SECONDS = 60       # a matched player who never connects aborts the game
ABSENT_SECONDS = 20        # an ongoing game ends this long after a player left it (page or site)
SWEEP_INTERVAL = 5.0
_SWEEP_LOCK_KEY = "instant:sweep-lock"
_SWEEP_LOCK_TTL = 20

# ── Presence: game_id -> {user_id: open sockets} ───────────────────────────
_connected: dict[int, dict[int, int]] = {}
# game_id -> {user_id: time.monotonic() at which the player's last socket closed}
_absent: dict[int, dict[int, float]] = {}


def enter(game_id: int, user_id: int) -> None:
    users = _connected.setdefault(game_id, {})
    users[user_id] = users.get(user_id, 0) + 1
    gone = _absent.get(game_id)
    if gone is not None:
        gone.pop(user_id, None)
        if not gone:
            _absent.pop(game_id, None)


def leave(game_id: int, user_id: int) -> None:
    users = _connected.get(game_id)
    if not users or user_id not in users:
        return
    users[user_id] -= 1
    if users[user_id] <= 0:
        del users[user_id]
        _absent.setdefault(game_id, {})[user_id] = time.monotonic()
    if not users:
        _connected.pop(game_id, None)


def absent_seconds_left(game_id: int, user_id: int) -> float | None:
    """Seconds until the game ends because ``user_id`` is away; None if the player is not away."""
    since = _absent.get(game_id, {}).get(user_id)
    if since is None:
        return None
    return max(0.0, ABSENT_SECONDS - (time.monotonic() - since))


def present_ids(game_id: int) -> set[int]:
    return set(_connected.get(game_id, {}))


# ── Auto-start ─────────────────────────────────────────────────────────────
def start_if_ready(game_id: int) -> bool:
    """WAITING -> ONGOING for an instant game with both seats filled. True if this call started it."""
    with transaction.atomic():
        game = Game.objects.select_for_update().filter(pk=game_id).first()
        if (
            game is None or not game.is_instant_game or game.status != Game.Status.WAITING
            or game.white_id is None or game.black_id is None
        ):
            return False
        game.status = Game.Status.ONGOING
        fields = ["status"]
        if game.game_type == Game.GameType.ISHKUKA:
            game.last_move_at = timezone.now()  # nothing is dealt: White's clock starts now
            fields.append("last_move_at")
        game.save(update_fields=fields)
    return True


# ── Sweep ──────────────────────────────────────────────────────────────────
def _group_send(group: str, message: dict) -> None:
    layer = get_channel_layer()
    if layer is not None:
        async_to_sync(layer.group_send)(group, message)


def _abort_if(game_id: int, *, waiting: bool, reason: str) -> bool:
    """Abort an unfinished instant game with no result (no rating change). True if aborted."""
    with transaction.atomic():
        game = Game.objects.select_for_update().filter(pk=game_id, is_instant_game=True).first()
        if game is None or game.is_finished:
            return False
        if waiting and game.status != Game.Status.WAITING:
            return False
        if not waiting:
            if game.status != Game.Status.ONGOING or game.last_move_at is not None:
                return False
        game.status = Game.Status.ABORTED
        game.result = Game.Result.NONE
        game.winner = None
        game.result_reason = reason
        game.save(update_fields=["status", "result", "winner", "result_reason"])
    _group_send(f"game_{game_id}", {"type": "broadcast_game_cancelled"})
    from .instant_lobby import broadcast_removed
    broadcast_removed(game_id)
    return True


def _flag_if_expired(game_id: int, now) -> bool:
    """Finish an ongoing instant game whose side to move has run out of time. True if finished."""
    from . import israelis_family as fam
    from .consumers import GameConsumer

    with transaction.atomic():
        game = (
            Game.objects.select_related("white", "black", "winner")
            .select_for_update().filter(pk=game_id, is_instant_game=True).first()
        )
        if game is None or game.status != Game.Status.ONGOING or game.is_finished:
            return False
        if game.game_type == Game.GameType.ISHKUKA:
            expired = GameConsumer._ishkuka_flag_if_expired(game, now)
        else:
            state = fam.engine(game.game_type).load(game)
            expired = GameConsumer._israelis_flag_if_expired(game, state, now)
        if not expired:
            return False
        game.save()  # a guest game: no rating, stats or counters
    # Public view only: a Hold'em hand never goes through the channel layer.
    _group_send(f"game_{game_id}", {"type": "broadcast_state", "data": GameConsumer._build_state(game)})
    _group_send(f"game_{game_id}", {"type": "broadcast_game_over", "data": GameConsumer._build_game_over(game)})
    from .instant_lobby import broadcast_removed
    broadcast_removed(game_id)
    return True


def end_if_absent(game_id: int) -> bool:
    """End an ongoing instant game or Israelis / Hold'em human table once every player who left it has been away for ABSENT_SECONDS.

    One player away: that player forfeits (the other wins). Both away: an instant game is aborted
    with no result. A player who came back in time cancels it. True if this call ended the game.
    """
    from . import israelis_family as fam
    from .consumers import GameConsumer

    gone = _absent.get(game_id)
    if not gone:
        return False
    now = time.monotonic()
    if any(now - since < ABSENT_SECONDS for since in gone.values()):
        return False  # somebody's countdown is still running
    away = set(gone)
    with transaction.atomic():
        game = (
            Game.objects.select_related("white", "black", "winner")
            .select_for_update().filter(pk=game_id).first()
        )
        if game is None or game.status != Game.Status.ONGOING or game.is_finished:
            _absent.pop(game_id, None)
            return False
        # Instant games and Israelis / Hold'em human tables only (never a game the models play).
        if not (game.is_instant_game or (fam.is_family(game.game_type) and not fam.uses_models(game))):
            _absent.pop(game_id, None)
            return False
        seated = {game.white_id, game.black_id}
        away &= seated  # a former occupant of a seat (a joiner who left the table) is not in this game
        if not away:
            _absent.pop(game_id, None)
            return False
        if not (seated - away) <= present_ids(game_id):
            return False
        if seated <= away:
            if not game.is_instant_game:
                return False  # a regular table nobody is at keeps its state
            game.status = Game.Status.ABORTED
            game.result = Game.Result.NONE
            game.winner = None
            game.result_reason = "abandoned"
        elif game.white_id in away:
            game.status = Game.Status.BLACK_WINS
            game.result = Game.Result.BLACK_WIN
            game.winner = game.black
            game.result_reason = "opponent_left"
        else:
            game.status = Game.Status.WHITE_WINS
            game.result = Game.Result.WHITE_WIN
            game.winner = game.white
            game.result_reason = "opponent_left"
        game.save()
    _absent.pop(game_id, None)
    # Public view only: a Hold'em hand never goes through the channel layer.
    _group_send(f"game_{game_id}", {"type": "broadcast_state", "data": GameConsumer._build_state(game)})
    _group_send(f"game_{game_id}", {"type": "broadcast_game_over", "data": GameConsumer._build_game_over(game)})
    from .instant_lobby import broadcast_removed
    if game.is_instant_game:  # regular tables leave the lobby lists through the consumers' game-over broadcast
        broadcast_removed(game_id)
    return True


def sweep_once() -> dict:
    """One pass. No-op if another sweep holds the lock. Never raises."""
    token = secrets.token_hex(8)
    if not cache.add(_SWEEP_LOCK_KEY, token, timeout=_SWEEP_LOCK_TTL):
        return {}
    done = {"no_show": 0, "not_dealt": 0, "timeout": 0, "abandoned": 0}
    try:
        now = timezone.now()
        cutoff = now - timedelta(seconds=NO_SHOW_SECONDS)

        for pk in list(
            Game.objects.filter(is_instant_game=True, status=Game.Status.WAITING, timestamp__lt=cutoff)
            .values_list("pk", flat=True)
        ):
            if _abort_if(pk, waiting=True, reason="no_show"):
                done["no_show"] += 1

        for pk in list(
            Game.objects.filter(is_instant_game=True, status=Game.Status.ONGOING)
            .values_list("pk", flat=True)
        ):
            if end_if_absent(pk):
                done["abandoned"] += 1
                continue
            if present_ids(pk):
                continue  # a player is here: their client asks for the clock check
            game = Game.objects.filter(pk=pk).only("last_move_at", "timestamp").first()
            if game is None:
                continue
            if game.last_move_at is None:
                # never dealt (nobody asked for the draft): give up after the same grace period
                if game.timestamp < cutoff and _abort_if(pk, waiting=False, reason="not_dealt"):
                    done["not_dealt"] += 1
            elif _flag_if_expired(pk, now):
                done["timeout"] += 1

        for pk in list(_absent):  # regular Israelis / Hold'em tables whose player stayed away
            if end_if_absent(pk):
                done["abandoned"] += 1

        from apps.users.guest_lifecycle import delete_abandoned_guest_israelis_games
        delete_abandoned_guest_israelis_games()  # games that ended after both guests had left
    except Exception:
        log.exception("Instant sweep failed")
    finally:
        if cache.get(_SWEEP_LOCK_KEY) == token:
            cache.delete(_SWEEP_LOCK_KEY)
    return done


_task: asyncio.Task | None = None


async def _run() -> None:
    while True:
        try:
            await database_sync_to_async(sweep_once, thread_sensitive=False)()
        except Exception:
            log.exception("Instant sweep loop error")
        await asyncio.sleep(SWEEP_INTERVAL)


def ensure_running() -> None:
    """Start the sweep loop in the running event loop if it is not running yet (idempotent)."""
    global _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _task is not None and not _task.done() and _task.get_loop() is loop:
        return
    _task = loop.create_task(_run())
