# ──────────────────────────────────────────────
# apps/games/israelis_engine.py
#
# Pure game logic for Israelis — a backgammon
# variant in which the dice are replaced by a
# double-six domino set (port of Israelis.lud).
#
# Rules:
#   • Standard backgammon board and start position,
#     15 checkers each, bar, hitting a blot, bearing
#     off.  First to bear off all 15 checkers wins.
#   • 28 tiles split in three public groups:
#       A = the 7 doubles, B = the 6 zero tiles
#       (0,1)…(0,6), C = the other 15 tiles.
#   • SELECTION: players alternately take one tile
#     until each holds 14.  Taking from A (or B)
#     locks that group for the taker until the
#     opponent has taken from it too (the lock is
#     lifted when the opponent already has 14).
#   • PLAY: White starts the first round; the starter
#     then alternates with every re-deal (Black starts
#     round 2, White round 3, …) and also picks first.
#     The re-deal happens at once, when the last tile
#     of a round is resolved, and the starter moves
#     first.  A turn = exactly one tile
#     from the own (public) hand: (X,Y) = moves of X
#     and Y in either order, (X,X) = four moves of X,
#     (0,X) = one move of X, (0,0) = pass.
#   • When all 28 tiles are played a new Selection
#     phase starts.
#   • Blocked steps are dropped: the mover plays as
#     many steps of the tile as legally possible, in
#     order.  When a step cannot be played, the rest
#     of the tile is lost and the turn passes (a tile
#     with no playable step is simply used up).  There
#     is no "play the larger die" rule.
#   • Bearing off the 15th checker wins at once, even
#     with steps left on the tile (checked first).
#   • A draw happens only if a whole round (all 28
#     tiles played) passes with no step played by
#     either player, or, as a safety net, after
#     MAX_ROUNDS rounds.
#
# Board encoding (absolute points 1..24):
#   points[p] > 0 → White checkers, < 0 → Black.
#   White moves 24 → 1 (home 1..6) and bears off
#   below 1; Black moves 1 → 24 (home 19..24).
#   White enters from the bar on 25-d, Black on d.
#
# Storage: Game.current_fen = "israelis <w|b> <json>"
#   (parts[1] is the side to move, like the chess /
#   Breakthrough FEN, so Game.turn_color works).
#   Game.move_list = replayable event strings:
#     "d:w:35"      White drafts tile (3,5)
#     "p:w:35"      White plays tile (3,5)
#     "m:w:13:10"   White moves 13 → 10 (bar / off
#                   are written literally)
#     "x:w"         White presses Done
#   Deals are random but server-seeded: ``state["seed"]``
#   (a public nonce, created at the first deal) plus the
#   server secret and the deal number seed the generator,
#   so clients cannot predict later deals.  Replay never
#   re-rolls: the ``d:`` events carry the exact tiles.
#
# All functions operate on plain dicts or Game
# instances — no ORM queries, so they stay
# testable in isolation.
# ──────────────────────────────────────────────
from __future__ import annotations

import json
import random
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from apps.games.models import Game


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Constants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
WHITE = "w"
BLACK = "b"
COLORS = (WHITE, BLACK)
FEN_PREFIX = "israelis"

CHECKERS = 15
HAND_SIZE = 14
MAX_ROUNDS = 300  # safety net for AI playouts: a draw after this many rounds
BAR = "bar"
OFF = "off"
BAR_ENTRY_MSG = "You have a checker on the bar: choose a tile that can enter it."

ALL_TILES = [f"{x}{y}" for x in range(7) for y in range(x, 7)]
GROUP_A, GROUP_B, GROUP_C = "A", "B", "C"
LOCKED_GROUPS = (GROUP_A, GROUP_B)

# Standard backgammon start: White 24×2, 13×5, 8×3, 6×5 (mirrored for Black).
_START = {24: 2, 13: 5, 8: 3, 6: 5, 1: -2, 12: -5, 17: -3, 19: -5}


def tile_group(tile: str) -> str:
    x, y = int(tile[0]), int(tile[1])
    if x == y:
        return GROUP_A
    if x == 0:
        return GROUP_B
    return GROUP_C


