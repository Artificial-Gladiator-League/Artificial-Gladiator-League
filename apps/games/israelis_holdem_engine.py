# ──────────────────────────────────────────────
# apps/games/israelis_holdem_engine.py
#
# Pure game logic for Israelis Hold'em: the same
# board, movement, hitting, bar, bearing off and
# tile moves as apps/games/israelis_engine.py, but
# a different deal and hidden hands.
#
# Deal:
#   • All 28 tiles; the server deals at random, one
#     tile at a time, White first, alternating, until
#     each player holds 8 (HAND_SIZE).  Nobody picks.
#   • The Israelis group rule applies during the deal:
#     A = doubles, B = (0,1)…(0,6), C = the rest.
#     After a player is dealt from A (or B) they cannot
#     be dealt from it again until the opponent was,
#     or the opponent already holds 8.
#   • The other 12 tiles stay unused and secret.
#   • White starts the play phase of the first deal.  The
#     starter then alternates with every re-deal (Black
#     starts deal 2, White deal 3, …) and is also dealt
#     first.
#   • After all 16 dealt tiles are played, all 28 tiles
#     are reshuffled and 8 each are dealt again at once
#     (the dealing events follow the last move's event);
#     the board stays as it is.  That is one round.
#   • Blocked steps are dropped (see israelis_engine):
#     the rest of a tile that cannot be played is lost
#     and the turn passes.  A draw only happens if a
#     whole round passes with no step played, or after
#     MAX_ROUNDS rounds.
#
# Hidden information: a player sees only their own
# unplayed tiles.  Every client / model view comes
# from ``view_for(state, viewer)`` (an allowlist);
# the full state, ``current_fen`` and ``move_list``
# never leave the server.  The pool and the group
# locks exist only inside ``draft_auto`` and are not
# stored.  Deals are seeded (``E.deal_rng``: the stored
# nonce ``state["seed"]``, the deal number and the server
# secret) and replay never re-rolls: ``d:`` events carry
# the exact tiles.
#
# Storage: Game.current_fen = "israelis_holdem <w|b> <json>"
#   Game.move_list = replayable events (server only):
#     "d:w:35"   tile dealt to White (hidden)
#     "p:w:35"   White plays tile (3,5)
#     "m:w:13:10" / "x:w"   as in Israelis
# ──────────────────────────────────────────────
from __future__ import annotations

import json
import random
from typing import TYPE_CHECKING

from apps.games import israelis_engine as E
from apps.games.israelis_engine import (  # pure movement / turn helpers, reused as they are
    ALL_TILES, BAR, BLACK, CHECKERS, COLORS, DECISION_DONE, DECISION_MOVE, DECISION_TILE,
    GROUP_A, GROUP_B, GROUP_C, GROUPS, LOCKED_GROUPS, OFF, WHITE,
    answer_to_action, apply_increment, apply_time_spent, awaiting_done, copy_state, decision,
    legal_answers, legal_steps, normalize_tile, opponent, pip_count, tile_dice, tile_group,
)

if TYPE_CHECKING:
    from apps.games.models import Game


FEN_PREFIX = "israelis_holdem"
HAND_SIZE = 8
DEAL_SIZE = 2 * HAND_SIZE
PHASE_DEAL, PHASE_PLAY = "deal", "play"


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  State setup / serialisation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def new_state(ai: bool = False) -> dict:
    """Start position, UNDEALT (phase "deal"); the first ``draft_auto`` deals."""
    points = [0] * 25
    for p, n in E._START.items():
        points[p] = n
    return {
        "v": 1,
        "ai": bool(ai),
        "phase": PHASE_DEAL,
        "turn": WHITE,
        "points": points,
        "bar": {WHITE: 0, BLACK: 0},
        "off": {WHITE: 0, BLACK: 0},
        "hands": {WHITE: [], BLACK: []},
        "draft_round": 0,  # number of deals made so far = the current deal's number
        "starter": WHITE,  # who is dealt first and moves first this deal; alternates per re-deal
        "seed": None,      # nonce of the deal generator (server only: see ``E.deal_rng``)
        "played": [],      # tiles played in the current deal (public)
        "selected": None,
        "pending": None,
        "turns": 0,
        "rounds": 0,           # deals (rounds) completed so far
        "round_steps": False,  # True once any step was played in the current deal
        "result": None,
    }


def dumps(state: dict) -> str:
    return f"{FEN_PREFIX} {state['turn']} " + json.dumps(state, separators=(",", ":"))


def loads(fen: str) -> dict:
    parts = (fen or "").split(" ", 2)
    if len(parts) != 3 or parts[0] != FEN_PREFIX:
        raise ValueError("Not an Israelis Hold'em position")
    return json.loads(parts[2])


# Undealt: never deal at import time, or every game would share one deal.
STARTING_FEN = dumps(new_state())
AI_STARTING_FEN = dumps(new_state(ai=True))


