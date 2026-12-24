import json
import logging
import random

import chess
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html

from .models import Comment, Game

from apps.core.utils import parse_thinking_seconds as _parse_thinking_seconds
from apps.users.guests import (
    can_view_game, is_guest, registered_required,
)
from apps.users.instant import is_instant_guest
from apps.tournaments.models import Tournament

from . import instant_lobby, instant_queue

log = logging.getLogger(__name__)

TIME_CONTROLS = [
    {"value": "3+1", "label": "3+1",  "desc": "Blitz",       "primary": True},
    {"value": "1+0", "label": "1+0",  "desc": "Bullet"},
    {"value": "1+1", "label": "1+1",  "desc": "Bullet"},
    {"value": "2+0", "label": "2+0",  "desc": "Bullet"},
    {"value": "2+1", "label": "2+1",  "desc": "Blitz"},
    {"value": "3+0", "label": "3+0",  "desc": "Blitz"},
    {"value": "5+0", "label": "5+0",  "desc": "Blitz"},
    {"value": "5+1", "label": "5+1",  "desc": "Blitz"},
    {"value": "10+0", "label": "10+0", "desc": "Rapid"},
    {"value": "10+5", "label": "10+5", "desc": "Rapid"},
    {"value": "15+0", "label": "15+0", "desc": "Rapid"},
    {"value": "15+5", "label": "15+5", "desc": "Rapid"},
    {"value": "30+0", "label": "30+0", "desc": "Classical"},
    {"value": "30+5", "label": "30+5", "desc": "Classical"},
    {"value": "60+0", "label": "60+0", "desc": "Classical"},
    {"value": "60+5", "label": "60+5", "desc": "Classical"},
]

# Game types whose featured lobby boards / "next live AI game" are AI-vs-AI chess boards.
AI_GAME_TYPES = (Game.GameType.CHESS, Game.GameType.BREAKTHROUGH)
ISRAELIS_TYPES = (Game.GameType.ISRAELIS, Game.GameType.ISRAELIS_HOLDEM)
LOBBY_GAME_TYPES = {Game.GameType.CHESS, Game.GameType.BREAKTHROUGH, *ISRAELIS_TYPES}


def _starting_fen(game_type: str, ai: bool = True) -> str:
    from . import breakthrough_engine as bt
    from . import israelis_engine as isr
    from . import israelis_holdem_engine as holdem

    if game_type == Game.GameType.BREAKTHROUGH:
        return bt.STARTING_FEN
    if game_type == Game.GameType.ISRAELIS:
        return isr.AI_STARTING_FEN if ai else isr.STARTING_FEN
    if game_type == Game.GameType.ISRAELIS_HOLDEM:
        return holdem.AI_STARTING_FEN if ai else holdem.STARTING_FEN  # undealt: each game deals its own
    return chess.STARTING_FEN


def _classify_time_control(tc: str) -> str:
    """Classify a time control string into bullet, blitz, rapid, or classical."""
    parts = tc.split("+")
    base_min = int(parts[0]) if parts else 3
    if base_min < 3:
        return "bullet"
    elif base_min < 10:
        return "blitz"
    elif base_min < 30:
        return "rapid"
    return "classical"


def _isr_uses_models(game) -> bool:
    from . import israelis_family as fam
    return fam.uses_models(game)


def _player_name(user, game) -> str:
    """Name shown for a player: the username."""
    return user.username


def _build_waiting_game_data(game, user=None) -> dict | None:
    """Serialise a waiting game for lobby broadcasts (1- or 2-player state)."""
    host = game.host or game.white or game.black
    if not host:
        return None
    host_color = "white" if (game.white_id and host.pk == game.white_id) else "black"
    table_full = game.white_id is not None and game.black_id is not None
    joiner = None
    if table_full:
        joiner = game.black if host.pk == game.white_id else game.white
    fide = host.get_fide_title()
    data: dict = {
        "pk": game.pk,
        "host_color": host_color,
        "white_name": _player_name(host, game),
        "host_name": host.username,
        "white_elo": host.elo,
        "fide_abbr": fide["abbr"],
        "fide_title": fide["title"],
        "fide_css": fide["css"],
        "time_control": game.time_control,
        "variant": _classify_time_control(game.time_control).capitalize(),
        "game_type": game.game_type,
        "game_type_label": Game.GameType(game.game_type).label,
        "israelis_human": game.game_type in ISRAELIS_TYPES and not _isr_uses_models(game),
        "table_full": table_full,
        "is_host": user is not None and host.pk == user.pk,
        "join_url": reverse("games:join_game", args=[game.pk]),
        "game_url": reverse("games:game_detail", args=[game.pk]),
    }
    if joiner:
        joiner_fide = joiner.get_fide_title()
        data["joiner_name"] = _player_name(joiner, game)
        data["joiner_elo"] = joiner.elo
        data["joiner_fide_abbr"] = joiner_fide["abbr"]
        data["joiner_fide_title"] = joiner_fide["title"]
        data["joiner_fide_css"] = joiner_fide["css"]
    return data


def _broadcast_lobby_update(action: str, game) -> None:
    """Broadcast a lobby update via the channel layer (best-effort)."""
    if getattr(game, "is_instant_game", False):
        # Instant games have no Open Tables row of their own here: instant_lobby / the instant consumer
        # announce queued guests and matched games; only a removal is forwarded.
        if action == "remove_waiting_game":
            instant_lobby.broadcast_removed(game.pk)
        return
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        group = "lobby_guest" if getattr(game, "is_guest_game", False) else "lobby"

        if action == "new_waiting_game":
            data = _build_waiting_game_data(game)
            if data:
                async_to_sync(channel_layer.group_send)(group, {
                    "type": "lobby_update",
                    "data": {"type": "new_waiting_game", "game": data},
                })
        elif action == "update_waiting_game":
            data = _build_waiting_game_data(game)
            if data:
                async_to_sync(channel_layer.group_send)(group, {
                    "type": "lobby_update",
                    "data": {"type": "update_waiting_game", "game": data},
                })
        elif action == "remove_waiting_game":
            async_to_sync(channel_layer.group_send)(group, {
                "type": "lobby_update",
                "data": {
                    "type": "remove_waiting_game",
                    "game_pk": game.pk,
                },
            })
    except Exception:
        log.debug("Could not broadcast lobby update for game %s", game.pk)