GROUPS = {g: [t for t in ALL_TILES if tile_group(t) == g] for g in (GROUP_A, GROUP_B, GROUP_C)}


def tile_dice(tile: str) -> list[int]:
    """The backgammon moves a tile grants: (X,Y)→[X,Y], (X,X)→[X]*4, (0,X)→[X], (0,0)→[]."""
    x, y = int(tile[0]), int(tile[1])
    if x == y:
        return [x] * 4 if x > 0 else []
    if x == 0:
        return [y]
    return [x, y]


def normalize_tile(tile) -> str | None:
    """Accept "35", "53", "3-5", "(3,5)" … → canonical "35"; None if not a tile."""
    if not isinstance(tile, str):
        return None
    digits = [c for c in tile if c.isdigit()]
    if len(digits) != 2:
        return None
    x, y = sorted(int(d) for d in digits)
    if y > 6:
        return None
    return f"{x}{y}"


def opponent(color: str) -> str:
    return BLACK if color == WHITE else WHITE


def _sign(color: str) -> int:
    return 1 if color == WHITE else -1


def starter(state: dict) -> str:
    """Who starts the current round (a state without the field is a first-round one)."""
    return state.get("starter", WHITE)


def deal_rng(state: dict) -> random.Random:
    """The generator of the current deal: seeded from the state's nonce (created on first use,
    so every game gets its own), the deal number and the server secret, so the same state
    always deals the same tiles while a client cannot work the next deal out from the state."""
    if not state.get("seed"):
        state["seed"] = secrets.token_hex(8)
    try:
        from django.conf import settings
        secret = settings.SECRET_KEY
    except Exception:  # no configured Django (isolated use of the engine)
        secret = ""
    return random.Random(f"{secret}:{state['seed']}:{state['draft_round']}")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  State setup / serialisation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _fresh_pool() -> dict:
    return {g: list(tiles) for g, tiles in GROUPS.items()}


def new_state(ai: bool = False) -> dict:
    """Start position, Selection phase, all 28 tiles in the shared groups.

    ``ai`` marks a game played by users' models (AI-vs-AI lobby table or tournament);
    otherwise the game is a human table (Human vs Human).
    """
    points = [0] * 25
    for p, n in _START.items():
        points[p] = n
    return {
        "v": 1,
        "ai": bool(ai),
        "phase": "selection",
        "turn": WHITE,
        "points": points,
        "bar": {WHITE: 0, BLACK: 0},
        "off": {WHITE: 0, BLACK: 0},
        "pool": _fresh_pool(),
        "hands": {WHITE: [], BLACK: []},
        "locks": {GROUP_A: None, GROUP_B: None},
        "draft_log": [],
        "draft_round": 0,
        "starter": WHITE,      # who picks first and moves first this round; alternates per re-deal
        "seed": None,          # nonce of the deal generator (server only: see ``deal_rng``)
        "played": [],
        "selected": None,
        "pending": None,
        "turns": 0,
        "rounds": 0,          # rounds completed so far
        "round_steps": False,  # True once any step was played in the current round
        "result": None,
    }


def dumps(state: dict) -> str:
    return f"{FEN_PREFIX} {state['turn']} " + json.dumps(state, separators=(",", ":"))


def loads(fen: str) -> dict:
    parts = (fen or "").split(" ", 2)
    if len(parts) != 3 or parts[0] != FEN_PREFIX:
        raise ValueError("Not an Israelis position")
    return json.loads(parts[2])


def copy_state(state: dict) -> dict:
    return json.loads(json.dumps(state))


STARTING_FEN = dumps(new_state())
AI_STARTING_FEN = dumps(new_state(ai=True))


def uses_models(game) -> bool:
    """True if the game is played by users' models: every chess / Breakthrough game, and
    Israelis AI-vs-AI tables and tournament games (not Israelis human tables)."""
    if getattr(game, "game_type", "chess") != FEN_PREFIX:
        return True
    try:
        return bool(loads(game.current_fen).get("ai"))
    except (ValueError, TypeError):
        return False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Selection phase
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _group_open(state: dict, color: str, group: str) -> bool:
    if group == GROUP_C:
        return True
    return state["locks"][group] != color or len(state["hands"][opponent(color)]) >= HAND_SIZE


