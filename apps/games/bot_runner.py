# ──────────────────────────────────────────────
# apps/games/bot_runner.py
#
# Game-loop orchestrator for AI-vs-AI games.
#
# Each side is a saved fighter version that was pinned to the game when the
# side joined (Game.white_fighter / Game.black_fighter). The fighter only
# scores the legal moves the rule engines give it (apps.skills.live), so it
# can never play an illegal move and no user code is ever run.
#
#   Chess rules        → chess_engine.py
#   Breakthrough rules → breakthrough_engine.py
#   Israelis rules     → israelis_engine.py / israelis_holdem_engine.py
# ──────────────────────────────────────────────
from __future__ import annotations

import logging
import time

import chess

log = logging.getLogger(__name__)

# Delay between moves so WS spectators can follow along (seconds).
MOVE_DELAY = 0.15


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Move dispatch
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _get_bot_move(game_type: str, fen: str, player: str, fighter, ply: int = 0) -> tuple[str | None, float]:
    """Ask a fighter version for one chess or Breakthrough move.

    Returns ``(move, elapsed_seconds)``, or ``(None, 0.0)`` if the fighter cannot answer.
    """
    from apps.skills import live

    started = time.monotonic()
    try:
        move = live.choose_move(fighter, game_type, fen, player, ply=ply)
    except Exception:
        log.exception("[FAIL] fighter could not choose a move - game_type=%s", game_type)
        return None, 0.0
    return move, time.monotonic() - started


class _BotHandle:
    """Pairs a pinned fighter version with a game type."""

    def __init__(self, fighter, game_type: str = "chess"):
        self.fighter = fighter
        self.game_type = game_type

    def get_move(self, fen: str, *, time_left=None, opponent_time=None, ply: int = 0) -> tuple[str | None, float]:
        if self.game_type == "breakthrough":
            parts = fen.strip().split()
            player = parts[1] if len(parts) >= 2 else "w"
        else:
            player = "w" if chess.Board(fen).turn == chess.WHITE else "b"
        return _get_bot_move(self.game_type, fen, player, self.fighter, ply=ply)


def load_bot(fighter, game_type: str = "chess") -> _BotHandle | None:
    """Return a bot handle for a pinned fighter version, or None when the side has none."""
    if fighter is None:
        return None
    return _BotHandle(fighter, game_type)


def get_bot_move(bot, fen: str, time_left: float = None, opponent_time: float = None,
                 ply: int = 0) -> tuple[str | None, float]:
    """Call the bot handle's get_move and return ``(move, elapsed)``, or ``(None, 0.0)``."""
    if bot is None:
        return None, 0.0
    try:
        move, elapsed = bot.get_move(fen, time_left=time_left, opponent_time=opponent_time, ply=ply)
        return (move if isinstance(move, str) else None), elapsed
    except Exception:
        log.exception("[FAIL] Bot raised an exception during get_move()")
        return None, 0.0


def compute_thinking_delay(
    elapsed: float,
    target_seconds: float,
    *,
    max_overrun: float = 5.0,
    label: str | None = None,
) -> float:
    """Return seconds to sleep to reach target_seconds (0.0 if already met).
    Logs a warning when the move overran. Does NOT sleep — caller decides how."""
    remaining = target_seconds - elapsed
    if remaining > 0:
        return remaining
    if elapsed > target_seconds + max_overrun:
        log.warning("[thinking-time] %s target=%.2fs actual=%.2fs (severe overrun)", label, target_seconds, elapsed)
    elif elapsed > target_seconds:
        log.warning("[thinking-time] %s target=%.2fs actual=%.2fs (overrun)", label, target_seconds, elapsed)
    return 0.0


