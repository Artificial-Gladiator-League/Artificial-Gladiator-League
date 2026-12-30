# ──────────────────────────────────────────────
# apps/games/ishkuka_engine.py
#
# Pure game logic for Ishkuka, a 12×12 chess variant
# (port of Ishkuka.lud, the source of truth).
#
# Rules:
#   • Queen: one step. Royal: checkmating it wins.
#   • King: slides like an orthodox queen (not royal).
#   • Oracle: one step. May transform instead of moving
#     (K R B N S J P) while not attacked, once one of its
#     owner's pieces has been captured. If it is
#     attacked and no legal move saves it, the player
#     moves another piece and the Oracle is removed.
#   • Spy: slides 1-3 squares, or leaps like a knight.
#   • Joker: moves like the piece that moved last.
#   • Pawn: one step forward or back, captures diagonally
#     forward, long first move from its 2nd (up to 4) or
#     4th (up to 2) rank, promotes on the last rank.
#   • En passant: on the very next turn only, a pawn (not
#     a Joker) may move diagonally forward onto any square
#     a long first move skipped, taking that pawn.
#   • No legal move: a loss if the Queen is attacked,
#     otherwise a draw.
#   • Insufficient material, a draw: only the Queens plus
#     Jokers, or one Knight, or Bishops all on one square
#     colour. Checkmate and stalemate come first.
#
# Beyond the .lud (site rules):
#   • A promotion may not leave the own Queen or Oracle
#     attacked; a pawn move with no safe choice is illegal.
#   • Draw by threefold repetition, or after 100 moves by
#     each player with no capture, promotion, transform or
#     Oracle removal. Checkmate comes first.
#
# Storage: Game.current_fen = "ishkuka <w|b> <json>"
#   (parts[1] is the side to move, so Game.turn_color works).
#   Game.move_list = move strings:
#     "e4e6"       move (castling is the Queen / Oracle move)
#     "d11d12=S"   pawn move with promotion
#     "e1=N"       the Oracle on e1 transforms into a Knight
#
# No ORM queries, so everything stays testable in isolation.
# ──────────────────────────────────────────────
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, NamedTuple

from apps.games.israelis_engine import _apply_outcome, apply_increment, apply_time_spent  # noqa: F401

if TYPE_CHECKING:
    from apps.games.models import Game


WHITE = "w"
BLACK = "b"
COLORS = (WHITE, BLACK)
FEN_PREFIX = "ishkuka"

SIZE = 12
FILES = "abcdefghijkl"
EMPTY = "."
PROMOTION_TYPES = "KRBNSJ"
TRANSFORM_TYPES = "KRBNSJP"
MOVE_LIMIT_PLIES = 200
REPETITION_COUNT = 3

_BACK_RANK = "R.B.OKJQ.B.R"    # rank 1 / 12
_KNIGHT_RANK = ".N.S....S.N."  # rank 3 / 10: Knights on b and k, Spies on d and i
_ARMY = {
    **{piece: (_BACK_RANK + _KNIGHT_RANK).count(piece) for piece in set(_BACK_RANK + _KNIGHT_RANK) - {"."}},
    "P": 12,
}  # pieces each side starts with
_ORTHOGONAL = ((1, 0), (-1, 0), (0, 1), (0, -1))
_DIAGONAL = ((1, 1), (1, -1), (-1, 1), (-1, -1))
_ALL_DIRS = _ORTHOGONAL + _DIAGONAL
_KNIGHT = ((1, 2), (2, 1), (2, -1), (1, -2), (-1, -2), (-2, -1), (-2, 1), (-1, 2))
# piece: (directions, longest slide)
_SLIDES = {
    "Q": (_ALL_DIRS, 1), "O": (_ALL_DIRS, 1), "K": (_ALL_DIRS, SIZE - 1),
    "R": (_ORTHOGONAL, SIZE - 1), "B": (_DIAGONAL, SIZE - 1), "S": (_ALL_DIRS, 3), "N": ((), 0),
}
# (piece, from file, to file, rook file, rook target file, files that must be empty, files not attacked)
_CASTLES = (
    ("Q", 7, 10, 11, 8, (8, 9, 10), (7, 8, 9)),
    ("O", 4, 1, 0, 3, (1, 2, 3), (4, 3, 2)),
)