def draft_options(state: dict, color: str) -> list[str]:
    """Tiles ``color`` may take right now (group-lock rule applied)."""
    if state["phase"] != "selection" or len(state["hands"][color]) >= HAND_SIZE:
        return []
    out: list[str] = []
    for group in (GROUP_A, GROUP_B, GROUP_C):
        if _group_open(state, color, group):
            out.extend(state["pool"][group])
    return out


def draft_take(state: dict, color: str, tile: str) -> tuple[bool, str]:
    """``color`` takes ``tile`` from the shared groups; ends the phase when both hold 14."""
    if tile not in draft_options(state, color):
        return False, f"Tile {tile} cannot be taken now."
    group = tile_group(tile)
    state["pool"][group].remove(tile)
    state["hands"][color].append(tile)
    if group in LOCKED_GROUPS:
        state["locks"][group] = color
    state["draft_log"].append({"player": color, "tile": tile, "group": group})
    if all(len(state["hands"][c]) >= HAND_SIZE for c in COLORS):
        state["phase"] = "play"
        state["turn"] = starter(state)
        state["draft_round"] += 1
    return True, ""


def draft_auto(state: dict, rng=None) -> list[str]:
    """Random draft for both players (the round's starter first, alternating; a side with no
    legal pick passes).  Without ``rng`` the seeded ``deal_rng`` deals.  Returns the drafted
    tiles' events in order."""
    if state["phase"] != "selection":
        return []
    rng = rng or deal_rng(state)
    mover = starter(state)
    events: list[str] = []
    while state["phase"] == "selection":
        options = draft_options(state, mover)
        if options:
            tile = rng.choice(options)
            draft_take(state, mover, tile)
            events.append(f"d:{mover}:{tile}")
        mover = opponent(mover)
    return events


def _start_new_selection(state: dict) -> None:
    """A re-deal: the starting side alternates (White → Black → White …)."""
    state["starter"] = opponent(starter(state))
    state["phase"] = "selection"
    state["turn"] = state["starter"]
    state["pool"] = _fresh_pool()
    state["hands"] = {WHITE: [], BLACK: []}
    state["locks"] = {GROUP_A: None, GROUP_B: None}
    state["played"] = []
    state["draft_log"] = []
    state["selected"] = None
    state["round_steps"] = False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Backgammon movement
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _distance(color: str, point: int) -> int:
    """Pips from ``point`` to bearing off."""
    return point if color == WHITE else 25 - point


def all_home(state: dict, color: str) -> bool:
    if state["bar"][color]:
        return False
    s = _sign(color)
    pts = state["points"]
    outside = range(7, 25) if color == WHITE else range(1, 19)
    return not any(pts[p] * s > 0 for p in outside)


def _can_land(state: dict, color: str, point: int) -> bool:
    return state["points"][point] * _sign(color) >= -1


def step_target(state: dict, color: str, frm, die: int):
    """Where moving from ``frm`` by ``die`` lands (point / "off"), or None if illegal."""
    s = _sign(color)
    pts = state["points"]
    if state["bar"][color]:
        if frm != BAR:
            return None  # checkers on the bar must enter first
        t = 25 - die if color == WHITE else die
        return t if _can_land(state, color, t) else None
    if frm == BAR or not isinstance(frm, int) or not 1 <= frm <= 24 or pts[frm] * s <= 0:
        return None
    t = frm - die if color == WHITE else frm + die
    if 1 <= t <= 24:
        return t if _can_land(state, color, t) else None
    if not all_home(state, color):
        return None
    dist = _distance(color, frm)
    if dist == die:
        return OFF
    farther = range(frm + 1, 7) if color == WHITE else range(19, frm)
    if dist < die and not any(pts[p] * s > 0 for p in farther):
        return OFF
    return None


def _sources(state: dict, color: str) -> list:
    if state["bar"][color]:
        return [BAR]
    s = _sign(color)
    return [p for p in range(1, 25) if state["points"][p] * s > 0]


