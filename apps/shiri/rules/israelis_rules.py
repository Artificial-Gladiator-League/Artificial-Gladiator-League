"""Israelis (backgammon with dominoes) rules for ShiRi, mirroring apps/games/israelis_engine.py.

Board state: the site's Israelis state dict (or its ``"israelis w {...}"`` FEN string) at the
start of a turn (Play phase, no tile being played).
Moves: a whole turn = one tile plus the checker moves made with it, as the opaque tuple
``(tile, ((from, to), ...))``; wire format ``"35:13/10,10/5"`` (``bar`` / ``off`` literal).
A turn that stops before the tile's moves are used up is a blocked tile: its remaining steps are
dropped and the turn passes (only a whole round without any step is a draw, see ``push``).
Selection phases are not decisions for ShiRi: the site drafts at random, so a new Selection
inside the search is a (seeded) random draft as well.

Embedding grid (2 x 14, from the perspective's side, own home = points 1..6):
  row 0: points 13..24, opp bar, opp off      row 1: points 12..1, own bar, own off
"""
from __future__ import annotations

import json
import random
from typing import Optional

import numpy as np

from apps.games import israelis_engine as E
from apps.shiri.constants import BLACK, DRAW, WHITE
from apps.shiri.rules.base import GameRules, GameState
from apps.shiri.util.rewards import Rewards

_SITE = {WHITE: E.WHITE, BLACK: E.BLACK}
_OWN_BAR, _OPP_BAR, _OWN_OFF, _OPP_OFF = 26, 12, 27, 13
_PLAYOUT_WALKS = 3
_SAFE_BIAS = 0.7  # playouts: chance of landing on an own point when one is available


def _square(point: int, perspective: int) -> int:
    q = point if perspective == WHITE else 25 - point
    return q - 13 if q >= 13 else 14 + (12 - q)


def _count_token(n: int, own: bool) -> int:
    t = 1 if n == 1 else 2 if n == 2 else 3
    return t if own else t + 3


def _board(s: dict) -> dict:
    """Just the parts the movement helpers of the engine read."""
    return {"points": s["points"][:], "bar": dict(s["bar"]), "off": dict(s["off"])}


def _clone(s: dict) -> dict:
    return {
        "v": 1,
        "phase": s["phase"],
        "turn": s["turn"],
        "starter": E.starter(s),
        "points": s["points"][:],
        "bar": dict(s["bar"]),
        "off": dict(s["off"]),
        "pool": {g: list(t) for g, t in s["pool"].items()},
        "hands": {c: list(t) for c, t in s["hands"].items()},
        "locks": dict(s["locks"]),
        "draft_log": [],
        "draft_round": s.get("draft_round", 0),
        "played": list(s["played"]),
        "selected": None,
        "pending": None,
        "turns": s.get("turns", 0),
        "rounds": s.get("rounds", 0),
        "round_steps": bool(s.get("round_steps", True)),
        "result": None,
    }


def _steps_from(board: dict, color: str, dice) -> list:
    """Legal single steps; one entry per (from, to), using the smallest die like the site does."""
    seen, out = set(), []
    for st in E.legal_steps_for(board, color, dice):
        key = (st["from"], st["to"])
        if key not in seen:
            seen.add(key)
            out.append(st)
    return out


def _key(board: dict) -> tuple:
    return (tuple(board["points"]), board["bar"][E.WHITE], board["bar"][E.BLACK],
            board["off"][E.WHITE], board["off"][E.BLACK])