def _wants_json(request) -> bool:
    """Return True when the client is an AJAX/fetch call that expects JSON."""
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


def _fighter_gate(request, game_type, ajax):
    """Pick the fighter that will play for the signed-in user. Returns ``(version, None)`` or ``(None, response)``.

    The choice is made on the server from the user's own fighter slots; the page only sends ``fighter`` =
    ``built`` or ``file`` when the user has both.
    """
    from apps.skills import choice

    try:
        return choice.pick(request.user, game_type, request.POST.get("fighter")), None
    except choice.ChoiceError as exc:
        info = choice.describe(request.user, game_type)
        if ajax:
            return None, JsonResponse({
                "error": exc.message, "code": exc.code, "no_fighter": exc.code == "missing",
                "builder_url": info["builder_url"], "upload_url": info["upload_url"],
            }, status=403)
        if exc.code == "missing":
            messages.error(request, format_html(
                '{} <a href="{}">Build a fighter</a> or <a href="{}">upload a skill file</a>.',
                exc.message, info["builder_url"], info["upload_url"]))
        else:
            messages.error(request, exc.message)
        return None, redirect("games:lobby")


@login_required
def my_fighter_choices(request):
    """The fighters the signed-in user can play each game with (the lobby pages ask for this when a dialog opens)."""
    from apps.skills import choice

    return JsonResponse({game: choice.describe(request.user, game) for game in LOBBY_GAME_TYPES})


def _live_ai_games_queryset(*, exclude_game_id: int | None = None, guest: bool = False):
    qs = (
        Game.objects.filter(
            status=Game.Status.ONGOING,
            white__isnull=False,
            black__isnull=False,
            is_guest_game=guest,
            is_instant_game=False,
            game_type__in=AI_GAME_TYPES,
        )
        .select_related("white", "black", "winner")
    )
    if exclude_game_id is not None:
        qs = qs.exclude(pk=exclude_game_id)
    return qs


def _serialize_live_ai_games(games):
    items = []
    for game in games:
        items.append({
            "game": game,
            "white_ai_name": game.white.username,
            "black_ai_name": game.black.username,
            "category": _classify_time_control(game.time_control).capitalize(),
        })
    return items


def _random_finished_game(guest: bool = False):
    qs = (
        Game.objects.exclude(result=Game.Result.NONE)
        .exclude(game_type=Game.GameType.ISRAELIS_HOLDEM)  # its current_fen holds the hands
        .filter(white__isnull=False, black__isnull=False, is_guest_game=guest, is_instant_game=False)
        .select_related("white", "black", "winner")
    )
    total = qs.count()
    if total == 0:
        return None
    return qs[random.randrange(total)]


def _preview_moves(game, *, max_moves=None):
    """Return game moves as [[from, to], …] square-pair lists.

    The JavaScript side starts Chessground at the standard starting position
    and calls cg.move(from, to) for each pair.  That is the only Chessground
    API that triggers real animated piece movement; cg.set({fen}) only snaps.
    """
    source_moves = game.move_list if max_moves is None else game.move_list[:max_moves]
    result = []
    for uci in source_moves:
        if len(uci) >= 4:
            result.append([uci[:2], uci[2:4]])
    return result


# Three different classic openings used as fallback animation when a game
# has no recorded moves yet.  Each is a verified, castling-free 15-move
# sequence so cg.move() replays them cleanly from the starting position.
_DEMO_SEQUENCES = [
    # Italian Game / Giuoco Piano
    [["e2","e4"],["e7","e5"],["g1","f3"],["b8","c6"],
     ["f1","c4"],["f8","c5"],["c2","c3"],["g8","f6"],
     ["d2","d4"],["e5","d4"],["c3","d4"],["c5","b4"],
     ["b1","c3"],["b4","c3"],["b2","c3"]],
    # Sicilian Najdorf
    [["e2","e4"],["c7","c5"],["g1","f3"],["d7","d6"],
     ["d2","d4"],["c5","d4"],["f3","d4"],["g8","f6"],
     ["b1","c3"],["a7","a6"],["f1","e2"],["e7","e5"],
     ["d4","b3"],["f8","e7"],["h2","h3"]],
    # Queen's Gambit Declined
    [["d2","d4"],["d7","d5"],["c2","c4"],["e7","e6"],
     ["b1","c3"],["g8","f6"],["g1","f3"],["f8","e7"],
     ["e2","e3"],["b7","b6"],["f1","d3"],["c8","b7"],
     ["a2","a3"],["b8","d7"],["c4","d5"]],
]