def legal_steps_for(state: dict, color: str, dice) -> list[dict]:
    out = []
    for die in sorted(set(dice)):
        for frm in _sources(state, color):
            t = step_target(state, color, frm, die)
            if t is not None:
                out.append({"from": frm, "to": t, "die": die})
    return out


def legal_steps(state: dict) -> list[dict]:
    """Single checker moves available to the mover with the tile being played."""
    pending = state.get("pending")
    if state["result"] or state["phase"] != "play" or not pending or not pending["dice"]:
        return []
    return legal_steps_for(state, state["turn"], pending["dice"])


def apply_step(state: dict, color: str, frm, to) -> bool:
    """Move one checker (no legality check). Returns True if a blot was hit."""
    s = _sign(color)
    pts = state["points"]
    if frm == BAR:
        state["bar"][color] -= 1
    else:
        pts[frm] -= s
    if to == OFF:
        state["off"][color] += 1
        return False
    hit = pts[to] * s == -1
    if hit:
        pts[to] = 0
        state["bar"][opponent(color)] += 1
    pts[to] += s
    return hit


def can_enter(state: dict, color: str, tile: str) -> bool:
    """True if one of the tile's steps can enter a checker from the bar (doubles: any of the 4
    equal steps; (0,X): its single step; (0,0): never)."""
    return any(step_target(state, color, BAR, die) is not None for die in set(tile_dice(tile)))


def tile_allowed(state: dict, color: str, tile: str) -> bool:
    """Mandatory bar entry at tile choice: with a checker on the bar, only tiles that can enter
    may be chosen while at least one tile in hand can; if none can, any tile may be (burned)."""
    if not state["bar"][color]:
        return True
    return can_enter(state, color, tile) or not any(can_enter(state, color, t) for t in set(state["hands"][color]))


def die_for_step(state: dict, color: str, dice, frm, to) -> int | None:
    """The die that moves ``frm`` → ``to`` (smallest one for an overshooting bear-off)."""
    for die in sorted(set(dice)):
        if step_target(state, color, frm, die) == to:
            return die
    return None


def parse_point(value):
    if value in (BAR, OFF):
        return value
    try:
        p = int(value)
    except (TypeError, ValueError):
        return None
    return p if 1 <= p <= 24 else None


def pip_count(state: dict, color: str) -> int:
    s = _sign(color)
    pips = sum(_distance(color, p) * state["points"][p] * s
               for p in range(1, 25) if state["points"][p] * s > 0)
    return pips + 25 * state["bar"][color]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Play phase actions (pure, on a state dict)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def awaiting_done(state: dict) -> bool:
    p = state.get("pending")
    return bool(p) and not p["dice"] and not state["result"]


def _check_turn(state: dict, color: str) -> str:
    if state["result"]:
        return "Game is already finished."
    if state["phase"] != "play":
        return "Tile selection is in progress."
    if state["turn"] != color:
        return "It is not your turn."
    return ""


def end_turn(state: dict, color: str, new_round=None) -> None:
    """Clear the tile, pass the turn; when both hands are empty the round is over.

    A round without a single step played is a draw, as is the ``MAX_ROUNDS``-th round;
    otherwise ``new_round`` (default: a new Selection phase) starts the next one.
    """
    state["pending"] = None
    state["turns"] += 1
    state["turn"] = opponent(color)
    if state["hands"][WHITE] or state["hands"][BLACK]:
        return
    state["rounds"] = state.get("rounds", 0) + 1
    if not state.get("round_steps", True):
        state["result"] = {"winner": None, "reason": "no_progress"}
    elif state["rounds"] >= MAX_ROUNDS:
        state["result"] = {"winner": None, "reason": "round_cap"}
    else:
        (new_round or _start_new_selection)(state)


def _after_step_or_tile(state: dict, color: str, new_round=None) -> None:
    """Win first (even with steps left on the tile); then a blocked step drops the rest of
    the tile and the turn passes."""
    if state["off"][color] >= CHECKERS:
        state["result"] = {"winner": color, "reason": "bear_off"}
    elif state["pending"]["dice"] and not legal_steps(state):
        end_turn(state, color, new_round)