def uses_models(game) -> bool:
    """True if users' models play the game. Dispatches by ``game_type``: chess / Breakthrough
    always, Israelis per its own state, Hold'em only for AI tables and tournament games."""
    game_type = getattr(game, "game_type", "chess")
    if game_type != FEN_PREFIX:
        return E.uses_models(game)
    if getattr(game, "is_tournament_game", False):
        return True
    try:
        return bool(loads(game.current_fen).get("ai"))
    except (ValueError, TypeError):
        return False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Deal (server-random, group rule, 8 each)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _new_deal_ctx() -> dict:
    return {"pool": {g: list(tiles) for g, tiles in GROUPS.items()},
            "locks": {GROUP_A: None, GROUP_B: None}}


def _group_open(ctx: dict, hands: dict, color: str, group: str) -> bool:
    if group == GROUP_C:
        return True
    return ctx["locks"][group] != color or len(hands[opponent(color)]) >= HAND_SIZE


def draft_options(ctx: dict, hands: dict, color: str) -> list[str]:
    """Tiles ``color`` may be dealt right now (group rule applied)."""
    if len(hands[color]) >= HAND_SIZE:
        return []
    out: list[str] = []
    for group in (GROUP_A, GROUP_B, GROUP_C):
        if _group_open(ctx, hands, color, group):
            out.extend(ctx["pool"][group])
    return out


def _give(state: dict, ctx: dict, color: str, tile: str) -> None:
    group = tile_group(tile)
    ctx["pool"][group].remove(tile)
    state["hands"][color].append(tile)
    if group in LOCKED_GROUPS:
        ctx["locks"][group] = color
    _finish_deal_if_full(state)


def draft_take(state: dict, ctx: dict, color: str, tile: str) -> tuple[bool, str]:
    if tile not in draft_options(ctx, state["hands"], color):
        return False, f"Tile {tile} cannot be dealt now."
    _give(state, ctx, color, tile)
    return True, ""


def _finish_deal_if_full(state: dict) -> None:
    if all(len(state["hands"][c]) >= HAND_SIZE for c in COLORS):
        state["phase"] = PHASE_PLAY
        state["turn"] = E.starter(state)
        state["draft_round"] += 1
        state["played"] = []
        state["selected"] = None


def draft_auto(state: dict, rng=None) -> list[str]:
    """Deal 8 tiles to each player at random (the starter first). Idempotent: returns [] unless
    the tiles are undealt. Without ``rng`` the seeded ``E.deal_rng`` deals. Returns the ``d:``
    events in order (server-only, kept for replay)."""
    if state["phase"] != PHASE_DEAL or state["result"]:
        return []
    rng = rng or E.deal_rng(state)
    ctx = _new_deal_ctx()
    state["hands"] = {WHITE: [], BLACK: []}
    mover = E.starter(state)
    events: list[str] = []
    idle = 0
    while state["phase"] == PHASE_DEAL:
        options = draft_options(ctx, state["hands"], mover)
        if not options and len(state["hands"][mover]) < HAND_SIZE and idle >= 2:
            # Nobody can be dealt under the group rule: lift it rather than stall forever.
            options = [t for g in ctx["pool"] for t in ctx["pool"][g]]
        if options:
            tile = rng.choice(options)
            _give(state, ctx, mover, tile)
            events.append(f"d:{mover}:{tile}")
            idle = 0
        else:
            idle += 1
        mover = opponent(mover)
    return events


def _apply_dealt(state: dict, color: str, tile: str) -> tuple[bool, str]:
    """Replay of a stored ``d:`` event (the server dealt it; no group check)."""
    if state["phase"] != PHASE_DEAL:
        return False, "The tiles are already dealt."
    tile = normalize_tile(tile)
    held = state["hands"][WHITE] + state["hands"][BLACK]
    if tile is None or tile in held or len(state["hands"][color]) >= HAND_SIZE:
        return False, "Bad deal event."
    state["hands"][color].append(tile)
    _finish_deal_if_full(state)
    return True, ""