def enforce_thinking_time(
    elapsed: float,
    target_seconds: float,
    *,
    max_overrun: float = 5.0,
    label: str | None = None,
) -> None:
    """Blocking wrapper for sync tournament loops (run in dedicated threads, not the Channels pool)."""
    time.sleep(compute_thinking_delay(elapsed, target_seconds, max_overrun=max_overrun, label=label))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Standalone full-game runner (used by tournaments)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def run_bot_game(game_id: int) -> None:
    """Play an entire game between two fighters (blocking / synchronous).

    Detects the game type and delegates to the correct runner. Designed to be called from a background
    thread so it doesn't block the request cycle. Broadcasts state via the channel layer after every move
    so WebSocket spectators see live updates.
    """
    from apps.games.models import Game

    try:
        game = Game.objects.select_related("white", "black", "white_fighter", "black_fighter").get(pk=game_id)
    except Game.DoesNotExist:
        log.error("run_bot_game: Game %s not found", game_id)
        return

    if game.is_finished:
        return

    if game.game_type == Game.GameType.BREAKTHROUGH:
        _run_breakthrough_game(game)
    elif game.game_type in (Game.GameType.ISRAELIS, Game.GameType.ISRAELIS_HOLDEM):
        _run_israelis_game(game)
    else:
        _run_chess_game(game)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Chess game loop
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _run_chess_game(game) -> None:
    from django.utils import timezone
    from apps.games.models import Game
    from apps.games.chess_engine import (
        make_move, apply_increment, apply_time_spent,
        resolve_armageddon_draw,
    )

    group_name = f"game_{game.pk}"
    white_fighter = game.fighter_for("white")
    black_fighter = game.fighter_for("black")

    log.info("[game %s] ===== CHESS GAME START ===== white=%s black=%s", game.pk,
             game.white.username if game.white else '?', game.black.username if game.black else '?')

    if not white_fighter or not black_fighter:
        log.error("[FAIL] run_bot_game: a side has no fighter in game %s", game.pk)
        _forfeit_game(game, "white" if not white_fighter else "black")
        return

    while not game.is_finished:
        turn_started = time.monotonic()  # wall-clock start of this whole turn
        try:
            game.refresh_from_db()
        except Game.DoesNotExist:
            log.info("run_bot_game: Game %s was deleted, stopping.", game.pk)
            return
        if game.is_finished:
            break

        board = game.board()
        moving_color = board.turn

        if moving_color == chess.WHITE:
            fighter, forfeit_color, player = white_fighter, "white", "w"
        else:
            fighter, forfeit_color, player = black_fighter, "black", "b"

        # Apply elapsed time
        now = timezone.now()
        if game.last_move_at:
            elapsed = (now - game.last_move_at).total_seconds()
            apply_time_spent(game, moving_color, elapsed)
            if game.is_finished:
                _save_unless_finished(game)
                _broadcast_game_over(group_name, game)
                break

        uci, move_elapsed = _get_bot_move("chess", game.current_fen, player, fighter, ply=len(game.move_list))
        if not uci:
            log.warning("[FAIL] Bot (%s) failed to produce a move in game %s", forfeit_color, game.pk)
            _forfeit_game(game, forfeit_color)
            _broadcast_game_over(group_name, game)
            break

        ok, err = make_move(game, uci)
        if not ok:
            log.warning("[FAIL] Bot (%s) made illegal move %s in game %s: %s", forfeit_color, uci, game.pk, err)
            _forfeit_game(game, forfeit_color)
            _broadcast_game_over(group_name, game)
            break

        move_count = len(game.move_list) if hasattr(game, 'move_list') else '?'
        log.info("[game %s] Move #%s: %s played %s | white_time=%.1f black_time=%.1f",
                 game.pk, move_count, forfeit_color, uci, game.white_time, game.black_time)

        apply_increment(game, moving_color)
        game.last_move_at = now

        if not game.is_finished:
            game.status = Game.Status.ONGOING

        if game.is_finished:
            if game.armageddon_of is not None and game.result == Game.Result.DRAW:
                resolve_armageddon_draw(game)
            if _save_unless_finished(game):
                _broadcast_state(group_name, game)
            _broadcast_game_over(group_name, game)
        else:
            if not _save_unless_finished(game):
                _broadcast_game_over(group_name, game)
                break
            target_secs = game.white_thinking_seconds if moving_color == chess.WHITE else game.black_thinking_seconds
            enforce_thinking_time(time.monotonic() - turn_started, max(target_secs, MOVE_DELAY), label=forfeit_color)
            _broadcast_state(group_name, game)

    log.info("[game %s] ===== CHESS GAME END - result=%s reason=%s =====",
             game.pk, game.result, getattr(game, 'result_reason', ''))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Breakthrough game loop
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _run_breakthrough_game(game) -> None:
    from django.utils import timezone
    from apps.games.models import Game
    from apps.games import breakthrough_engine as bt

    group_name = f"game_{game.pk}"
    white_fighter = game.fighter_for("white")
    black_fighter = game.fighter_for("black")

    log.info("[game %s] ===== BREAKTHROUGH GAME START ===== white=%s black=%s", game.pk,
             game.white.username if game.white else '?', game.black.username if game.black else '?')

    if not white_fighter or not black_fighter:
        log.error("[FAIL] run_bot_game: a side has no fighter in Breakthrough game %s", game.pk)
        _forfeit_game(game, "white" if not white_fighter else "black")
        return

    while not game.is_finished:
        turn_started = time.monotonic()  # wall-clock start of this whole turn
        try:
            game.refresh_from_db()
        except Game.DoesNotExist:
            log.info("run_bot_game: Breakthrough game %s was deleted, stopping.", game.pk)
            return
        if game.is_finished:
            break

        parts = game.current_fen.strip().split()
        turn = parts[1] if len(parts) >= 2 else bt.WHITE
        forfeit_color = "white" if turn == bt.WHITE else "black"
        fighter = white_fighter if turn == bt.WHITE else black_fighter

        # Apply elapsed time
        now = timezone.now()
        if game.last_move_at:
            elapsed = (now - game.last_move_at).total_seconds()
            bt.apply_time_spent(game, turn, elapsed)
            if game.is_finished:
                _save_unless_finished(game)
                _broadcast_game_over(group_name, game)
                break

        uci, move_elapsed = _get_bot_move("breakthrough", game.current_fen, turn, fighter, ply=len(game.move_list))
        if not uci:
            log.warning("[FAIL] Bot (%s) failed to produce a move in Breakthrough game %s", forfeit_color, game.pk)
            _forfeit_game(game, forfeit_color)
            _broadcast_game_over(group_name, game)
            break

        ok, err = bt.make_move(game, uci)
        if not ok:
            log.warning("[FAIL] Bot (%s) made illegal move %s in Breakthrough game %s: %s",
                        forfeit_color, uci, game.pk, err)
            _forfeit_game(game, forfeit_color)
            _broadcast_game_over(group_name, game)
            break

        move_count = len(game.move_list) if hasattr(game, 'move_list') else '?'
        log.info("[game %s] Move #%s: %s played %s | white_time=%.1f black_time=%.1f",
                 game.pk, move_count, forfeit_color, uci, game.white_time, game.black_time)

        bt.apply_increment(game, turn)
        game.last_move_at = now

        if not game.is_finished:
            game.status = Game.Status.ONGOING

        if game.is_finished:
            if _save_unless_finished(game):
                _broadcast_state(group_name, game)
            _broadcast_game_over(group_name, game)
        else:
            if not _save_unless_finished(game):
                _broadcast_game_over(group_name, game)
                break
            target_secs = game.white_thinking_seconds if turn == bt.WHITE else game.black_thinking_seconds
            enforce_thinking_time(time.monotonic() - turn_started, max(target_secs, MOVE_DELAY), label=forfeit_color)
            _broadcast_state(group_name, game)

    log.info("[game %s] ===== BREAKTHROUGH GAME END - result=%s reason=%s =====",
             game.pk, game.result, getattr(game, 'result_reason', ''))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Israelis game loop
