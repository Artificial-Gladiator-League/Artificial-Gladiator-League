"""Israelis Hold'em rules for ShiRi, mirroring apps/games/israelis_holdem_engine.py.

HIDDEN INFORMATION. ShiRi's input is the REDACTED view of the side it plays (``view_for`` of the
Hold'em engine, or the ``israelis_holdem <w|b> <json>`` model position): its own hand, the
opponent's hand COUNT, the tiles played in this deal and the board. It never receives the real
hidden state (the opponent's tiles, the undealt tiles, the deal log).

A position built from such a view is ``hidden``: the opponent's tiles are unknown, so it cannot
be searched directly. ``sample_world(rng)`` returns a playable *world*: the opponent holds
``hand_counts[opponent]`` tiles drawn from (all 28 - own hand - tiles played this deal) with the
deal's group quotas: each player is dealt 2 Doubles, 2 Zeros and 4 Standard tiles, so the opponent
holds 2 / 2 / 4 minus what it has already played from each group.
``ShiRi.get_move`` searches several independent worlds (determinizations) and votes; it never
writes a sample back into anything real.

Moves: a whole turn = one tile plus the checker moves made with it, the opaque tuple
``(tile, ((from, to), ...))``; wire format ``"35:13/10,10/5"`` (``bar`` / ``off`` literal), exactly
as for Israelis. Root moves come only from ShiRi's real hand. A turn that stops before the tile's
moves are used up is a blocked tile: the rest is dropped and the turn passes (only a whole
deal without any step is a draw).

A new deal inside a search (after the 16th tile of a deal) deals 8 tiles each (2 Doubles, 2 Zeros, 4 Standard) with a search-only
random generator derived from the world's own seed: never the live game's generator or future.

``fen()`` / ``board_state()`` contain no hands of the opponent (neither real nor sampled).
"""
from __future__ import annotations

import json
import random
from typing import Optional

from apps.games import israelis_engine as E
from apps.games import israelis_holdem_engine as H
from apps.shiri.constants import BLACK, DRAW, WHITE
from apps.shiri.rules.israelis_rules import IsraelisRules, IsraelisState, _key

_SITE = {WHITE: E.WHITE, BLACK: E.BLACK}
SEARCH_WORLDS = 4  # independent determinizations per move (time is split evenly between them)


def _clone(s: dict) -> dict:
    return {
        "v": 1,
        "phase": s["phase"],
        "turn": s["turn"],
        "starter": E.starter(s),
        "points": s["points"][:],
        "bar": dict(s["bar"]),
        "off": dict(s["off"]),
        "hands": {c: list(t) for c, t in s["hands"].items()},
        "draft_round": s.get("draft_round", 0),
        "played": [dict(p) for p in s["played"]],
        "selected": None,
        "pending": None,
        "turns": s.get("turns", 0),
        "rounds": s.get("rounds", 0),
        "round_steps": bool(s.get("round_steps", True)),
        "result": None,
    }


