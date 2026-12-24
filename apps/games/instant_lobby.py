"""Lobby support for instant games (Human vs Human between instant guests).

Instant games are public: guests waiting for a pairing show in Open Tables, a matched game shows
there until it starts and then in Ongoing Games, and live and finished games show in Live & Recent
Games, for every visitor. Only the guest's serial is ever shown ("Guest #n"): never a username, a
rating, a title badge, a board position, a move or a hand. Live updates go to the ``lobby`` group
(registered users, logged-out visitors and instant guests) and to ``lobby_guest`` (any other guest).
"""
from __future__ import annotations

import logging

from django.urls import reverse

from .models import Game

log = logging.getLogger(__name__)

LOBBY_GROUPS = ("lobby", "lobby_guest")
TIME_CONTROL = "10+0"


def display_name(user) -> str:
    return f"Guest #{user.pk}" if user is not None else "?"


def queue_pk(user_id: int) -> str:
    """Row key of a guest waiting in the Quick Pairing queue (it has no game yet)."""
    return f"q{user_id}"


def _label(game_type: str) -> str:
    return str(Game.GameType(game_type).label)


def _variant(time_control: str) -> str:
    from .views import _classify_time_control

    return _classify_time_control(time_control).capitalize()


def queued_item(user_id: int, game_type: str) -> dict:
    """Open Tables row for a guest waiting for an opponent (Quick Pairing)."""
    # Ishkuka is paired from the Experimental games page only, so its row links there.
    experimental = game_type == Game.GameType.ISHKUKA
    return {
        "pk": queue_pk(user_id),
        "instant": True,
        "queued": True,
        "uid": user_id,
        "white_name": f"Guest #{user_id}",
        "white_elo": None,
        "fide_abbr": "", "fide_css": "", "fide_title": "",
        "game_type": game_type,
        "game_type_label": _label(game_type),
        "israelis_human": True,
        "time_control": TIME_CONTROL,
        "variant": _variant(TIME_CONTROL),
        "table_full": False,
        "is_host": False,
        "quick_url": (reverse("games:experimental") if experimental
                      else reverse("games:lobby") + "?quick=" + game_type),
        "quick_label": "Experimental games" if experimental else "Quick Pairing",
    }


def waiting_game_item(game) -> dict:
    """Open Tables row for a matched game that has not started yet (both guests are arriving)."""
    return {
        "pk": game.pk,
        "instant": True,
        "queued": False,
        "uid": None,
        "host_color": "white",
        "white_name": display_name(game.white),
        "white_elo": None,
        "fide_abbr": "", "fide_css": "", "fide_title": "",
        "joiner_name": display_name(game.black),
        "game_type": game.game_type,
        "game_type_label": _label(game.game_type),
        "israelis_human": True,
        "time_control": game.time_control,
        "variant": _variant(game.time_control),
        "table_full": True,
        "is_host": False,
    }


def display_item(game, *, is_live: bool) -> dict:
    """Live & Recent Games card for an instant game: names and counts only, no board."""
    from . import israelis_family as fam

    return {
        "pk": game.pk,
        "instant": True,
        "white_name": display_name(game.white),
        "black_name": display_name(game.black),
        "white_elo": None, "black_elo": None,
        "white_fide_abbr": "", "white_fide_css": "", "white_fide_title": "",
        "black_fide_abbr": "", "black_fide_css": "", "black_fide_title": "",
        "white_time": None, "black_time": None,
        "is_live": is_live,
        "spectate_url": reverse("games:spectate", args=[game.pk]),
        "game_type": game.game_type,
        "game_type_label": _label(game.game_type),
        "time_control": game.time_control,
        "variant": _variant(game.time_control),
        "move_count": len(fam.public_events(game.game_type, game.move_list)),
        "date_played": game.timestamp,
    }

def ongoing_item(game) -> dict:
    """Lobby Ongoing Games row for an instant game: no ELO, no title badge, no host, no hands."""
    from . import israelis_family as fam
    from .views import _classify_time_control

    return {
        "pk": game.pk,
        "instant": True,
        "game_type": game.game_type,
        "game_type_label": str(Game.GameType(game.game_type).label),
        "white_name": display_name(game.white),
        "black_name": display_name(game.black),
        "white_elo": None,
        "black_elo": None,
        "white_fide_abbr": "", "white_fide_title": "", "white_fide_css": "",
        "black_fide_abbr": "", "black_fide_title": "", "black_fide_css": "",
        "host_color": None,
        "time_control": game.time_control,
        "variant": _classify_time_control(game.time_control).capitalize(),
        "spectate_url": reverse("games:spectate", args=[game.pk]),
        "move_count": len(fam.public_events(game.game_type, game.move_list)),
    }


def broadcast(data: dict) -> None:
    """Send a lobby update to every lobby that lists instant games (sync callers). Best-effort."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        if layer is None:
            return
        for group in LOBBY_GROUPS:
            async_to_sync(layer.group_send)(group, {"type": "lobby_update", "data": data})
    except Exception:
        log.exception("Could not broadcast the instant lobby update %s", data.get("type"))


async def abroadcast(channel_layer, data: dict) -> None:
    """The same, for async callers (consumers)."""
    for group in LOBBY_GROUPS:
        await channel_layer.group_send(group, {"type": "lobby_update", "data": data})


def broadcast_removed(game_pk: int) -> None:
    """Remove an instant game from Open Tables and Ongoing Games everywhere (sync callers)."""
    broadcast({"type": "remove_waiting_game", "game_pk": game_pk})
    broadcast({"type": "ongoing_game_removed", "game_pk": game_pk})