def _start_new_deal(state: dict) -> None:
    """A re-deal: the starting side alternates (White → Black → White …)."""
    state["starter"] = opponent(E.starter(state))
    state["phase"] = PHASE_DEAL
    state["turn"] = state["starter"]
    state["hands"] = {WHITE: [], BLACK: []}
    state["played"] = []
    state["selected"] = None
    state["round_steps"] = False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Play phase actions (movement code is Israelis')
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _check_turn(state: dict, color: str) -> str:
    if state["result"]:
        return "Game is already finished."
    if state["phase"] != PHASE_PLAY:
        return "The tiles have not been dealt yet."
    if state["turn"] != color:
        return "It is not your turn."
    return ""


def select_tile(state: dict, color: str, tile) -> tuple[bool, str]:
    err = _check_turn(state, color)
    return (False, err) if err else E.select_tile(state, color, tile)


def play_tile(state: dict, color: str, tile) -> tuple[bool, str]:
    err = _check_turn(state, color)
    return (False, err) if err else E.play_tile(state, color, tile, _start_new_deal)


def move(state: dict, color: str, frm, to) -> tuple[bool, str]:
    err = _check_turn(state, color)
    return (False, err) if err else E.move(state, color, frm, to, _start_new_deal)


def done(state: dict, color: str) -> tuple[bool, str]:
    """End the turn. Never deals by itself: after the last tile of a deal it only marks the next
    deal as due (``perform`` deals it at once and logs the ``d:`` events), so replay stays
    deterministic (the ``d:`` events do the dealing). A tile whose rest is blocked ends the turn
    by itself (``E.end_turn``), without Done."""
    err = _check_turn(state, color)
    if err:
        return False, err
    if not awaiting_done(state):
        return False, "Use all of the tile's moves before pressing Done."
    E.end_turn(state, color, _start_new_deal)
    return True, ""


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Events (move_list) — apply / replay / perform
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def apply_event(state: dict, event: str) -> tuple[bool, str]:
    parts = event.split(":")
    kind = parts[0]
    color = parts[1] if len(parts) > 1 else ""
    if color not in COLORS:
        return False, "Bad event"
    if kind == "d" and len(parts) == 3:
        return _apply_dealt(state, color, parts[2])
    if kind == "p" and len(parts) == 3:
        return play_tile(state, color, parts[2])
    if kind == "m" and len(parts) == 4:
        return move(state, color, parts[2], parts[3])
    if kind == "x" and len(parts) == 2:
        return done(state, color)
    return False, "Bad event"


def replay(events) -> list[dict]:
    """FULL server-side states after each event (index 0 = start); stops at the first bad one.
    Never send these to a client: use ``replay_views``."""
    state = new_state()
    states = [copy_state(state)]
    for ev in events or []:
        ok, _ = apply_event(state, ev)
        if not ok:
            break
        states.append(copy_state(state))
    return states


def _redeal_events(state: dict, rng=None) -> list[str]:
    """Deal the next deal at once when the last tile of a deal has just been resolved."""
    return draft_auto(state, rng) if state["phase"] == PHASE_DEAL else []


def perform(state: dict, color: str, action: str, data: dict | None = None, rng=None) -> tuple[bool, str, list[str]]:
    """Apply one client action to ``state``. Returns (ok, error, events_for_move_list).
    ``draft_auto`` takes no data: tiles, seeds and ``d:`` events never come from a client.
    The action that resolves a deal's last tile also deals the next one (its ``d:`` events
    follow the action's own event), and the alternate starter is on move."""
    data = data or {}
    if action == "draft_auto":
        if state["result"]:
            return False, "Game is already finished.", []
        return True, "", draft_auto(state, rng)
    if action == "select_tile":
        ok, err = select_tile(state, color, data.get("tile"))
        return ok, err, []
    if action == "play_tile":
        tile = normalize_tile(data.get("tile"))
        ok, err = play_tile(state, color, tile)
        return ok, err, [f"p:{color}:{tile}"] + _redeal_events(state, rng) if ok else []
    if action == "move":
        frm, to = E.parse_point(data.get("from")), E.parse_point(data.get("to"))
        ok, err = move(state, color, frm, to)
        return ok, err, [f"m:{color}:{frm}:{to}"] + _redeal_events(state, rng) if ok else []
    if action == "done":
        ok, err = done(state, color)
        return ok, err, [f"x:{color}"] + _redeal_events(state, rng) if ok else []
    return False, "Unknown action.", []


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Redacted views (allowlist) — the ONLY way state leaves the server
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def view_for(state: dict, viewer) -> dict:
    """What ``viewer`` ('w', 'b' or None) may see. Built field by field from an allowlist."""
    viewer = viewer if viewer in COLORS else None
    mover_view = (viewer is not None and viewer == state["turn"]
                  and state["phase"] == PHASE_PLAY and not state["result"])
    hands = {WHITE: [], BLACK: []}
    if viewer is not None:
        hands[viewer] = sorted(state["hands"][viewer])
    pending = state.get("pending")
    return {
        "v": 1,
        "game": FEN_PREFIX,
        "ai": bool(state.get("ai")),
        "phase": state["phase"],
        "turn": state["turn"],
        "starter": E.starter(state),
        "points": list(state["points"]),
        "bar": dict(state["bar"]),
        "off": dict(state["off"]),
        "hands": hands,
        "hand_counts": {c: len(state["hands"][c]) for c in COLORS},
        "deal": state["draft_round"],
        "deal_size": DEAL_SIZE,
        "played": [{"player": p["player"], "tile": p["tile"]} for p in state["played"]],
        "pending": ({"tile": pending["tile"], "dice": list(pending["dice"]),
                     "steps": [dict(s) for s in pending["steps"]]} if pending else None),
        "selected": state.get("selected") if mover_view else None,
        "legal_steps": legal_steps(state) if mover_view else [],
        "can_done": bool(mover_view and awaiting_done(state)),
        "pips": {c: pip_count(state, c) for c in COLORS},
        "turns": state["turns"],
        "result": dict(state["result"]) if state["result"] else None,
    }


def public_events(events) -> list[str]:
    """``move_list`` for clients: ``d:`` events removed; each run of them becomes one public
    marker ``n:<deal number>``."""
    out: list[str] = []
    deal_no = 0
    prev_dealt = False
    for ev in events or []:
        if ev.startswith("d:"):
            if not prev_dealt:
                deal_no += 1
                out.append(f"n:{deal_no}")
            prev_dealt = True
            continue
        prev_dealt = False
        out.append(ev)
    return out


def replay_views(events) -> tuple[list[str], list[dict]]:
    """Server-side replay, redacted afterwards: (public events, views with viewer=None).
    views[0] is the start position; views[i + 1] is the board after public event i."""
    states = replay(events)
    events = list(events or [])[: len(states) - 1]
    pub: list[str] = []
    views = [view_for(states[0], None)]
    deal_no = 0
    for i, ev in enumerate(events):
        if ev.startswith("d:"):
            if i == 0 or not events[i - 1].startswith("d:"):
                deal_no += 1
                pub.append(f"n:{deal_no}")
            if i + 1 < len(events) and events[i + 1].startswith("d:"):
                continue
            views.append(view_for(states[i + 1], None))
            continue
        pub.append(ev)
        views.append(view_for(states[i + 1], None))
    return pub, views


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Model interface — a model sees ONLY the mover's redacted view
#
#  ``fen`` = "israelis_holdem <w|b> <json>": view_for(state, mover)
#  without "selected", plus
#    "decision": "tile" | "move" | "done"
#    "legal":    legal answers ("35", "13/10", "done")
#  Dealing is never a model decision; the platform deals and
#  presses Done.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def model_position(state: dict, mover: str | None = None) -> str:
    mover = mover or state["turn"]
    view = view_for(state, mover)
    view.pop("selected", None)
    view["decision"] = decision(state)
    view["legal"] = legal_answers(state) if mover == state["turn"] else []
    return f"{FEN_PREFIX} {mover} " + json.dumps(view, separators=(",", ":"))


def is_legal_answer(fen: str, answer) -> bool:
    try:
        data = loads(fen)
    except (ValueError, TypeError):
        return False
    return isinstance(answer, str) and answer.strip() in data.get("legal", [])


def sample_model_positions() -> list[tuple[str, str]]:
    """Deterministic (fen, player) positions covering the three decisions, in the real
    redacted format, for model checks."""
    rng = random.Random(7)
    s = new_state(ai=True)
    draft_auto(s, rng)
    out = [(model_position(s), s["turn"])]                       # tile
    tile = next(t for t in sorted(s["hands"][WHITE]) if len(tile_dice(t)) == 2)
    play_tile(s, WHITE, tile)
    out.append((model_position(s), s["turn"]))                   # move
    while s["pending"] and s["pending"]["dice"] and not s["result"]:
        st = legal_steps(s)[0]
        move(s, WHITE, st["from"], st["to"])
    if s["pending"] and not s["result"]:
        out.append((model_position(s), s["turn"]))               # done
    return out


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Game-model wrappers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def load(game: Game) -> dict:
    try:
        return loads(game.current_fen)
    except (ValueError, TypeError):
        # Rebuild from the (server-only) event log if the stored position is not a Hold'em one.
        return replay(game.move_list)[-1]


def make_action(game: Game, color: str, action: str, data: dict | None = None, rng=None) -> tuple[bool, str]:
    """Validate and apply an action to a Game instance (caller saves, under a row lock)."""
    if game.is_finished:
        return False, "Game is already finished."
    state = load(game)
    ok, err, events = perform(state, color, action, data, rng)
    if not ok:
        return False, err
    game.current_fen = dumps(state)
    if events:
        game.move_list = list(game.move_list or []) + events
    if state["result"]:
        E._apply_outcome(game, state["result"])
    return True, ""


def last_move_event(events) -> tuple[int, str] | None:
    """The move a Back may reverse. Once a move has triggered the next (secret) deal it is final:
    taking it back would let the player look at the new hand first."""
    return E.last_move_event(events, across_deal=False)


def undo_last_move(game: Game, color: str) -> tuple[bool, str]:
    """Reverse ``color``'s last move (see ``E.undo_last_move``); the caller saves."""
    return E.undo_last_move(game, color, replay, load, dumps, across_deal=False)