class IsraelisState(GameState):
    __slots__ = ("s", "_ply", "_moves", "_uci", "_result")

    def __init__(self, s: dict, ply: int, rules: "IsraelisRules", result: Optional[int] = None):
        self.s = s
        self._ply = ply
        self.rules = rules
        self._moves = None
        self._uci = None
        self._result = result

    def turn(self) -> int:
        return WHITE if self.s["turn"] == E.WHITE else BLACK

    def ply(self) -> int:
        return self._ply

    # ---------------------------------------------------------------- move generation
    def _sequences(self, color: str, dice: list[int]):
        """Every distinct end position of playing ``dice`` as far as legally possible: a full
        use, a bear-off win, or a sequence that gets blocked (its remaining steps are dropped)."""
        finals: dict = {}
        visited = set()
        start = _board(self.s)

        def rec(board, remaining, steps):
            if board["off"][color] >= E.CHECKERS or not remaining:
                finals.setdefault(_key(board), steps)
                return
            opts = _steps_from(board, color, remaining)
            if not opts:
                finals.setdefault(_key(board), steps)
                return
            for o in opts:
                child = {"points": board["points"][:], "bar": dict(board["bar"]), "off": dict(board["off"])}
                E.apply_step(child, color, o["from"], o["to"])
                rem = list(remaining)
                rem.remove(o["die"])
                k = (_key(child), tuple(sorted(rem)))
                if k in visited:
                    continue
                visited.add(k)
                rec(child, rem, steps + ((o["from"], o["to"]),))

        rec(start, list(dice), ())
        return list(finals.values())

    def legal_moves(self) -> list:
        if self._moves is None:
            moves = []
            if self._result is None and self.s["phase"] == "play":
                color = self.s["turn"]
                for tile in sorted(set(self.s["hands"][color])):
                    if not E.tile_allowed(self.s, color, tile):
                        continue
                    dice = E.tile_dice(tile)
                    if not dice:
                        moves.append((tile, ()))
                        continue
                    moves.extend((tile, steps) for steps in self._sequences(color, dice))
            self._moves = moves
        return self._moves

    def push(self, move) -> None:
        tile, steps = move
        s = self.s
        color = s["turn"]
        s["hands"][color].remove(tile)
        s["played"].append({"player": color, "tile": tile})
        for frm, to in steps:
            E.apply_step(s, color, frm, to)
        if steps:
            s["round_steps"] = True
        self._moves = None
        self._uci = None
        if s["off"][color] >= E.CHECKERS:
            self._result = WHITE if color == E.WHITE else BLACK
            return
        s["turn"] = E.opponent(color)
        s["turns"] = s.get("turns", 0) + 1
        self._ply += 1
        if not s["hands"][E.WHITE] and not s["hands"][E.BLACK]:
            s["rounds"] = s.get("rounds", 0) + 1
            if not s["round_steps"] or s["rounds"] >= E.MAX_ROUNDS:
                self._result = DRAW
                return
            E._start_new_selection(s)
            E.draft_auto(s, random.Random(hash((_key(s), self._ply))))
            s["draft_log"] = []

    def copy(self) -> "IsraelisState":
        return IsraelisState(_clone(self.s), self._ply, self.rules, self._result)

    def result(self) -> Optional[int]:
        return self._result

    def move_uci(self, move) -> str:
        tile, steps = move
        return f"{tile}:" + ",".join(f"{f}/{t}" for f, t in steps)

    def parse_uci(self, uci: str):
        if not isinstance(uci, str):
            return None
        if self._uci is None:
            self._uci = {self.move_uci(m): m for m in self.legal_moves()}
        return self._uci.get(uci.strip())

    # ---------------------------------------------------------------- embedding
    def _cells(self, perspective: int):
        """(square, count, own) for every non-empty square, from ``perspective``'s side."""
        me = _SITE[perspective]
        s = self.s
        out = []
        for p in range(1, 25):
            v = s["points"][p]
            if v:
                out.append((_square(p, perspective), abs(v), (v > 0) == (me == E.WHITE)))
        for color, own in ((me, True), (E.opponent(me), False)):
            if s["bar"][color]:
                out.append((_OWN_BAR if own else _OPP_BAR, s["bar"][color], own))
            if s["off"][color]:
                out.append((_OWN_OFF if own else _OPP_OFF, s["off"][color], own))
        return out

    def tokens(self, perspective: int) -> np.ndarray:
        out = np.zeros(28, dtype=np.int8)
        for sq, n, own in self._cells(perspective):
            out[sq] = _count_token(n, own)
        return out

    def connectivity(self, perspective: int) -> np.ndarray:
        c = np.zeros((28, 28), dtype=np.float32)
        pts = self.s["points"]
        for p in range(1, 25):
            v = pts[p]
            if not v:
                continue
            step = -1 if v > 0 else 1
            i = _square(p, perspective)
            for d in range(1, 7):
                t = p + step * d
                if not 1 <= t <= 24:
                    break
                if pts[t] * v < -1:  # two or more of the other colour: blocked
                    continue
                c[i, _square(t, perspective)] = 1.0
        return c

    def fen(self) -> str:
        s = self.s
        return json.dumps([s["turn"], s["points"][1:], s["bar"], s["off"], s["hands"], E.starter(s)],
                          separators=(",", ":"))

    def material_score(self, perspective: int) -> float:
        me = _SITE[perspective]
        opp = E.opponent(me)
        diff = (E.pip_count(self.s, opp) - E.pip_count(self.s, me)) / 40.0
        diff += (self.s["off"][me] - self.s["off"][opp]) / 8.0
        return Rewards.squash(diff, 1.0)

    # ---------------------------------------------------------------- playouts
    def _walk(self, color: str, dice: list[int], rng):
        """One random use of ``dice`` that prefers bearing off, then landing on own points;
        returns (steps, complete). An incomplete walk is a blocked tile: its rest is dropped."""
        board = _board(self.s)
        remaining = list(dice)
        steps = []
        s = 1 if color == E.WHITE else -1
        while remaining and board["off"][color] < E.CHECKERS:
            opts = _steps_from(board, color, remaining)
            if not opts:
                return tuple(steps), False
            offs = [o for o in opts if o["to"] == E.OFF]
            if offs:
                pick = rng.choice(offs)
            else:
                safe = [o for o in opts if board["points"][o["to"]] * s >= 1]
                pick = rng.choice(safe) if safe and rng.random() < _SAFE_BIAS else rng.choice(opts)
            E.apply_step(board, color, pick["from"], pick["to"])
            remaining.remove(pick["die"])
            steps.append((pick["from"], pick["to"]))
        return tuple(steps), True

    def playout_move(self, rng):
        color = self.s["turn"]
        tiles = sorted(t for t in set(self.s["hands"][color]) if E.tile_allowed(self.s, color, t))
        rng.shuffle(tiles)
        fallback = None
        for tile in tiles:
            dice = E.tile_dice(tile)
            if not dice:
                if rng.random() < 0.3:
                    return (tile, ())
                fallback = (tile, ())
                continue
            for _ in range(_PLAYOUT_WALKS):
                steps, complete = self._walk(color, dice, rng)
                if complete:
                    return (tile, steps)
                if fallback is None:
                    fallback = (tile, steps)
        return fallback

    def board_state(self):
        return _clone(self.s)


class IsraelisRules(GameRules):
    name = "israelis"
    rows = 2
    cols = 14
    n_tokens = 6
    token_weights = np.array([0.6, 1.0, 1.3, -0.6, -1.0, -1.3], dtype=np.float32)
    playout_max_plies = 160
    background_max_plies = 240

    def initial_state(self) -> IsraelisState:
        s = E.new_state()
        E.draft_auto(s, random.Random(0))
        s["draft_log"] = []
        return IsraelisState(s, 0, self)

    def state_from(self, board_state, ply: Optional[int] = None) -> IsraelisState:
        if isinstance(board_state, IsraelisState):
            st = board_state.copy()
            if ply is not None:
                st._ply = ply
            return st
        if isinstance(board_state, str):
            board_state = E.loads(board_state)
        if not isinstance(board_state, dict):
            raise TypeError(f"Unsupported israelis board_state: {type(board_state).__name__}")
        if board_state.get("phase") != "play" or board_state.get("pending") or board_state.get("result"):
            raise ValueError("ShiRi plays Israelis only at the start of a turn in the Play phase")
        s = _clone(board_state)
        return IsraelisState(s, s.get("turns", 0) if ply is None else ply, self)