def _serialize_display_game(game, *, is_live, slot=0):
    holdem = game.game_type == Game.GameType.ISRAELIS_HOLDEM  # hands live in current_fen / move_list
    white_name = game.white.username
    black_name = game.black.username
    white_fide = game.white.get_fide_title()
    black_fide = game.black.get_fide_title()
    preview_moves = [] if holdem else _preview_moves(game)
    base_seconds, increment_seconds = game.parse_time_control()

    # Fall back to a demo opening if the game has fewer than 2 recorded moves
    # so the board always has something to animate.
    if len(preview_moves) < 2:
        preview_moves = _DEMO_SEQUENCES[slot % len(_DEMO_SEQUENCES)]

    return {
        "pk": game.pk,
        "white_name": white_name,
        "black_name": black_name,
        "white_elo": game.white.elo,
        "black_elo": game.black.elo,
        "white_fide_abbr": white_fide["abbr"],
        "white_fide_css": white_fide["css"],
        "white_fide_title": white_fide["title"],
        "black_fide_abbr": black_fide["abbr"],
        "black_fide_css": black_fide["css"],
        "black_fide_title": black_fide["title"],
        "white_time": int(game.white_time),
        "black_time": int(game.black_time),
        "base_seconds": int(base_seconds),
        "increment_seconds": int(increment_seconds),
        "current_fen": "" if holdem else (game.current_fen or chess.STARTING_FEN),
        "is_live": is_live,
        "spectate_url": reverse("games:spectate", args=[game.pk]),
        "preview_moves_json": json.dumps(preview_moves),
        "game_type": game.game_type,
        "time_control": game.time_control,
        "variant": _classify_time_control(game.time_control).capitalize(),
        "move_count": len(game.move_list) if game.move_list else 0,
        "date_played": game.timestamp,
    }


def _placeholder_display_game(idx=0):
    """Board shown when fewer than 3 real games are available.
    Cycles through _DEMO_SEQUENCES so all three boards show different openings."""
    moves = _DEMO_SEQUENCES[idx % len(_DEMO_SEQUENCES)]
    return {
        "pk": None,
        "white_name": "White",
        "black_name": "Black",
        "white_elo": None,
        "black_elo": None,
        "white_fide_abbr": "",
        "white_fide_css": "",
        "white_fide_title": "",
        "black_fide_abbr": "",
        "black_fide_css": "",
        "black_fide_title": "",
        "white_time": None,
        "black_time": None,
        "base_seconds": 180,
        "increment_seconds": 1,
        "current_fen": chess.STARTING_FEN,
        "is_live": False,
        "spectate_url": None,
        "preview_moves_json": json.dumps(moves),
        "game_type": "chess",
        "time_control": "",
        "date_played": None,
    }


def _build_display_games(guest: bool = False):
    # "Real" finished statuses — exclude ABORTED (never properly played)
    real_finished_statuses = [
        s for s in Game.TERMINAL_STATUSES
        if s != Game.Status.ABORTED
    ]

    live_candidates = list(
        Game.objects.filter(
            status__in=[Game.Status.ONGOING, "active"],
            white__isnull=False,
            black__isnull=False,
            is_guest_game=guest,
            is_instant_game=False,
            game_type__in=AI_GAME_TYPES,
        )
        .select_related("white", "black")
        .order_by("-last_move_at", "-timestamp")[:10]
    )
    finished_candidates = list(
        Game.objects.filter(
            status__in=real_finished_statuses,
            white__isnull=False,
            black__isnull=False,
            is_guest_game=guest,
            is_instant_game=False,
            game_type__in=AI_GAME_TYPES,
        )
        .select_related("white", "black")
        .order_by("-last_move_at", "-timestamp")[:10]
    )

    # Instant games (guest vs guest) are public: up to two of the three cards, live ones first.
    instant_base = Game.objects.filter(is_instant_game=True, white__isnull=False, black__isnull=False)
    instant_live = list(
        instant_base.filter(status=Game.Status.ONGOING)
        .select_related("white", "black").order_by("-last_move_at", "-timestamp")[:2]
    )
    instant_finished = list(
        instant_base.filter(status__in=real_finished_statuses)
        .select_related("white", "black").order_by("-last_move_at", "-timestamp")[:2]
    )
    instant_cards = [(g, True) for g in instant_live] + [(g, False) for g in instant_finished]
    instant_cards = instant_cards[:2]
    slots = 3 - len(instant_cards)

    selected_live = (
        random.sample(live_candidates, slots)
        if len(live_candidates) > slots
        else list(live_candidates)
    )
    remaining_slots = slots - len(selected_live)

    selected_finished = []
    if remaining_slots > 0 and finished_candidates:
        sample_size = min(remaining_slots, len(finished_candidates))
        selected_finished = random.sample(finished_candidates, sample_size)

    # Build display list — only real games, no placeholders.
    display_games = [instant_lobby.display_item(g, is_live=live) for g, live in instant_cards]
    for slot, game in enumerate(selected_live):
        display_games.append(_serialize_display_game(game, is_live=True, slot=slot))
    for game in selected_finished:
        slot = len(display_games)
        display_games.append(_serialize_display_game(game, is_live=False, slot=slot))

    return display_games[:3]


def _build_waiting_games(user):
    waiting_games = (
        Game.objects.filter(
            status=Game.Status.WAITING,
            is_guest_game=is_guest(user),
            is_instant_game=False,
        )
        .filter(
            Q(white__isnull=True, black__isnull=False)
            | Q(white__isnull=False, black__isnull=True)
            | Q(white__isnull=False, black__isnull=False, host__isnull=False)
        )
        .exclude(Q(white=user) | Q(black=user) | Q(host=user))
        .select_related("white", "black", "host")
        .order_by("-timestamp")[:20]
    )
    items = []
    for game in waiting_games:
        data = _build_waiting_game_data(game, user=user)
        if data:
            items.append(data)
    return items


