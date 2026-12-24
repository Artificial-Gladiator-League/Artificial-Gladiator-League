"""Dispatch helpers for the two domino-backgammon games: Israelis and Israelis Hold'em.

Both engines share the action API (new_state, load, make_action, perform, draft_auto, ...).
They differ in what a client may see: Israelis is open, Hold'em is private. ``view_for`` is
the single entry point that builds every outgoing board view; ``public_events`` the single
entry point for every outgoing event list.
"""
from __future__ import annotations

from apps.games import israelis_engine as _isr
from apps.games import israelis_holdem_engine as _holdem

ISRAELIS = "israelis"
HOLDEM = "israelis_holdem"
FAMILY = (ISRAELIS, HOLDEM)


def is_family(game_type) -> bool:
    return game_type in FAMILY


def is_holdem(game_type) -> bool:
    return game_type == HOLDEM


def engine(game_type):
    """The engine module for an Israelis-family game type."""
    return _holdem if game_type == HOLDEM else _isr


def uses_models(game) -> bool:
    if getattr(game, "game_type", None) == "ishkuka":
        return False  # Human vs Human only: there is no Ishkuka AI
    return _holdem.uses_models(game)  # dispatches by game_type


def viewer_color(game, user) -> str | None:
    """'w' / 'b' if ``user`` is a seated player of ``game``, else None (spectator, owner of a
    bot, guest, anonymous). Derived on the server from the authenticated user only."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    if game.white_id and game.white_id == user.pk:
        return "w"
    if game.black_id and game.black_id == user.pk:
        return "b"
    return None


def view_for(game_type: str, state: dict, viewer) -> dict:
    """Board view for ``viewer``. Israelis hands are public; Hold'em hands are redacted."""
    if game_type == HOLDEM:
        return _holdem.view_for(state, viewer)
    return _isr.client_view(state)


def undo_by(game) -> str | None:
    """Color ('w' / 'b') that may press Back right now, else None (public: it is the author of the
    game's last move; None when the game is over, played by models, or the move is final)."""
    if game.status != "ongoing" or game.is_finished or uses_models(game):
        return None
    last = engine(game.game_type).last_move_event(game.move_list)
    return last[1] if last else None


def game_view(game, viewer) -> dict:
    view = view_for(game.game_type, engine(game.game_type).load(game), viewer)
    view["undo_by"] = undo_by(game)
    return view


def public_events(game_type: str, events) -> list:
    """The event list a client may receive (Hold'em: no ``d:`` deal events)."""
    if game_type == HOLDEM:
        return _holdem.public_events(events)
    return list(events or [])


def clock_start_delay(game_type: str, round_before: int, state_after: dict) -> float:
    """Seconds a client spends showing the deal an action just made (0 if it made none): the
    running clock starts only after them. Hold'em deals instantly, so it never waits."""
    if game_type == HOLDEM or state_after["draft_round"] == round_before:
        return 0.0
    return _isr.deal_animation_seconds(state_after)


def human_viewer(game, user) -> str | None:
    """Viewer for a human-table game: the seat of ``user``. AI tables (models play): never a
    seat, so an owner watching their bot gets no hand either."""
    if uses_models(game):
        return None
    return viewer_color(game, user)