class Position(NamedTuple):
    """The board a legal move leads to."""
    board: list
    unmoved: frozenset
    frm: int
    to: int
    irreversible: bool       # capture, promotion, transform or Oracle removal
    removes_oracle: bool = False
    captured: str = ""       # type of the enemy piece taken, if any


# ── Squares and pieces ─────────────────────────
def square_name(index: int) -> str:
    return f"{FILES[index % SIZE]}{index // SIZE + 1}"


def square_index(name: str) -> int:
    return (int(name[1:]) - 1) * SIZE + FILES.index(name[0])


def opponent(color: str) -> str:
    return BLACK if color == WHITE else WHITE


def code(color: str, piece: str) -> str:
    """Board character: upper case is White, lower case is Black."""
    return piece if color == WHITE else piece.lower()


def color_of(char: str) -> str | None:
    if char == EMPTY:
        return None
    return WHITE if char.isupper() else BLACK


def _offset(index: int, df: int, dr: int) -> int | None:
    f, r = index % SIZE + df, index // SIZE + dr
    return r * SIZE + f if 0 <= f < SIZE and 0 <= r < SIZE else None


def _forward(color: str) -> int:
    return 1 if color == WHITE else -1


def _relative_rank(color: str, index: int) -> int:
    rank = index // SIZE
    return rank if color == WHITE else SIZE - 1 - rank


def _joker_as(last_type: str | None) -> str | None:
    """The piece a Joker moves like. ``None``: it cannot move."""
    if last_type is None:
        return "Q"  # no move yet: one step any direction
    return None if last_type in ("Q", "O", "J") else last_type


# ── Attacks ────────────────────────────────────
def attacked(board, index: int, by: str, last_type: str | None) -> bool:
    """Would a piece of ``by`` capture on ``index``?  Jokers mimic ``last_type``.
    Pins are ignored, and the square counts as occupied by the other side."""
    joker = _joker_as(last_type)
    for df, dr in _ALL_DIRS:
        at, distance = _offset(index, df, dr), 1
        while at is not None and board[at] == EMPTY:
            at, distance = _offset(at, df, dr), distance + 1
        if at is None or color_of(board[at]) != by:
            continue
        piece = board[at].upper()
        if piece == "J":
            piece = joker
        if piece is None:
            continue
        if piece == "P":
            if distance == 1 and df and dr == -_forward(by):
                return True
            continue
        directions, reach = _SLIDES[piece]
        if distance <= reach and (df, dr) in directions:
            return True
    for df, dr in _KNIGHT:
        at = _offset(index, df, dr)
        if at is not None and color_of(board[at]) == by:
            piece = board[at].upper()
            if piece == "J":
                piece = joker
            if piece in ("N", "S"):
                return True
    return False


def _find(board, color: str, piece: str) -> int | None:
    try:
        return board.index(code(color, piece))
    except ValueError:
        return None


def _is_safe(board, color: str, last_type: str | None) -> bool:
    """Neither the Queen nor the Oracle of ``color`` is attacked."""
    enemy = opponent(color)
    for piece in ("Q", "O"):
        at = _find(board, color, piece)
        if at is not None and attacked(board, at, enemy, last_type):
            return False
    return True


# ── Move generation ────────────────────────────
def _skipped(en_passant) -> range:
    """The squares a long pawn move ``[from, to]`` jumped over."""
    frm, to = en_passant
    step = SIZE if to > frm else -SIZE
    return range(frm + step, to, step)