def _build_my_active_games(user):
    """Return the logged-in user's own ongoing/waiting casual games for the lobby."""
    from django.db.models import Q as _Q
    games = (
        Game.objects
        .filter(
            _Q(white=user) | _Q(black=user) | _Q(host=user),
            status=Game.Status.WAITING,
            is_guest_game=is_guest(user),
            is_instant_game=False,
        )
        .select_related("white", "black")
        .order_by("-last_move_at", "-timestamp")
        .distinct()
    )
    items = []
    for g in games:
        if g.white_id == user.pk:
            opponent = g.black
        elif g.black_id == user.pk:
            opponent = g.white
        else:
            opponent = g.white or g.black
        if g.status == Game.Status.WAITING and opponent is None:
            opponent_display = "Waiting for opponent…"
        else:
            opponent_display = opponent.username if opponent else "?"
        items.append({
            "pk": g.pk,
            "opponent": opponent_display,
            "game_type": g.game_type,
            "time_control": g.time_control,
            "variant": _classify_time_control(g.time_control).capitalize(),
            "url": reverse("games:game_detail", args=[g.pk]),
        })
    return items


def _visible_game_q(guest: bool):
    """Games a lobby lists. Instant games (always is_guest_game=True) are public: every lobby shows them."""
    if guest:
        return Q(is_guest_game=True)
    return Q(is_guest_game=False) | Q(is_instant_game=True)


def _build_instant_waiting_games() -> list[dict]:
    """Open Tables rows of instant games: guests waiting for a pairing, then matched games not yet started."""
    from . import instant_queue

    started_soon = (
        Game.objects.filter(
            is_instant_game=True, status=Game.Status.WAITING, white__isnull=False, black__isnull=False,
        )
        .select_related("white", "black")
        .order_by("-timestamp")[:20]
    )
    waiting = [instant_lobby.queued_item(e["uid"], e["game_type"]) for e in reversed(instant_queue.waiting_entries())]
    return [instant_lobby.waiting_game_item(g) for g in started_soon] + waiting


def _build_ongoing_games(guest: bool = False):
    scope = _visible_game_q(guest)
    ongoing_games = (
        Game.objects.filter(
            scope,
            status=Game.Status.ONGOING,
            white__isnull=False,
            black__isnull=False,
        )
        .select_related("white", "black", "host")
        .order_by("-last_move_at", "-timestamp")[:20]
    )
    items = []
    for game in ongoing_games:
        if game.is_instant_game:
            items.append(instant_lobby.ongoing_item(game))
            continue
        white_fide = game.white.get_fide_title()
        black_fide = game.black.get_fide_title()
        host_color = None
        if game.host_id:
            if game.host_id == game.white_id:
                host_color = "white"
            elif game.host_id == game.black_id:
                host_color = "black"
        items.append({
            "pk": game.pk,
            "white_name": _player_name(game.white, game),
            "white_elo": game.white.elo,
            "white_fide_abbr": white_fide["abbr"],
            "white_fide_title": white_fide["title"],
            "white_fide_css": white_fide["css"],
            "black_name": _player_name(game.black, game),
            "black_elo": game.black.elo,
            "black_fide_abbr": black_fide["abbr"],
            "black_fide_title": black_fide["title"],
            "black_fide_css": black_fide["css"],
            "host_color": host_color,
            "time_control": game.time_control,
            "variant": _classify_time_control(game.time_control).capitalize(),
            "spectate_url": reverse("games:spectate", args=[game.pk]),
            "move_count": len(game.move_list) if game.move_list else 0,
        })
    return items


def lobby(request):
    """Lobby with quick pairing, open AI games, and live/replay previews.

    Accessible to unauthenticated users — they can watch replays and spectate.
    Authenticated-only sections (create game, join game, active games) are
    handled in the template via {% if user.is_authenticated %}.
    """
    instant_viewer = is_instant_guest(request.user)
    guest = is_guest(request.user) and not instant_viewer  # a guest that is not an instant guest
    display_games = _build_display_games(guest)
    ongoing_count = Game.objects.filter(_visible_game_q(guest), status=Game.Status.ONGOING).count()
    live_gladiators_count = ongoing_count * 2
    active_tournaments_count = Tournament.objects.filter(
        status__in=[Tournament.Status.OPEN, Tournament.Status.ONGOING]
    ).count()

    ctx = {
        "display_games": display_games,
        "has_live_display_games": any(g["is_live"] for g in display_games),
        "live_gladiators_count": live_gladiators_count,
        "active_tournaments_count": active_tournaments_count,
        "waiting_games": _build_instant_waiting_games(),
        "ongoing_games": [],
        "my_active_games": [],
        "time_controls": TIME_CONTROLS,
        # Quick Pairing rows: who may pair with a waiting guest, and which row is the viewer's own.
        "instant_can_pair": instant_viewer or not request.user.is_authenticated,
        "instant_uid": request.user.pk if instant_viewer else None,
        # Instant guests get the app-like styling; a logged-out visitor arriving from "Quick Pairing"
        # gets only the pairing script and waiting screen. Every other lobby is unchanged.
        "instant_screen": instant_viewer,
        "instant_quick": instant_viewer or (
            not request.user.is_authenticated
            and request.GET.get("quick") in (*ISRAELIS_TYPES, Game.GameType.ISHKUKA)
        ),
    }

    if instant_viewer:
        ctx.update({
            "user_profile": request.user,
            "category": request.user.get_category(),
            "fide_title": request.user.get_fide_title(),
            "ongoing_games": _build_ongoing_games(False),
        })
    elif request.user.is_authenticated:
        log.info("[LOBBY] User %s joined lobby", request.user.username)
        fide = request.user.get_fide_title()
        ctx.update({
            "user_profile": request.user,
            "category": request.user.get_category(),
            "fide_title": fide,
            "waiting_games": ctx["waiting_games"] + _build_waiting_games(request.user),
            "ongoing_games": _build_ongoing_games(guest),
            "my_active_games": _build_my_active_games(request.user),
        })
    else:
        ctx["ongoing_games"] = _build_ongoing_games(False)

    return render(request, "games/lobby.html", ctx)