def select_tile(state: dict, color: str, tile) -> tuple[bool, str]:
    err = _check_turn(state, color)
    if err:
        return False, err
    if state["pending"]:
        return False, "A tile is already being played."
    if tile is None:
        state["selected"] = None
        return True, ""
    tile = normalize_tile(tile)
    if tile not in state["hands"][color]:
        return False, "That tile is not in your hand."
    if not tile_allowed(state, color, tile):
        return False, BAR_ENTRY_MSG
    state["selected"] = tile
    return True, ""


def play_tile(state: dict, color: str, tile, new_round=None) -> tuple[bool, str]:
    err = _check_turn(state, color)
    if err:
        return False, err
    if state["pending"]:
        return False, "A tile is already being played."
    tile = normalize_tile(tile)
    if tile not in state["hands"][color]:
        return False, "That tile is not in your hand."
    if not tile_allowed(state, color, tile):
        return False, BAR_ENTRY_MSG
    state["hands"][color].remove(tile)
    state["played"].append({"player": color, "tile": tile})
    state["selected"] = None
    state["pending"] = {"tile": tile, "dice": tile_dice(tile), "steps": []}
    _after_step_or_tile(state, color, new_round)
    return True, ""


def move(state: dict, color: str, frm, to, new_round=None) -> tuple[bool, str]:
    err = _check_turn(state, color)
    if err:
        return False, err
    pending = state["pending"]
    if not pending:
        return False, "Play a tile first."
    if not pending["dice"]:
        return False, "This tile has no moves left — press Done."
    frm, to = parse_point(frm), parse_point(to)
    die = die_for_step(state, color, pending["dice"], frm, to)
    if frm is None or to is None or die is None:
        return False, "Illegal move."
    hit = apply_step(state, color, frm, to)
    pending["dice"].remove(die)
    pending["steps"].append({"from": frm, "to": to, "die": die, "hit": hit})
    state["round_steps"] = True
    _after_step_or_tile(state, color, new_round)
    return True, ""


def done(state: dict, color: str, new_round=None) -> tuple[bool, str]:
    err = _check_turn(state, color)
    if err:
        return False, err
    if not awaiting_done(state):
        return False, "Use all of the tile's moves before pressing Done."
    end_turn(state, color, new_round)
    return True, ""


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Events (move_list) — apply / replay
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _fmt_point(p) -> str:
    return str(p)


def apply_event(state: dict, event: str) -> tuple[bool, str]:
    parts = event.split(":")
    kind = parts[0]
    color = parts[1] if len(parts) > 1 else ""
    if color not in COLORS:
        return False, f"Bad event {event!r}"
    if kind == "d" and len(parts) == 3:
        return draft_take(state, color, parts[2])
    if kind == "p" and len(parts) == 3:
        return play_tile(state, color, parts[2])
    if kind == "m" and len(parts) == 4:
        return move(state, color, parts[2], parts[3])
    if kind == "x" and len(parts) == 2:
        return done(state, color)
    return False, f"Bad event {event!r}"


def replay(events) -> list[dict]:
    """State after each event (index 0 = start position); stops at the first bad event."""
    state = new_state()
    states = [copy_state(state)]
    for ev in events or []:
        ok, _ = apply_event(state, ev)
        if not ok:
            break
        states.append(copy_state(state))
    return states


def redeal_events(state: dict, rng=None) -> list[str]:
    """Deal the next round at once when the last tile of a round has just been resolved
    (the engine is then in a fresh Selection); returns the deal events to log after the move."""
    if state["result"] or state["phase"] != "selection":
        return []
    return draft_auto(state, rng)


