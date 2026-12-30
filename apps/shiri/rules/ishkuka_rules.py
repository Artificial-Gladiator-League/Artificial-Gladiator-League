"""Ishkuka rules for ShiRi, built on apps/games/ishkuka_engine.py (the site's rules).

Board state: the site's Ishkuka state dict, or its ``"ishkuka w {...}"`` FEN string.
Moves: the site's move strings ("e4e6", "d11d12=S", "e1=N").

Legality always comes from the engine. Generating every legal move is expensive on this board, so
the end of the game and playout moves stop at the first legal move found instead.

Embedding grid (12 x 12, from the perspective's side, own back rank at the bottom).
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from apps.games import ishkuka_engine as E
from apps.shiri.constants import BLACK, DRAW, WHITE
from apps.shiri.rules.base import GameRules, GameState
from apps.shiri.util.rewards import Rewards

_SITE = {WHITE: E.WHITE, BLACK: E.BLACK}
_PIECES = "QKORBNSJP"
_VALUE = {"Q": 0.0, "K": 9.0, "O": 4.0, "R": 5.0, "B": 3.5, "N": 3.0, "S": 6.0, "J": 4.0, "P": 1.0}
_SQUARES = E.SIZE * E.SIZE
_CAPTURE_BIAS = 0.7  # playouts: chance of trying the captures first


def _square(index: int, perspective: int) -> int:
    rank, file = divmod(index, E.SIZE)
    return index if perspective == WHITE else (E.SIZE - 1 - rank) * E.SIZE + file


def _clone(s: dict) -> dict:
    return {**s, "unmoved": list(s["unmoved"]), "seen": dict(s["seen"])}


class IshkukaState(GameState):
    __slots__ = ("s", "_ply", "_legal", "_known", "_checked", "_result")

    def __init__(self, s: dict, ply: int, rules: "IshkukaRules"):
        self.s = s
        self._ply = ply
        self.rules = rules
        self._forget()

    def _forget(self) -> None:
        self._legal = None
        self._known = {}  # move string -> engine Position, for moves already generated here
        self._checked = False
        self._result = None

    def turn(self) -> int:
        return WHITE if self.s["turn"] == E.WHITE else BLACK

    def ply(self) -> int:
        return self._ply

    # ---------------------------------------------------------------- move generation
    def _context(self):
        """What the engine's move helpers need: board, side, unmoved squares, the Joker's model."""
        board = list(self.s["board"])
        return (board, self.s["turn"], frozenset(self.s["unmoved"]), E._type_at(board, self.s["last"]))

    def _candidates(self):
        """(from, to) pairs before the Queen / Oracle safety check."""
        board, color, unmoved, last_type = self._context()
        for frm, char in enumerate(board):
            if E.color_of(char) == color:
                for to in E._targets(board, frm, unmoved, last_type, self.s.get("en_passant")):
                    yield frm, to

    def _try(self, frm: int, to: int) -> dict:
        board, color, unmoved, _ = self._context()
        moves: dict = {}
        E._add_piece_move(moves, board, unmoved, color, frm, to, en_passant=self.s.get("en_passant"))
        return moves

    def legal_moves(self) -> list:
        if self._legal is None:
            if self.s["result"]:
                self._legal = []
            else:
                self._known = E.legal_moves(self.s)
                self._legal = sorted(self._known)
        return self._legal

    def push(self, move) -> None:
        position = self._known.get(move)
        if position is None:
            self.legal_moves()
            position = self._known[move]
        s = self.s
        E.record_capture(s, position)
        s["board"] = "".join(position.board)
        s["unmoved"] = sorted(position.unmoved)
        s["last"] = position.to
        s["en_passant"] = E.en_passant_after(position)
        s["turn"] = E.opponent(s["turn"])
        if position.irreversible:
            s["quiet"], s["seen"] = 0, {}
        else:
            s["quiet"] += 1
        key = E._position_key(s)
        s["seen"][key] = s["seen"].get(key, 0) + 1
        self._ply += 1
        self._forget()

    def copy(self) -> "IshkukaState":
        child = IshkukaState(_clone(self.s), self._ply, self.rules)
        child._known = dict(self._known)
        return child

    def _has_move(self) -> bool:
        if any(self._try(frm, to) for frm, to in self._candidates()):
            return True
        return bool(self.legal_moves())  # castling, transforms and Oracle removal

    def result(self) -> Optional[int]:
        if not self._checked:
            self._checked = True
            if not self._has_move():
                mover = BLACK if self.turn() == WHITE else WHITE
                self._result = mover if E.queen_attacked(self.s) else DRAW
            elif (E.insufficient_material(self.s["board"])
                  or self.s["seen"].get(E._position_key(self.s), 0) >= E.REPETITION_COUNT
                  or self.s["quiet"] >= E.MOVE_LIMIT_PLIES):
                self._result = DRAW
        return self._result

    def move_uci(self, move) -> str:
        return move

    def parse_uci(self, uci: str):
        if not isinstance(uci, str):
            return None
        uci = uci.strip()
        return uci if uci in self.legal_moves() else None

    # ---------------------------------------------------------------- embedding
    def tokens(self, perspective: int) -> np.ndarray:
        out = np.zeros(_SQUARES, dtype=np.int8)
        me = _SITE[perspective]
        for i, char in enumerate(self.s["board"]):
            if char != E.EMPTY:
                own = E.color_of(char) == me
                out[_square(i, perspective)] = _PIECES.index(char.upper()) + 1 + (0 if own else len(_PIECES))
        return out

    def connectivity(self, perspective: int) -> np.ndarray:
        c = np.zeros((_SQUARES, _SQUARES), dtype=np.float32)
        board, _, unmoved, last_type = self._context()
        for frm, char in enumerate(board):
            if char != E.EMPTY:
                i = _square(frm, perspective)
                for to in E._targets(board, frm, unmoved, last_type):
                    c[i, _square(to, perspective)] = 1.0
        return c

    def fen(self) -> str:
        s = self.s
        return f"{s['board']} {s['turn']} {sorted(s['unmoved'])} {s['last']} {s.get('en_passant')}"

    def material_score(self, perspective: int) -> float:
        me = _SITE[perspective]
        diff = sum(
            _VALUE[char.upper()] if E.color_of(char) == me else -_VALUE[char.upper()]
            for char in self.s["board"] if char != E.EMPTY
        )
        return Rewards.squash(diff, 10.0)

    # ---------------------------------------------------------------- playouts
    def playout_move(self, rng):
        board = self.s["board"]
        candidates = list(self._candidates())
        rng.shuffle(candidates)
        if rng.random() < _CAPTURE_BIAS:
            candidates.sort(key=lambda c: -_VALUE.get(board[c[1]].upper(), 0.0))
        for frm, to in candidates:
            moves = self._try(frm, to)
            if moves:
                self._known.update(moves)
                return rng.choice(sorted(moves))
        return rng.choice(self.legal_moves())

    def board_state(self):
        return _clone(self.s)


class IshkukaRules(GameRules):
    name = "ishkuka"
    rows = E.SIZE
    cols = E.SIZE
    n_tokens = 2 * len(_PIECES)
    token_weights = np.array(
        [sign * weight for sign in (1.0, -1.0) for weight in (2.0, 1.6, 1.1, 1.2, 0.9, 0.8, 1.3, 1.0, 0.4)],
        dtype=np.float32,
    )
    # On this board database guidance costs far more than it gives (a few dozen search iterations per
    # move), so ShiRi searches Ishkuka with plain UCT and short playouts judged on material.
    self_play = False
    playout_max_plies = 8
    background_max_plies = 100

    def initial_state(self) -> IshkukaState:
        return IshkukaState(E.new_state(), 0, self)

    def state_from(self, board_state, ply: Optional[int] = None) -> IshkukaState:
        if isinstance(board_state, IshkukaState):
            st = board_state.copy()
            if ply is not None:
                st._ply = ply
            return st
        if isinstance(board_state, str):
            board_state = E.loads(board_state)
        if not isinstance(board_state, dict):
            raise TypeError(f"Unsupported ishkuka board_state: {type(board_state).__name__}")
        return IshkukaState(_clone(board_state), ply or 0, self)