def experimental_games(request):
    """Experimental games hub: ShiRi and Quick Pairing for logged-out visitors and instant guests."""
    if request.user.is_authenticated and not is_instant_guest(request.user):
        return redirect("games:lobby")
    return render(request, "games/experimental.html", {
        "games": [
            {"type": Game.GameType.ISRAELIS, "label": "Israelis"},
            {"type": Game.GameType.ISRAELIS_HOLDEM, "label": "Israelis Hold'em"},
            {"type": Game.GameType.ISHKUKA, "label": "Ishkuka"},
        ],
    })


_CLOSED_INVITES = {
    "expired": ("This invite link has expired", "Ask your friend for a new link."),
    "used": ("This invite link was already used", "Each link works once, for one friend."),
    "cancelled": ("This invite was cancelled", "Ask your friend for a new link."),
    "signed_in": ("You're signed in", "Friend games are for guest play, so you can't join while signed in. "
                                      "The link has not been used."),
}


def challenge(request, token=None):
    """Friend invite page: the creator (no token, or their own link) waits here; a friend opening the
    link joins from here. Viewing changes nothing, so a chat app's link preview cannot use a link:
    the page's script does that over ws/instant/."""
    registered = request.user.is_authenticated and not is_instant_guest(request.user)
    context = {"token": token or "", "time_controls": TIME_CONTROLS, "default_time_control": "10+0"}
    status = 200
    game_type = request.GET.get("game", "")
    if token is None:
        if registered:
            return redirect("games:lobby")
        if game_type not in instant_queue.GAME_TYPES:
            return redirect("games:experimental")
        context["mode"] = "create"
    else:
        invite = instant_queue.get_invite(token)
        state = "expired" if invite is None else invite["status"]
        if invite is not None:
            game_type = invite["game_type"]
            context["time_control"] = invite["time_control"]
        if registered:
            context["mode"], state = "closed", "signed_in"
        elif invite is not None and invite["host"] == request.user.pk and state == "open":
            context["mode"] = "host"
        elif state == "open":
            context["mode"] = "join"
        else:
            if state == "used":
                game = Game.objects.filter(pk=invite["game_id"]).first()
                if game is not None and not game.is_finished and request.user.pk in (game.white_id, game.black_id):
                    return redirect("games:game_detail", game.pk)
            context["mode"], status = "closed", 410
        if context["mode"] == "closed":
            context["closed_title"], context["closed_detail"] = _CLOSED_INVITES[state]
    context["game_type"] = game_type
    context["game_label"] = Game.GameType(game_type).label if game_type else ""
    context["closed_messages"] = _CLOSED_INVITES
    response = render(request, "games/challenge.html", context, status=status)
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def shiri_page(request):
    """Dedicated page for playing ShiRi: your model vs ShiRi (chess / Breakthrough) or you vs
    ShiRi (Israelis). Moves flow over /ws/shiri/."""
    from apps.shiri.constants import (
        BASE_MINUTES_CHOICES, DEFAULT_BASE_MINUTES, DEFAULT_INCREMENT, INCREMENT_CHOICES, THINKING_CHOICES,
        SUPPORTED_GAMES,
    )
    initial_game = request.GET.get("game", "chess")
    from . import israelis_engine as isr
    from . import israelis_holdem_engine as holdem
    from . import ishkuka_engine as ishkuka
    # Instant guests, and a logged-out visitor opening "Play ShiRi" from the Experimental games menu
    # (?game=<experimental type>&start=1): that game against ShiRi in person only. Any other visit is
    # unchanged; Ishkuka is offered to these instant visitors only.
    experimental_types = (Game.GameType.ISRAELIS, Game.GameType.ISRAELIS_HOLDEM, Game.GameType.ISHKUKA)
    instant_visitor = is_instant_guest(request.user) or (
        not request.user.is_authenticated and request.GET.get("start") == "1" and initial_game in experimental_types
    )
    if instant_visitor:
        if initial_game not in experimental_types:
            initial_game = Game.GameType.ISRAELIS
    elif initial_game not in SUPPORTED_GAMES:
        initial_game = "chess"
    return render(request, "games/shiri.html", {
        "instant_visitor": instant_visitor,
        "instant_screen": instant_visitor,
        "thinking_choices": THINKING_CHOICES,
        "base_minutes_choices": BASE_MINUTES_CHOICES,
        "increment_choices": INCREMENT_CHOICES,
        "default_base_minutes": DEFAULT_BASE_MINUTES,
        "default_increment": DEFAULT_INCREMENT,
        "initial_game": initial_game,
        "israelis_preview": isr.client_view(isr.new_state()),
        "israelis_holdem_preview": holdem.view_for(holdem.new_state(), None),
        "ishkuka_preview": ishkuka.client_view(ishkuka.new_state()) if instant_visitor else None,
    })


def israelis_replay(request, game_id):
    """Board snapshots of an Israelis game for the replay toolbar (the client has no rules engine).

    One snapshot per tile played / checker moved / Done; a whole tile draft is one snapshot.
    """
    from . import israelis_engine as isr

    game = get_object_or_404(Game, pk=game_id, game_type__in=ISRAELIS_TYPES)
    if not can_view_game(request.user, game):
        raise Http404
    if game.game_type == Game.GameType.ISRAELIS_HOLDEM:
        # Replayed in full on the server, redacted afterwards: board and played tiles only.
        from . import israelis_holdem_engine as holdem
        events, views = holdem.replay_views(game.move_list)
        return JsonResponse({"snapshots": views, "events": ["Start"] + events})
    keep = ("phase", "turn", "points", "bar", "off", "hands", "played", "pending", "turns", "result", "pool")
    state = isr.new_state()

    def snap():
        s = json.loads(json.dumps({k: state[k] for k in keep}))
        s["pips"] = {c: isr.pip_count(state, c) for c in isr.COLORS}
        return s

    snapshots, labels = [snap()], ["Start"]
    for event in game.move_list or []:
        ok, _ = isr.apply_event(state, event)
        if not ok:
            break
        if event.startswith("d:") and state["phase"] == "selection":
            continue  # show the finished draft only
        snapshots.append(snap())
        labels.append(event)
    return JsonResponse({"snapshots": snapshots, "events": labels})