def perform(state: dict, color: str, action: str, data: dict | None = None, rng=None) -> tuple[bool, str, list[str]]:
    """Apply one client action to ``state``. Returns (ok, error, events_for_move_list).

    The action that resolves the round's last tile also deals the next round (its ``d:``
    events follow the action's own event), and the alternate starter is on move."""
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
        return ok, err, [f"p:{color}:{tile}"] + redeal_events(state, rng) if ok else []
    if action == "move":
        frm, to = parse_point(data.get("from")), parse_point(data.get("to"))
        ok, err = move(state, color, frm, to)
        return ok, err, [f"m:{color}:{_fmt_point(frm)}:{_fmt_point(to)}"] + redeal_events(state, rng) if ok else []
    if action == "done":
        ok, err = done(state, color)
        return ok, err, [f"x:{color}"] + redeal_events(state, rng) if ok else []
    return False, f"Unknown action {action!r}", []


def client_view(state: dict) -> dict:
    """State plus derived data the board UI needs (legal steps, Done availability)."""
    view = copy_state(state)
    view.pop("seed", None)  # server only
    view["legal_steps"] = legal_steps(state)
    view["can_done"] = awaiting_done(state)
    view["pips"] = {c: pip_count(state, c) for c in COLORS}
    return view


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Model interface (users' models in the sandbox)
#
#  A model's get_move(state, fen, player) receives
#  ``fen`` = "israelis <w|b> <json>"; the JSON is
#  the board view plus "decision" and "legal":
#    "tile" → answer a tile from the hand, "35"
#    "move" → answer one checker move, "13/10",
#             "bar/22" or "6/off"
#    "done" → answer "done"
#  The draft is never a model decision (the
#  server deals tiles at random), and the platform
#  presses Done for a model automatically.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
DECISION_TILE, DECISION_MOVE, DECISION_DONE = "tile", "move", "done"


def decision(state: dict) -> str | None:
    """What the side to move must decide now, or None (selection phase / game over)."""
    if state["result"] or state["phase"] != "play":
        return None
    pending = state.get("pending")
    if not pending:
        return DECISION_TILE
    return DECISION_MOVE if pending["dice"] else DECISION_DONE


def legal_answers(state: dict) -> list[str]:
    d = decision(state)
    if d == DECISION_TILE:
        color = state["turn"]
        return sorted(t for t in set(state["hands"][color]) if tile_allowed(state, color, t))
    if d == DECISION_MOVE:
        out = []
        for st in legal_steps(state):
            ans = f"{st['from']}/{st['to']}"
            if ans not in out:
                out.append(ans)
        return out
    if d == DECISION_DONE:
        return ["done"]
    return []


def model_position(state: dict) -> str:
    """The position string sent to a user's model (see the block comment above)."""
    view = client_view(state)
    view.pop("draft_log", None)
    view.pop("selected", None)
    view["decision"] = decision(state)
    view["legal"] = legal_answers(state)
    return f"{FEN_PREFIX} {state['turn']} " + json.dumps(view, separators=(",", ":"))


def answer_to_action(state: dict, answer) -> tuple[str, dict] | None:
    """Map a model's answer to a ``perform`` action, or None if it is not a legal answer."""
    if not isinstance(answer, str):
        return None
    answer = answer.strip()
    d = decision(state)
    if d is None or answer not in legal_answers(state):
        return None
    if d == DECISION_TILE:
        return "play_tile", {"tile": answer}
    if d == DECISION_MOVE:
        frm, _, to = answer.partition("/")
        return "move", {"from": frm, "to": to}
    return "done", {}


def is_legal_answer(fen: str, answer) -> bool:
    """Legality of a model answer for a ``model_position`` string."""
    try:
        data = loads(fen)
    except (ValueError, TypeError):
        return False
    return isinstance(answer, str) and answer.strip() in data.get("legal", [])


def sample_model_positions() -> list[tuple[str, str]]:
    """Deterministic (fen, player) positions covering the three decisions, for model checks."""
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
        # Rebuild from the event log if the stored position is not an Israelis one.
        return replay(game.move_list)[-1]


def make_action(game: Game, color: str, action: str, data: dict | None = None, rng=None) -> tuple[bool, str]:
    """Validate and apply an action to a Game instance (caller saves).

    The outcome (bear-off win / zero-progress or round-cap draw) is written onto the game.
    """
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
        _apply_outcome(game, state["result"])
    return True, ""


def last_move_event(events, across_deal: bool = True) -> tuple[int, str] | None:
    """(index, color) of the last player event ("p"/"m"/"x") of ``events`` that a Back may reverse.

    The ``d:`` events that follow it (the re-deal after the round's last tile) are skipped, unless
    ``across_deal`` is False: then a move that triggered a re-deal can no longer be taken back."""
    events = list(events or [])
    end = len(events)
    while end and events[end - 1].startswith("d:"):
        end -= 1
    if not end or (end != len(events) and not across_deal):
        return None
    parts = events[end - 1].split(":")
    if parts[0] not in ("p", "m", "x") or len(parts) < 2 or parts[1] not in COLORS:
        return None
    return end - 1, parts[1]


def undo_last_move(game: Game, color: str, replay_fn=None, load_fn=None, dumps_fn=None,
                   across_deal: bool = True) -> tuple[bool, str]:
    """Reverse ``color``'s last move (a tile, a checker step or Done, with the re-deal it
    triggered) on a Game instance (caller saves, under a row lock).

    Only the very last move of the game can be taken back, and only by the player who made it.
    The position is rebuilt by replaying the event log without that move; the deal nonce is kept,
    so the next deal comes out exactly as it would have."""
    replay_fn, load_fn, dumps_fn = replay_fn or replay, load_fn or load, dumps_fn or dumps
    if game.is_finished:
        return False, "Game is already finished."
    last = last_move_event(game.move_list, across_deal)
    if last is None:
        return False, "There is no move to take back."
    index, mover = last
    if mover != color:
        return False, "Only your own last move can be taken back."
    kept = list(game.move_list)[:index]
    states = replay_fn(kept)
    if len(states) != len(kept) + 1:
        return False, "The previous position could not be restored."
    current = load_fn(game)
    state = states[-1]
    state["seed"] = current.get("seed")
    state["ai"] = current.get("ai", False)
    game.current_fen = dumps_fn(state)
    game.move_list = kept
    return True, ""


def _apply_outcome(game: Game, result: dict) -> None:
    from apps.games.models import Game as GameModel

    game.result_reason = result["reason"]
    winner = result.get("winner")
    if winner == WHITE:
        game.status = GameModel.Status.WHITE_WINS
        game.result = GameModel.Result.WHITE_WIN
        game.winner = game.white
    elif winner == BLACK:
        game.status = GameModel.Status.BLACK_WINS
        game.result = GameModel.Result.BLACK_WIN
        game.winner = game.black
    else:
        game.status = GameModel.Status.DRAW
        game.result = GameModel.Result.DRAW
        game.winner = None


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Clock / increment  (same signature as the
#  Breakthrough engine; *color* is 'w' or 'b')
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def apply_increment(game: Game, color: str) -> None:
    if color == WHITE:
        game.white_time += game.increment
    else:
        game.black_time += game.increment


# The board shows a deal tile by tile (DRAFT_STEP_MS, plus a closing pause, in israelis_board.html):
# no clock may run while it does.
DRAFT_STEP_SECONDS = 0.17
DRAFT_END_PAUSE_SECONDS = 0.9


def deal_animation_seconds(state: dict) -> float:
    return len(state["draft_log"]) * DRAFT_STEP_SECONDS + DRAFT_END_PAUSE_SECONDS


def apply_time_spent(game: Game, color: str, elapsed: float) -> None:
    """Subtract elapsed seconds; a clock reaching 0 is a timeout loss."""
    from apps.games.models import Game as GameModel

    if color == WHITE:
        game.white_time = max(0.0, game.white_time - elapsed)
        if game.white_time <= 0:
            game.status = GameModel.Status.TIMEOUT_WHITE
            game.result = GameModel.Result.BLACK_WIN
            game.result_reason = "timeout"
            game.winner = game.black
    else:
        game.black_time = max(0.0, game.black_time - elapsed)
        if game.black_time <= 0:
            game.status = GameModel.Status.TIMEOUT_BLACK
            game.result = GameModel.Result.WHITE_WIN
            game.result_reason = "timeout"
            game.winner = game.white