#
#  One step = the server's random tile draft, or one whole
#  fighter turn (tile, each checker move, then Done — pressed
#  automatically by the platform). Shared by the tournament
#  runner below and the lobby loop in consumers.GameConsumer.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def israelis_bot_step(game_pk: int) -> dict:
    """Play one step of an Israelis AI game (blocking).

    Returns ``{"already_finished": True}``, ``{"forfeit_color": "white"|"black"}`` or
    ``{"game": game, "frames": [(current_fen, move_list), ...], "played": bool, "color": "w"|"b"}``
    where *frames* are the positions after each action (for step-by-step broadcasts) and *played* says
    that a fighter moved (False for the server's own deal).
    """
    from django.db import transaction
    from django.utils import timezone
    from apps.games.models import Game
    from apps.games import israelis_family as fam
    from apps.skills import live

    related = ("white", "black", "white_fighter", "black_fighter")
    game = Game.objects.select_related(*related).get(pk=game_pk)
    if game.is_finished:
        return {"already_finished": True}
    game_type = game.game_type
    isr = fam.engine(game_type)  # Israelis or Hold'em engine: same action API
    undealt = "deal" if fam.is_holdem(game_type) else "selection"
    state = isr.load(game)

    if state["phase"] == undealt:
        with transaction.atomic():
            game = Game.objects.select_related(*related).select_for_update().get(pk=game_pk)
            if game.is_finished:
                return {"already_finished": True}
            isr.make_action(game, isr.WHITE, "draft_auto")
            game.last_move_at = timezone.now()  # the first mover's clock starts after the deal
            game.status = Game.Status.ONGOING
            game.save()
        return {"game": game, "frames": [(game.current_fen, list(game.move_list))], "played": False,
                "color": isr.load(game)["turn"]}

    color = state["turn"]
    forfeit_color = "white" if color == isr.WHITE else "black"
    fighter = game.fighter_for(forfeit_color)
    if not fighter:
        log.error("[FAIL] Israelis game %s: no fighter for %s", game_pk, forfeit_color)
        return {"forfeit_color": forfeit_color}

    try:
        actions = live.play_israelis_turn(fighter, game_type, state)
    except Exception:
        log.exception("[FAIL] fighter could not play a turn in Israelis game %s", game_pk)
        actions = None
    if actions is None:
        log.warning("[FAIL] Bot (%s) failed to produce a turn in Israelis game %s", forfeit_color, game_pk)
        return {"forfeit_color": forfeit_color}

    end = timezone.now()
    with transaction.atomic():
        game = Game.objects.select_related(*related).select_for_update().get(pk=game_pk)
        if game.is_finished:
            return {"already_finished": True}
        if game.last_move_at:
            isr.apply_time_spent(game, color, (end - game.last_move_at).total_seconds())
            if game.is_finished:
                game.save()
                return {"game": game, "frames": [], "played": True, "color": color}
        frames = []
        for action, data in actions:
            ok, err = isr.make_action(game, color, action, data)
            if not ok:
                log.warning("[FAIL] Bot (%s) illegal Israelis action %s %s in game %s: %s",
                            forfeit_color, action, data, game_pk, err)
                return {"forfeit_color": forfeit_color}
            frames.append((game.current_fen, list(game.move_list)))
            if game.is_finished:
                break
        if not game.is_finished:
            isr.apply_increment(game, color)
            game.status = Game.Status.ONGOING
        game.last_move_at = end
        game.save()
    return {"game": game, "frames": frames, "played": True, "color": color}