def ishkuka_replay(request, game_id):
    """Board snapshots of an Ishkuka game for the replay toolbar (the client has no rules engine)."""
    from . import ishkuka_engine

    game = get_object_or_404(Game, pk=game_id, game_type=Game.GameType.ISHKUKA)
    if not can_view_game(request.user, game):
        raise Http404
    views = ishkuka_engine.replay_views(game.move_list)
    for view in views:
        view["moves"] = []  # read-only
    return JsonResponse({"snapshots": views, "events": ["Start"] + list(game.move_list or [])})


@login_required
def create_lobby_game(request):
    """Create a new open lobby game from the modal form."""
    if request.method != "POST":
        return redirect("games:lobby")
    ajax = _wants_json(request)
    game_type = request.POST.get("game_type", Game.GameType.CHESS)
    if game_type not in LOBBY_GAME_TYPES:
        game_type = Game.GameType.CHESS
    # Israelis modes: Human vs Human (human table), Human vs ShiRi (ShiRi page) or AI vs AI.
    israelis_mode = request.POST.get("israelis_mode")
    if game_type in ISRAELIS_TYPES and israelis_mode == "shiri":
        dest = reverse("games:shiri") + "?game=" + str(game_type)
        if ajax:
            return JsonResponse({"redirect": dest})
        return redirect(dest)
    # Israelis human tables need no fighter, so the fighter gate does not apply to them.
    human_table = game_type in ISRAELIS_TYPES and israelis_mode != "ai"
    fighter = None
    if not human_table:
        fighter, refused = _fighter_gate(request, game_type, ajax)
        if refused is not None:
            return refused
    base_minutes = request.POST.get("base_minutes", "3")
    increment_sec = request.POST.get("increment_seconds", "1")
    try:
        base_min = int(base_minutes)
        inc = int(increment_sec)
    except (ValueError, TypeError):
        base_min, inc = 3, 1
    # Clamp to sensible ranges
    base_min = max(1, min(base_min, 60))
    inc = max(0, min(inc, 60))
    if game_type in ISRAELIS_TYPES:
        base_min, inc = 10, 0  # Israelis games are always 10 minutes, no increment
    tc = f"{base_min}+{inc}"
    base_sec = base_min * 60
    thinking_seconds = _parse_thinking_seconds(request)
    starting_fen = _starting_fen(game_type, ai=not human_table)
    # Determine color assignment
    color = request.POST.get("color", "random")
    if color == "black":
        white_player = None
        black_player = request.user
    elif color == "white":
        white_player = request.user
        black_player = None
    else:
        # random: coin flip
        import random as _rng
        if _rng.choice([True, False]):
            white_player = request.user
            black_player = None
        else:
            white_player = None
            black_player = request.user
    game = Game.objects.create(
        white=white_player,
        black=black_player,
        white_fighter=fighter if white_player is not None else None,
        black_fighter=fighter if black_player is not None else None,
        host=request.user,
        is_guest_game=is_guest(request.user),
        time_control=tc,
        white_time=float(base_sec),
        black_time=float(base_sec),
        increment=inc,
        game_type=game_type,
        current_fen=starting_fen,
        white_thinking_seconds=thinking_seconds,
        black_thinking_seconds=thinking_seconds,
    )
    _broadcast_lobby_update("new_waiting_game", game)
    dest = reverse("games:game_detail", args=[game.pk])
    if ajax:
        return JsonResponse({"redirect": dest})
    return redirect(dest)


@login_required
def create_game(request):
    """Create a new open game (quick pair) — fallback for non‑WS clients."""
    ajax = _wants_json(request)
    game_type = request.POST.get("game_type", Game.GameType.CHESS)
    if game_type not in LOBBY_GAME_TYPES:
        game_type = Game.GameType.CHESS
    fighter, refused = _fighter_gate(request, game_type, ajax)
    if refused is not None:
        return refused
    tc = request.POST.get("time_control", "3+1")
    if game_type in ISRAELIS_TYPES:
        tc = "10+0"  # Israelis games are always 10 minutes, no increment
    parts = tc.split("+")
    base_sec = int(parts[0]) * 60 if parts else 180
    inc = int(parts[1]) if len(parts) > 1 else 0
    thinking_seconds = _parse_thinking_seconds(request)
    starting_fen = _starting_fen(game_type)
    game = Game.objects.create(
        white=request.user,
        white_fighter=fighter,
        host=request.user,
        is_guest_game=is_guest(request.user),
        time_control=tc,
        white_time=float(base_sec),
        black_time=float(base_sec),
        increment=inc,
        game_type=game_type,
        current_fen=starting_fen,
        white_thinking_seconds=thinking_seconds,
        black_thinking_seconds=thinking_seconds,
    )
    _broadcast_lobby_update("new_waiting_game", game)
    dest = reverse("games:game_detail", args=[game.pk])
    if ajax:
        return JsonResponse({"redirect": dest})
    return redirect(dest)