def en_passant_after(position: Position) -> list | None:
    """``[from, to]`` if ``position`` was reached by a long pawn move, else ``None``."""
    if position.board[position.to].upper() == "P" and abs(position.to // SIZE - position.frm // SIZE) > 1:
        return [position.frm, position.to]
    return None


def _targets(board, frm: int, unmoved, last_type: str | None, en_passant=None) -> set:
    """Destinations of the piece on ``frm``, before the Queen / Oracle safety check."""
    color = color_of(board[frm])
    piece = board[frm].upper()
    mimicking = piece == "J"
    if mimicking:
        piece = _joker_as(last_type)
        if piece is None:
            return set()
    out = set()
    if piece == "P":
        fwd = _forward(color)
        ahead = _offset(frm, 0, fwd)
        if ahead is not None and board[ahead] == EMPTY:
            out.add(ahead)
        jumped = ()
        if en_passant and not mimicking and board[en_passant[1]] == code(opponent(color), "P"):
            jumped = _skipped(en_passant)
        for df in (-1, 1):
            at = _offset(frm, df, fwd)
            if at is not None and (color_of(board[at]) == opponent(color) or (at in jumped and board[at] == EMPTY)):
                out.add(at)
        if mimicking:  # a Joker never steps back or jumps
            return out
        back = _offset(frm, 0, -fwd)
        if back is not None and board[back] == EMPTY:
            out.add(back)
        if frm in unmoved:
            reach = {1: 4, 3: 2}.get(_relative_rank(color, frm), 0)
            at = frm
            for _ in range(reach):
                at = _offset(at, 0, fwd)
                if at is None or board[at] != EMPTY:
                    break
                out.add(at)
        return out
    directions, reach = _SLIDES[piece]
    for df, dr in directions:
        at = frm
        for _ in range(reach):
            at = _offset(at, df, dr)
            if at is None or color_of(board[at]) == color:
                break
            out.add(at)
            if board[at] != EMPTY:
                break
    if piece in ("N", "S"):
        for df, dr in _KNIGHT:
            at = _offset(frm, df, dr)
            if at is not None and color_of(board[at]) != color:
                out.add(at)
    return out


def _add_piece_move(moves: dict, board, unmoved, color: str, frm: int, to: int, oracle: int | None = None,
                    en_passant=None) -> None:
    """Add ``frm`` -> ``to`` if it is legal. ``oracle``: the square of an Oracle removed by this move."""
    piece = board[frm]
    taken_at = to
    if piece.upper() == "P" and board[to] == EMPTY and to % SIZE != frm % SIZE:  # en passant
        taken_at = en_passant[1]
    new = list(board)
    new[taken_at] = EMPTY
    new[to], new[frm] = piece, EMPTY
    gone = {frm, to, taken_at}
    if oracle is not None:
        new[oracle] = EMPTY
        gone.add(oracle)
    if not _is_safe(new, color, piece.upper()):
        return
    name = square_name(frm) + square_name(to)
    flags = unmoved - gone
    irreversible = board[taken_at] != EMPTY or oracle is not None
    removes = oracle is not None
    taken = board[taken_at].upper() if board[taken_at] != EMPTY else ""
    if piece.upper() == "P" and _relative_rank(color, to) == SIZE - 1:
        for choice in PROMOTION_TYPES:
            promoted = list(new)
            promoted[to] = code(color, choice)
            # Site rule, stricter than the .lud: Jokers already copy the new type here.
            if _is_safe(promoted, color, choice):
                moves[f"{name}={choice}"] = Position(promoted, flags, frm, to, True, removes, taken)
        return
    moves[name] = Position(new, flags, frm, to, irreversible, removes, taken)


def _type_at(board, index: int | None) -> str | None:
    if index is None or board[index] == EMPTY:
        return None
    return board[index].upper()


def _missing(board, color: str) -> str:
    """The piece types ``color`` has fewer of than at the start (stand-in for a record of captures)."""
    return "".join(
        piece for piece, count in _ARMY.items()
        if sum(char == code(color, piece) for char in board) < count
    )


def _captured(state: dict, color: str) -> str:
    captured = state.get("captured")
    return _missing(state["board"], color) if captured is None else captured[color]


def legal_moves(state: dict) -> dict[str, Position]:
    """Every legal move of the side to move, keyed by its move string."""
    board, color = list(state["board"]), state["turn"]
    unmoved = frozenset(state["unmoved"])
    last_type = _type_at(board, state["last"])
    en_passant = state.get("en_passant")
    enemy = opponent(color)
    own = [i for i, char in enumerate(board) if color_of(char) == color]
    oracle = _find(board, color, "O")
    oracle_attacked = oracle is not None and attacked(board, oracle, enemy, last_type)
    moves: dict[str, Position] = {}

    for frm in own:
        for to in _targets(board, frm, unmoved, last_type, en_passant):
            _add_piece_move(moves, board, unmoved, color, frm, to, en_passant=en_passant)

    base = 0 if color == WHITE else (SIZE - 1) * SIZE
    for piece, from_file, to_file, rook_file, rook_to_file, empty, safe in _CASTLES:
        frm, to = base + from_file, base + to_file
        rook, rook_to = base + rook_file, base + rook_to_file
        if (
            board[frm] != code(color, piece) or board[rook] != code(color, "R")
            or frm not in unmoved or rook not in unmoved
            or any(board[base + f] != EMPTY for f in empty)
            or any(attacked(board, base + f, enemy, last_type) for f in safe)
        ):
            continue
        new = list(board)
        new[to], new[frm] = new[frm], EMPTY
        new[rook_to], new[rook] = new[rook], EMPTY
        if _is_safe(new, color, piece):
            moves[square_name(frm) + square_name(to)] = Position(new, unmoved - {frm, rook}, frm, to, False)

    if oracle is not None and not oracle_attacked:
        captured = _captured(state, color)
        for choice in TRANSFORM_TYPES:
            if choice not in captured:
                continue
            new = list(board)
            new[oracle] = code(color, choice)
            if _is_safe(new, color, choice):
                moves[f"{square_name(oracle)}={choice}"] = Position(new, unmoved - {oracle}, oracle, oracle, True)

    if oracle_attacked and not moves:
        for frm in own:
            if frm != oracle:
                for to in _targets(board, frm, unmoved, last_type, en_passant):
                    _add_piece_move(moves, board, unmoved, color, frm, to, oracle=oracle, en_passant=en_passant)
    return moves


def insufficient_material(board) -> bool:
    """Only the two Queens and: Jokers, or one Knight, or Bishops all on the same square colour."""
    others = [(i, char.upper()) for i, char in enumerate(board) if char not in (EMPTY, "Q", "q")]
    types = {piece for _, piece in others}
    if types <= {"J"}:
        return True
    if types == {"N"}:
        return len(others) == 1
    return types == {"B"} and len({(i % SIZE + i // SIZE) % 2 for i, _ in others}) == 1


# ── State ──────────────────────────────────────
def _position_key(state: dict) -> str:
    last_type = _type_at(state["board"], state["last"]) or "-"
    text = f"{state['board']} {state['turn']} {sorted(state['unmoved'])} {last_type}"
    if state.get("en_passant"):  # appended only when set, so keys in older saved games still match
        text += f" {state['en_passant']}"
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def make_state(pieces: dict, turn: str = WHITE, *, unmoved=(), last: str | None = None,
               captured: dict | None = None) -> dict:
    """A position from ``{"e1": "wO", ...}``. ``unmoved``: square names; ``last``: the square of the
    piece that moved last; ``captured``: ``{"w": "PN", "b": ""}``, by default every type the board lacks."""
    board = [EMPTY] * (SIZE * SIZE)
    for name, piece in pieces.items():
        board[square_index(name)] = code(piece[0], piece[1])
    state = {
        "board": "".join(board), "turn": turn,
        "unmoved": sorted(square_index(n) for n in unmoved),
        "last": None if last is None else square_index(last),
        "last_move": None, "quiet": 0, "seen": {}, "result": None, "en_passant": None,
        "captured": captured or {c: _missing(board, c) for c in COLORS},
    }
    state["seen"][_position_key(state)] = 1
    return state


def new_state() -> dict:
    pieces, unmoved = {}, []
    for color, back, minor, pawns, inner in ((WHITE, 1, 3, 2, 4), (BLACK, 12, 10, 11, 9)):
        for f, piece in zip(FILES, _BACK_RANK):
            if piece != ".":
                pieces[f"{f}{back}"] = color + piece
                if piece in "QOR":
                    unmoved.append(f"{f}{back}")
        for f, piece in zip(FILES, _KNIGHT_RANK):
            if piece != ".":
                pieces[f"{f}{minor}"] = color + piece
        for f, rank in [(f, pawns) for f in "abcdijkl"] + [(f, inner) for f in "efgh"]:
            pieces[f"{f}{rank}"] = color + "P"
            unmoved.append(f"{f}{rank}")
    return make_state(pieces, unmoved=unmoved)


def dumps(state: dict) -> str:
    body = {k: v for k, v in state.items() if k != "turn"}
    return f"{FEN_PREFIX} {state['turn']} {json.dumps(body, separators=(',', ':'))}"


def loads(fen: str) -> dict:
    prefix, turn, body = fen.split(" ", 2)
    if prefix != FEN_PREFIX:
        raise ValueError("not an Ishkuka position")
    body = json.loads(body)
    if "captured" not in body:  # a game saved before captures were recorded
        body["captured"] = {c: _missing(body["board"], c) for c in COLORS}
    body.setdefault("en_passant", None)  # a game saved before en passant
    return {**body, "turn": turn}


STARTING_FEN = dumps(new_state())


def load(game: Game) -> dict:
    return loads(game.current_fen)


# ── Playing ────────────────────────────────────
def record_capture(state: dict, position: Position) -> None:
    """Remember the type of the piece ``position`` takes from the opponent of the side to move."""
    if position.captured:
        victim = opponent(state["turn"])
        state["captured"] = {**state["captured"], victim: state["captured"][victim] + position.captured}


def apply_move(state: dict, move: str) -> tuple[bool, str]:
    """Validate ``move`` and apply it to ``state``, including the end of the game."""
    if state["result"]:
        return False, "The game is over."
    position = legal_moves(state).get(move)
    if position is None:
        return False, "Illegal move."
    mover = state["turn"]
    record_capture(state, position)
    state["board"] = "".join(position.board)
    state["unmoved"] = sorted(position.unmoved)
    state["last"] = position.to
    state["last_move"] = [square_name(position.frm), square_name(position.to)]
    state["en_passant"] = en_passant_after(position)
    state["turn"] = opponent(mover)
    if position.irreversible:
        state["quiet"], state["seen"] = 0, {}  # no earlier position can come back
    else:
        state["quiet"] += 1
    key = _position_key(state)
    state["seen"][key] = state["seen"].get(key, 0) + 1

    if not legal_moves(state):
        if queen_attacked(state):
            state["result"] = {"winner": mover, "reason": "checkmate"}
        else:
            state["result"] = {"winner": None, "reason": "stalemate"}
    elif insufficient_material(state["board"]):
        state["result"] = {"winner": None, "reason": "insufficient_material"}
    elif state["seen"][key] >= REPETITION_COUNT:
        state["result"] = {"winner": None, "reason": "repetition"}
    elif state["quiet"] >= MOVE_LIMIT_PLIES:
        state["result"] = {"winner": None, "reason": "move_limit"}
    return True, ""


def queen_attacked(state: dict) -> bool:
    """Is the Queen of the side to move attacked right now?"""
    board, color = state["board"], state["turn"]
    at = _find(board, color, "Q")
    return at is not None and attacked(board, at, opponent(color), _type_at(board, state["last"]))


def make_move(game: Game, move: str) -> tuple[bool, str]:
    """Apply a move to a ``Game``: position, move list and outcome. The caller handles the clocks."""
    state = load(game)
    ok, error = apply_move(state, move)
    if not ok:
        return False, error
    game.current_fen = dumps(state)
    game.move_list = list(game.move_list or []) + [move]
    if state["result"]:
        _apply_outcome(game, state["result"])
    return True, ""


# ── Views ──────────────────────────────────────
def client_view(state: dict) -> dict:
    """Everything the board needs. Ishkuka has no hidden information."""
    board = state["board"]
    color = state["turn"]
    last_type = _type_at(board, state["last"])
    moves = {} if state["result"] else legal_moves(state)
    threatened = []
    for piece in ("Q", "O"):
        at = _find(board, color, piece)
        if at is not None and attacked(board, at, opponent(color), last_type):
            threatened.append(square_name(at))
    return {
        "pieces": {
            square_name(i): color_of(char) + char.upper() for i, char in enumerate(board) if char != EMPTY
        },
        "turn": color,
        "last_move": state["last_move"],
        "moves": sorted(moves),
        # En passant moves, each with the square of the pawn it takes (the only captures onto an empty square).
        "en_passant": {
            move: square_name(state["en_passant"][1])
            for move, p in moves.items() if p.captured and board[p.to] == EMPTY
        },
        "threatened": threatened,
        "joker": "start" if last_type is None else last_type,
        "oracle_lost": bool(moves) and all(p.removes_oracle for p in moves.values()),
        "result": state["result"],
    }


def replay_views(moves) -> list[dict]:
    """The start position and the view after each move (finished games, spectator toolbar)."""
    state = new_state()
    views = [client_view(state)]
    for move in moves or []:
        # Games saved before the material draw and en passant may have played on past them.
        if state["result"] and state["result"]["reason"] == "insufficient_material":
            state["result"] = None
        if not apply_move(state, move)[0]:
            state["en_passant"] = None
            if not apply_move(state, move)[0]:
                break
        views.append(client_view(state))
    return views