def _run_israelis_game(game) -> None:
    import copy
    from apps.games import israelis_engine as isr

    group_name = f"game_{game.pk}"
    log.info("[game %s] ===== ISRAELIS GAME START =====", game.pk)

    while True:
        turn_started = time.monotonic()
        result = israelis_bot_step(game.pk)
        if result.get("already_finished"):
            break
        if result.get("forfeit_color"):
            game.refresh_from_db()
            _forfeit_game(game, result["forfeit_color"])
            _broadcast_game_over(group_name, game)
            break
        game = result["game"]
        frames = result["frames"]
        for fen, moves in frames[:-1]:  # show the tile and every checker move, one by one
            frame = copy.copy(game)
            frame.current_fen, frame.move_list = fen, moves
            _broadcast_state(group_name, frame)
            time.sleep(MOVE_DELAY * 2)
        _broadcast_state(group_name, game)
        if game.is_finished:
            _broadcast_game_over(group_name, game)
            break
        if result["played"]:
            target = game.white_thinking_seconds if result["color"] == isr.WHITE else game.black_thinking_seconds
            enforce_thinking_time(time.monotonic() - turn_started, max(target, MOVE_DELAY), label=result["color"])

    log.info("[game %s] ===== ISRAELIS GAME END - result=%s reason=%s =====",
             game.pk, game.result, getattr(game, 'result_reason', ''))