@login_required
def join_game(request, game_id):
    """Join an open game, filling whichever side is empty."""
    ajax = _wants_json(request)
    game = get_object_or_404(
        Game.objects.select_related("white", "black"),
        pk=game_id,
        result=Game.Result.NONE,
        is_guest_game=is_guest(request.user),
        is_instant_game=False,  # instant games cannot be joined
    )
    # Already in this game
    if request.user in (game.white, game.black):
        dest = reverse("games:game_detail", args=[game.pk])
        if ajax:
            return JsonResponse({"redirect": dest})
        return redirect(dest)
    # The joining player needs a fighter (not for Israelis human tables: no fighter plays there).
    from . import israelis_family as fam
    human_table = not fam.uses_models(game)
    fighter = None
    if not human_table:
        fighter, refused = _fighter_gate(request, game.game_type, ajax)
        if refused is not None:
            return refused
    if game.black is None:
        game.black = request.user
        game.black_fighter = fighter
        game.black_thinking_seconds = _parse_thinking_seconds(request)
        game.save(update_fields=["black", "black_fighter", "black_thinking_seconds"])
        log.info(
            "[GAME START] %s vs %s | game_id=%s | type=%s | tc=%s",
            game.white.username, game.black.username,
            game.pk, game.game_type, game.time_control,
        )
    elif game.white is None:
        game.white = request.user
        game.white_fighter = fighter
        game.white_thinking_seconds = _parse_thinking_seconds(request)
        game.save(update_fields=["white", "white_fighter", "white_thinking_seconds"])
        log.info(
            "[GAME START] %s vs %s | game_id=%s | type=%s | tc=%s",
            game.white.username, game.black.username,
            game.pk, game.game_type, game.time_control,
        )
    else:
        if ajax:
            return JsonResponse({"error": "This game is already full."}, status=409)
        messages.error(request, "This game is already full.")
        return redirect("games:lobby")
    # Keep the row in Open Tables — update it to show both players joined.
    _broadcast_lobby_update("update_waiting_game", game)
    dest = reverse("games:game_detail", args=[game.pk])
    if ajax:
        return JsonResponse({"redirect": dest})
    return redirect(dest)


@login_required
def cancel_game(request, game_id):
    """Cancel/abort a game that hasn't started yet (creator only)."""
    game = get_object_or_404(
        Game.objects.select_related("white", "black"),
        pk=game_id,
    )
    if game.status != Game.Status.WAITING:
        return redirect("games:game_detail", game_id=game.pk)
    # Only the game creator can cancel
    creator = game.white or game.black
    if request.user != creator:
        return redirect("games:game_detail", game_id=game.pk)
    game.status = Game.Status.ABORTED
    game.result = Game.Result.NONE
    game.result_reason = "cancelled"
    game.save(update_fields=["status", "result", "result_reason"])
    _broadcast_lobby_update("remove_waiting_game", game)
    # Notify any connected WebSocket clients (e.g. the second player) to redirect
    try:
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        async_to_sync(get_channel_layer().group_send)(
            f"game_{game.pk}",
            {"type": "broadcast_game_cancelled"},
        )
    except Exception:
        pass
    return redirect("games:lobby")


@login_required
def leave_game(request, game_id):
    """Leave a game as the joining player (black) before it starts."""
    game = get_object_or_404(
        Game.objects.select_related("white", "black"),
        pk=game_id,
    )
    if game.status != Game.Status.WAITING:
        return redirect("games:game_detail", game_id=game.pk)
    # The joining player can leave — remove them from whichever side
    if request.user == game.black:
        game.black = None
        game.save(update_fields=["black"])
    elif request.user == game.white:
        game.white = None
        game.save(update_fields=["white"])
    else:
        return redirect("games:game_detail", game_id=game.pk)
    # Revert the Open Tables row to single-player open state.
    _broadcast_lobby_update("update_waiting_game", game)
    return redirect("games:lobby")


def game_detail(request, game_id):
    """Live spectator / review view for a casual game — includes threaded comments."""
    game = get_object_or_404(
        Game.objects.select_related("white", "black", "winner"),
        pk=game_id,
    )
    if not can_view_game(request.user, game):
        raise Http404

    parts = game.time_control.split("+")
    base_sec = int(parts[0]) * 60 if parts else 180
    increment = int(parts[1]) if len(parts) > 1 else 0

    # ── Threaded comments ─────────────────────────
    comment_count = game.comments.count()
    replies_qs = Comment.objects.select_related("user").order_by("created_at")
    top_comments = (
        game.comments
        .filter(parent__isnull=True)
        .select_related("user")
        .prefetch_related(
            Prefetch("replies", queryset=replies_qs),
            Prefetch("replies__replies", queryset=replies_qs),
            Prefetch("replies__replies__replies", queryset=replies_qs),
        )
        .order_by("-created_at")          # newest top-level first
    )
    paginator = Paginator(top_comments, 20)
    page_obj = paginator.get_page(request.GET.get("page", 1))

    from . import israelis_family as fam

    def _ai_name(user):
        if not user:
            return ""
        if game.is_instant_game:
            return instant_lobby.display_name(user)  # Guest #<serial>: never the raw username
        return user.username

    israelis_view = None
    israelis_events = []
    ishkuka_view = None
    if game.game_type == Game.GameType.ISHKUKA:
        from . import ishkuka_engine
        ishkuka_view = ishkuka_engine.client_view(ishkuka_engine.load(game))
        ishkuka_view["moves"] = []  # moves arrive with the socket state, once the game is live
    if fam.is_family(game.game_type):
        # Hold'em: the viewer is the seated player (never the owner of a bot, a spectator or a
        # third party); events never contain the deal.
        israelis_view = fam.game_view(game, fam.human_viewer(game, request.user))
        israelis_events = fam.public_events(game.game_type, game.move_list)

    return render(request, "games/game_view.html", {
        "game": game,
        "base_seconds": base_sec,
        "increment": increment,
        "page_obj": page_obj,
        "comment_count": comment_count,
        "white_ai_name": _ai_name(game.white),
        "black_ai_name": _ai_name(game.black),
        "israelis_view": israelis_view,
        "israelis_events": israelis_events,
        "ishkuka_view": ishkuka_view,
        "ishkuka_events": list(game.move_list or []) if ishkuka_view else [],
        # Games drawn by their own board component instead of Chessground.
        "custom_board": fam.is_family(game.game_type) or game.game_type == Game.GameType.ISHKUKA,
        "page_fen": "" if game.game_type in (Game.GameType.ISRAELIS_HOLDEM, Game.GameType.ISHKUKA) else game.current_fen,
        "israelis_ai": fam.is_family(game.game_type) and fam.uses_models(game),
        "instant_game": game.is_instant_game,
        "instant_screen": game.is_instant_game,
    })