class IsraelisHoldemState(IsraelisState):
    """Movement, move generation, embedding and playouts are inherited from the Israelis adapter
    (they only read the board and the mover's own hand); the hidden-information handling, the
    deal and everything that serialises the position are defined here."""

    __slots__ = ("me", "hidden", "opp_count", "seed")

    def __init__(self, s: dict, ply: int, rules: "IsraelisHoldemRules", result: Optional[int] = None,
                 *, me: str = E.WHITE, hidden: bool = False, opp_count: int = 0, seed: int = 0):
        super().__init__(s, ply, rules, result)
        self.me = me                # ShiRi's colour: the only hand that is real
        self.hidden = hidden        # True: the opponent's tiles are unknown (not searchable)
        self.opp_count = opp_count  # the opponent's hand size
        self.seed = seed            # seed of the search-only deal generator of this world

    # ---------------------------------------------------------------- hidden information
    def sample_world(self, rng) -> "IsraelisHoldemState":
        """A playable world: the opponent's hand is sampled from the unseen tiles respecting the
        deal's group quotas. The sample lives only inside the returned search state."""
        s = _clone(self.s)
        if self.hidden:
            me, opp = self.me, E.opponent(self.me)
            s["hands"][opp] = self._sample_opp_hand(s, me, opp, rng)
        return IsraelisHoldemState(s, self._ply, self.rules, self._result,
                                   me=self.me, hidden=False, opp_count=self.opp_count,
                                   seed=rng.getrandbits(48))

    def _sample_opp_hand(self, s: dict, me: str, opp: str, rng) -> list:
        """The opponent was dealt DEAL_QUOTA tiles per group; what it still holds is that quota
        minus its tiles already played this deal, drawn from the group's tiles that are neither
        in ShiRi's hand nor played by either side."""
        played = {p["tile"] for p in s["played"]}
        opp_played = [p["tile"] for p in s["played"] if p["player"] == opp]
        seen = played | set(s["hands"][me])
        hand: list = []
        for group, quota in H.DEAL_QUOTA.items():
            need = quota - sum(1 for t in opp_played if E.tile_group(t) == group)
            pool = [t for t in E.GROUPS[group] if t not in seen]
            hand += rng.sample(pool, max(0, min(need, len(pool))))
        # Keep the hand size equal to the known count if the view disagrees with the quotas.
        if len(hand) > self.opp_count:
            hand = rng.sample(hand, self.opp_count)
        elif len(hand) < self.opp_count:
            rest = [t for t in E.ALL_TILES if t not in seen and t not in hand]
            hand += rng.sample(rest, min(self.opp_count - len(hand), len(rest)))
        return hand

    # ---------------------------------------------------------------- game flow
    def legal_moves(self) -> list:
        if self.hidden and self.s["turn"] != self.me:
            return []  # the opponent's turn cannot be generated without a sampled hand
        return super().legal_moves()

    def push(self, move) -> None:
        tile, steps = move
        s = self.s
        color = s["turn"]
        if tile not in s["hands"][color]:
            raise ValueError("tile is not in the mover's hand")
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
        if self._hand_empty(E.WHITE) and self._hand_empty(E.BLACK):
            s["rounds"] = s.get("rounds", 0) + 1
            if not s["round_steps"] or s["rounds"] >= E.MAX_ROUNDS:
                self._result = DRAW
                return
            # New deal inside the search: 8 each, from this world's own search-only generator.
            H._start_new_deal(s)
            H.draft_auto(s, random.Random(hash((self.seed, self._ply, _key(s)))))
            s["selected"] = None
            self.hidden = False  # a fresh deal is fully known inside the search

    def _hand_empty(self, color: str) -> bool:
        if self.hidden and color != self.me:
            return self.opp_count == 0
        return not self.s["hands"][color]

    def copy(self) -> "IsraelisHoldemState":
        return IsraelisHoldemState(_clone(self.s), self._ply, self.rules, self._result,
                                   me=self.me, hidden=self.hidden, opp_count=self.opp_count, seed=self.seed)

    # ---------------------------------------------------------------- serialisation (no hidden tiles)
    def fen(self) -> str:
        s = self.s
        counts = {c: len(s["hands"][c]) for c in E.COLORS}
        if self.hidden:
            counts[E.opponent(self.me)] = self.opp_count
        return json.dumps([s["turn"], s["points"][1:], s["bar"], s["off"], counts, E.starter(s)],
                          separators=(",", ":"))

    def board_state(self):
        """The redacted view of ShiRi's side: its own hand, the opponent's COUNT and the board.
        A sampled opponent hand is never part of it."""
        s = self.s
        me, opp = self.me, E.opponent(self.me)
        counts = {me: len(s["hands"][me]), opp: self.opp_count if self.hidden else len(s["hands"][opp])}
        return {
            "v": 1, "game": H.FEN_PREFIX, "phase": s["phase"], "turn": s["turn"], "starter": E.starter(s),
            "points": s["points"][:], "bar": dict(s["bar"]), "off": dict(s["off"]),
            "hands": {me: sorted(s["hands"][me]), opp: []},
            "hand_counts": counts, "deal": s.get("draft_round", 0),
            "played": [dict(p) for p in s["played"]], "pending": None, "result": None,
            "turns": s.get("turns", 0),
        }


class IsraelisHoldemRules(IsraelisRules):
    name = "israelis_holdem"
    search_worlds = SEARCH_WORLDS

    def initial_state(self) -> IsraelisHoldemState:
        """A fully dealt, fully known world (background self-play only; never a real game)."""
        s = H.new_state()
        H.draft_auto(s, random.Random())
        s = _clone(s)
        return IsraelisHoldemState(s, 0, self, me=E.WHITE, hidden=False, opp_count=H.HAND_SIZE,
                                   seed=random.getrandbits(48))

    def state_from(self, board_state, ply: Optional[int] = None) -> IsraelisHoldemState:
        if isinstance(board_state, IsraelisHoldemState):
            st = board_state.copy()
            if ply is not None:
                st._ply = ply
            return st
        if isinstance(board_state, str):
            parts = board_state.split(" ", 2)
            if len(parts) != 3 or parts[0] != H.FEN_PREFIX:
                raise ValueError("Not an Israelis Hold'em position")
            board_state = json.loads(parts[2])
        if not isinstance(board_state, dict):
            raise TypeError(f"Unsupported israelis_holdem board_state: {type(board_state).__name__}")
        v = board_state
        if v.get("phase") != "play" or v.get("pending") or v.get("result"):
            raise ValueError("ShiRi plays Israelis Hold'em only at the start of a turn in the Play phase")
        me = v["turn"]
        opp = E.opponent(me)
        hands = {me: list(v["hands"][me]), opp: []}
        counts = v.get("hand_counts") or {}
        s = {
            "v": 1, "phase": "play", "turn": me, "starter": v.get("starter", E.WHITE),
            "points": list(v["points"]), "bar": dict(v["bar"]), "off": dict(v["off"]),
            "hands": hands, "draft_round": v.get("deal", 0),
            "played": [dict(p) for p in v.get("played", [])],
            "selected": None, "pending": None, "turns": v.get("turns", 0), "result": None,
            # The redacted view does not say whether the deal has seen a step; assume it has.
            "rounds": 0, "round_steps": True,
        }
        return IsraelisHoldemState(s, s["turns"] if ply is None else ply, self,
                                   me=me, hidden=True, opp_count=int(counts.get(opp, len(hands[me]))),
                                   seed=random.getrandbits(48))