def _save_unless_finished(game) -> bool:
    """Save the state the bot just played, unless the game was finished meanwhile (a disqualification, a resignation).

    The bot thinks for seconds with an old copy of the game: a plain ``save()`` would overwrite the stored result.
    The row is locked and checked first. False means the game was already over: nothing is written and ``game`` now
    holds the stored result."""
    from django.db import transaction
    from apps.games.models import Game

    with transaction.atomic():
        status = Game.objects.select_for_update().filter(pk=game.pk).values_list("status", flat=True).first()
        if status not in Game.TERMINAL_STATUSES:
            game.save()
            return True
    game.refresh_from_db()
    return False


def _forfeit_game(game, forfeit_color: str) -> None:
    """Mark a game as forfeited due to bot error (never over a result that is already stored)."""
    from apps.games.models import Game

    if forfeit_color == "white":
        game.status = Game.Status.BLACK_WINS
        game.result = Game.Result.BLACK_WIN
        game.result_reason = "bot_error"
        game.winner = game.black
    else:
        game.status = Game.Status.WHITE_WINS
        game.result = Game.Result.WHITE_WIN
        game.result_reason = "bot_error"
        game.winner = game.white
    _save_unless_finished(game)


def _israelis_payload(game, viewer=None) -> dict:
    """Israelis / Hold'em board view + clock fields (same as GameConsumer's game_state); {} otherwise.
    Group broadcasts use viewer=None: no Hold'em hand ever goes through the channel layer."""
    from apps.games.consumers import GameConsumer
    return GameConsumer._israelis_payload(game, viewer)