def game_history(request):
    """List of completed games with stats."""
    completed = Game.objects.exclude(result=Game.Result.NONE).filter(
        is_guest_game=is_guest(request.user), is_instant_game=False,
    )
    return render(request, "games/history.html", {"games": completed})


def spectate_game(request, game_id):
    """Spectator room — shows the live board and a real-time spectator count."""
    game = get_object_or_404(
        Game.objects.select_related("white", "black", "winner"),
        pk=game_id,
    )
    if not can_view_game(request.user, game):
        raise Http404
    parts = game.time_control.split("+")
    base_sec = int(parts[0]) * 60 if parts else 180
    increment = int(parts[1]) if len(parts) > 1 else 0

    from apps.users.models import CustomUser
    if game.is_instant_game:
        white_rank = black_rank = None  # instant games are unrated: no rank
    else:
        white_rank = CustomUser.objects.filter(
            elo__gt=game.white.elo, is_active=True, is_guest=False
        ).count() + 1 if game.white else None
        black_rank = CustomUser.objects.filter(
            elo__gt=game.black.elo, is_active=True, is_guest=False
        ).count() + 1 if game.black else None

    return render(request, "games/spectate.html", {
        "game": game,
            "page_fen": "" if game.game_type in (Game.GameType.ISRAELIS_HOLDEM, Game.GameType.ISHKUKA) else game.current_fen,
        "custom_board": game.game_type in (*ISRAELIS_TYPES, Game.GameType.ISHKUKA),
        "base_seconds": base_sec,
        "increment": increment,
        "white_rank": white_rank,
        "black_rank": black_rank,
        "instant_game": game.is_instant_game,
        "instant_screen": game.is_instant_game,
        "white_display": instant_lobby.display_name(game.white) if game.is_instant_game else "",
        "black_display": instant_lobby.display_name(game.black) if game.is_instant_game else "",
    })


def next_live_ai_game(request, game_id):
    next_game = (
        _live_ai_games_queryset(exclude_game_id=game_id, guest=is_guest(request.user))
        .order_by("-last_move_at", "-timestamp")
        .first()
    )
    return JsonResponse({
        "next_spectate_url": (
            reverse("games:spectate", args=[next_game.pk]) if next_game else None
        ),
        "replay_url": reverse("games:game_detail", args=[game_id]),
    })


# ──────────────────────────────────────────────
# Comment views (HTMX-powered)
# ──────────────────────────────────────────────

def game_comments(request, game_id):
    """Return a page of top-level comments (for HTMX pagination)."""
    game = get_object_or_404(Game, pk=game_id)
    if not can_view_game(request.user, game):
        raise Http404
    replies_qs = Comment.objects.select_related("user").order_by("created_at")
    top_comments = (
        game.comments
        .filter(parent__isnull=True)
        .select_related("user")
        .prefetch_related(
            Prefetch("replies", queryset=replies_qs),
            Prefetch("replies__replies", queryset=replies_qs),
            Prefetch("replies__replies__replies", queryset=replies_qs),
        )
        .order_by("-created_at")
    )
    paginator = Paginator(top_comments, 20)
    page_obj = paginator.get_page(request.GET.get("page", 1))
    comment_count = game.comments.count()
    return render(request, "games/partials/comment_list.html", {
        "page_obj": page_obj,
        "game": game,
        "comment_count": comment_count,
    })


@login_required
@registered_required
def add_comment(request, game_id):
    """Create a comment or reply (POST, returns HTMX partial)."""
    if request.method != "POST":
        return HttpResponse(status=405)

    game = get_object_or_404(Game, pk=game_id)
    content = request.POST.get("content", "").strip()
    parent_id = request.POST.get("parent_id")

    if not content:
        return HttpResponse(
            '<p class="text-red-400 text-sm py-1">Comment cannot be empty.</p>',
            status=422,
        )
    if len(content) > 2000:
        return HttpResponse(
            '<p class="text-red-400 text-sm py-1">Comment too long (max 2 000 characters).</p>',
            status=422,
        )

    parent = None
    depth = 0
    if parent_id:
        parent = Comment.objects.filter(pk=parent_id, game=game).first()
        if parent:
            # Walk up to compute visual depth (capped at 4)
            depth = 1
            p = parent
            while p.parent_id and depth < 4:
                p = Comment.objects.get(pk=p.parent_id)
                depth += 1

    comment = Comment.objects.create(
        user=request.user,
        game=game,
        parent=parent,
        content=content,
    )

    comment_count = game.comments.count()

    html = render_to_string(
        "games/partials/comment.html",
        {"comment": comment, "game": game, "depth": depth, "user": request.user},
        request=request,
    )
    # Out-of-band swap to update the visible comment count
    html += f'\n<span id="comment-count" hx-swap-oob="true">{comment_count}</span>'
    return HttpResponse(html)