def _broadcast_state(group_name: str, game) -> None:
    """Send game state to the channel group (best-effort)."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        if game.game_type == "israelis_holdem":
            # Public view only (no hands, no raw fen / move_list); players get their own view
            # from their consumer. Tournament spectators get the same public payload.
            from apps.games.consumers import GameConsumer
            data = GameConsumer._build_state(game)
            async_to_sync(channel_layer.group_send)(group_name, {"type": "broadcast_state", "data": data})
            if game.is_tournament_game and game.tournament_match_id:
                async_to_sync(channel_layer.group_send)(f"match_{game.tournament_match_id}", {
                    "type": "match_move",
                    "data": {"type": "israelis_state", **data},
                })
            return

        last_move = game.move_list[-1] if game.move_list else None
        san_move_list = []
        replay = chess.Board()
        for uci in game.move_list:
            try:
                move_obj = chess.Move.from_uci(uci)
                san_move_list.append(replay.san(move_obj))
                replay.push(move_obj)
            except Exception:
                san_move_list = game.move_list
                break
        payload = {
            "type": "broadcast_state",
            "data": {
                "type": "game_state",
                "game_id": game.pk,
                "fen": game.current_fen,
                "last_move": last_move,
                "move_list": game.move_list,
                "san_move_list": san_move_list,
                "white": game.white.username if game.white else "?",
                "white_elo": game.white.elo if game.white else 0,
                "black": game.black.username if game.black else "?",
                "black_elo": game.black.elo if game.black else 0,
                "white_time": round(game.white_time, 1),
                "black_time": round(game.black_time, 1),
                "increment": game.increment,
                "turn": game.turn_color,
                "status": game.status,
                "result": game.result,
                "time_control": game.time_control,
                "is_armageddon": game.armageddon_of_id is not None,
                "game_type": game.game_type,
                **_israelis_payload(game),
            },
        }
        async_to_sync(channel_layer.group_send)(group_name, payload)

        # Also broadcast to the tournament match group so spectators
        # watching via LiveMatchConsumer receive live updates.
        if game.is_tournament_game and game.tournament_match_id and game.game_type == "israelis":
            # Israelis: one turn is several actions (tile, moves, Done) — send the board view.
            async_to_sync(channel_layer.group_send)(f"match_{game.tournament_match_id}", {
                "type": "match_move",
                "data": {"type": "israelis_state", **payload["data"]},
            })
        elif game.is_tournament_game and game.tournament_match_id:
            match_group = f"match_{game.tournament_match_id}"
            is_chess = game.game_type == "chess"
            if last_move and len(last_move) >= 4:
                if is_chess:
                    # Compute SAN and move metadata for the tournament view (chess only)
                    board = chess.Board()
                    for uci in game.move_list[:-1]:
                        board.push_uci(uci)
                    move_obj = chess.Move.from_uci(last_move)
                    san = board.san(move_obj)
                    color = "white" if board.turn == chess.WHITE else "black"
                    board.push(move_obj)
                    is_check = board.is_check()
                else:
                    # Breakthrough: no SAN notation, derive color from FEN turn field
                    parts = game.current_fen.strip().split()
                    # turn field reflects the side that just moved (before the move was applied)
                    color = "white" if (len(parts) < 2 or parts[1] == "b") else "black"
                    san = last_move
                    is_check = False

                async_to_sync(channel_layer.group_send)(match_group, {
                    "type": "match_move",
                    "data": {
                        "type": "move",
                        "fen": game.current_fen,
                        "lastMove": [last_move[:2], last_move[2:4]],
                        "san": san,
                        "color": color,
                        "check": is_check,
                    },
                })
            async_to_sync(channel_layer.group_send)(match_group, {
                "type": "clock_sync",
                "data": {
                    "type": "clock",
                    "white": round(game.white_time, 1),
                    "black": round(game.black_time, 1),
                    "active": game.turn_color,
                },
            })
    except Exception:
        log.debug("Could not broadcast state for game %s", game.pk, exc_info=True)


def _broadcast_game_over(group_name: str, game) -> None:
    """Send game-over event to the channel group (best-effort)."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        payload = {
            "type": "broadcast_game_over",
            "data": {
                "type": "game_over",
                "game_id": game.pk,
                "result": game.result,
                "winner": game.winner.username if game.winner else None,
                "reason": game.result_reason,
                "status": game.status,
            },
        }
        async_to_sync(channel_layer.group_send)(group_name, payload)

        # Notify the lobby that this live game is now finished.
        async_to_sync(channel_layer.group_send)("lobby", {
            "type": "lobby_update",
            "data": {
                "type": "ongoing_game_removed",
                "game_pk": game.pk,
            },
        })

        # Also broadcast to the tournament match group
        if game.is_tournament_game and game.tournament_match_id:
            match_group = f"match_{game.tournament_match_id}"
            async_to_sync(channel_layer.group_send)(match_group, {
                "type": "game_over",
                "data": {
                    "type": "game_over",
                    "result": game.result,
                    "winner": game.winner.username if game.winner else "",
                },
            })
    except Exception:
        log.debug("Could not broadcast game_over for game %s", game.pk)


def _broadcast_armageddon(group_name: str, arm_game) -> None:
    """Send Armageddon announcement to the channel group (best-effort)."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        payload = {
            "type": "broadcast_armageddon",
            "data": {
                "type": "armageddon",
                "game_id": arm_game.pk,
                "white": arm_game.white.username if arm_game.white else "?",
                "black": arm_game.black.username if arm_game.black else "?",
                "white_time": arm_game.white_time,
                "black_time": arm_game.black_time,
                "message": "Draw! Armageddon tiebreak starting.",
            },
        }
        async_to_sync(channel_layer.group_send)(group_name, payload)
    except Exception:
        log.debug("Could not broadcast armageddon for game %s", arm_game.pk)
