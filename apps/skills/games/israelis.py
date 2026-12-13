"""Israelis and Israelis Hold'em: rule cards and the adapter.

Both games share one board and one set of movement rules (``israelis_engine``). A turn is: pick a
tile from your hand (a "tile" decision), then play each step the tile gives (a "step" decision);
the platform deals tiles and presses Done, exactly as it does for models.

Hidden information: in Israelis every hand is public. In Hold'em a bot is given
``israelis_holdem_engine.view_for(state, seat)``, the same redacted view a human in that seat gets,
and every choice is made from it. It never touches the full state.
"""
from __future__ import annotations

from apps.games import israelis_engine as E
from apps.games import israelis_holdem_engine as H
from apps.skills.engine import Cand, Decision, Outcome
from apps.skills.registry import RuleCard, register_game

SAFETY_NUDGE = 1.0   # built-in: a small push away from leaving a lone checker in easy reach
RISK_PIP_GAP = 10    # risk_when_behind only counts when this many pips behind


def _sign(color: str) -> int:
    return 1 if color == E.WHITE else -1


def _lite(obs: dict) -> dict:
    return {"points": list(obs["points"]), "bar": dict(obs["bar"]), "off": dict(obs["off"])}


def _in_reach(state: dict, color: str, p: int) -> bool:
    """Can the opponent hit a lone checker of ``color`` on point ``p`` with one die (1 to 6)?"""
    pts = state["points"]
    if color == E.WHITE:     # Black moves up from point 1
        if state["bar"][E.BLACK] and p <= 6:
            return True
        return any(pts[q] < 0 for q in range(max(1, p - 6), p))
    if state["bar"][E.WHITE] and p >= 19:
        return True
    return any(pts[q] > 0 for q in range(p + 1, min(24, p + 6) + 1))


def exposed_blots(state: dict, color: str) -> int:
    s = _sign(color)
    pts = state["points"]
    return sum(1 for p in range(1, 25) if pts[p] * s == 1 and _in_reach(state, color, p))


def longest_wall(state: dict, color: str) -> int:
    s = _sign(color)
    best = run = 0
    for p in range(1, 25):
        run = run + 1 if state["points"][p] * s >= 2 else 0
        best = max(best, run)
    return best


class IsrCtx:
    __slots__ = ("obs", "color", "s", "wall_before")

    def __init__(self, obs: dict, color: str):
        self.obs = obs
        self.color = color
        self.s = _sign(color)
        self.wall_before = longest_wall(obs, color)


def _finishes(state: dict, color: str, dice: list) -> bool:
    """Can the steps of one tile, in any order, bear off the last checker?"""
    if state["off"][color] >= E.CHECKERS:
        return True
    for step in E.legal_steps_for(state, color, dice):
        after = _lite(state)
        E.apply_step(after, color, step["from"], step["to"])
        rest = list(dice)
        rest.remove(step["die"])
        if _finishes(after, color, rest):
            return True
    return False


def _tile_wins(ctx: IsrCtx, dice: list) -> bool:
    """True if playing this tile bears off my 15th checker. Only looked for when at most 4 are left."""
    if not dice or ctx.obs["off"][ctx.color] < E.CHECKERS - len(dice):
        return False
    return _finishes(_lite(ctx.obs), ctx.color, dice)


class TileCand(Cand):
    __slots__ = ("tile", "dice", "pips", "is_double", "_first")

    def __init__(self, ctx: IsrCtx, tile: str):
        self.tile = tile
        self.dice = E.tile_dice(tile)
        self.pips = sum(self.dice)
        self.is_double = E.tile_group(tile) == E.GROUP_A
        self._first = None
        super().__init__(tile, "tile", ctx, _tile_wins(ctx, self.dice))

    @property
    def first_steps(self) -> list:
        """The checker moves this tile could start with."""
        if self._first is None:
            self._first = E.legal_steps_for(self.ctx.obs, self.ctx.color, self.dice)
        return self._first


class StepCand(Cand):
    __slots__ = ("frm", "to", "hit", "_after")

    def __init__(self, ctx: IsrCtx, answer: str):
        frm, _, to = answer.partition("/")
        self.frm, self.to = E.parse_point(frm), E.parse_point(to)
        self.hit = self.to != E.OFF and ctx.obs["points"][self.to] * ctx.s == -1
        self._after = None
        wins = self.to == E.OFF and ctx.obs["off"][ctx.color] >= E.CHECKERS - 1
        super().__init__(answer, "step", ctx, wins)

    @property
    def after(self) -> dict:
        if self._after is None:
            after = _lite(self.ctx.obs)
            E.apply_step(after, self.ctx.color, self.frm, self.to)
            self._after = after
        return self._after

    @property
    def exposed(self) -> int:
        return exposed_blots(self.after, self.ctx.color)


# ── Rule features: each returns a value from 0 to 1 ─────────────────────────
def f_hit_opponent(c, opts) -> float:
    if c.kind == "step":
        return 1.0 if c.hit else 0.0
    pts, s = c.ctx.obs["points"], c.ctx.s
    return 1.0 if any(st["to"] != E.OFF and pts[st["to"]] * s == -1 for st in c.first_steps) else 0.0


def f_avoid_blots(c, opts) -> float:
    return 1 / (1 + c.exposed) if c.kind == "step" else 0.0


def f_make_points(c, opts) -> float:
    if c.kind != "step" or c.to == E.OFF:
        return 0.0
    there = c.ctx.obs["points"][c.to] * c.ctx.s
    return 1.0 if there == 1 else (0.4 if there >= 2 else 0.0)


def f_run_back_checkers(c, opts) -> float:
    if c.kind != "step":
        return 0.0
    dist = 25 if c.frm == E.BAR else (c.frm if c.ctx.color == E.WHITE else 25 - c.frm)
    return min(1.0, max(0.0, (dist - 6) / 18))


def f_bear_off(c, opts) -> float:
    return 1.0 if c.kind == "step" and c.to == E.OFF else 0.0


def f_block_opponent(c, opts) -> float:
    if c.kind != "step":
        return 0.0
    wall = longest_wall(c.after, c.ctx.color)
    return min(1.0, (wall - 1) / 5) if wall > c.ctx.wall_before else 0.0


def f_play_big_tiles_first(c, opts) -> float:
    return min(1.0, c.pips / 24) if c.kind == "tile" else 0.0


def f_save_doubles(c, opts) -> float:
    return (0.0 if c.is_double else 1.0) if c.kind == "tile" else 0.0


def f_spend_weak_tiles_first(c, opts) -> float:
    return 1 - min(1.0, c.pips / 24) if c.kind == "tile" else 0.0


def f_double_with_purpose(c, opts) -> float:
    if c.kind != "tile":
        return 0.0
    if not c.is_double or not c.dice:
        return 1.0
    pts, s = c.ctx.obs["points"], c.ctx.s
    for st in c.first_steps:
        if st["to"] == E.OFF or pts[st["to"]] * s in (-1, 1):
            return 1.0
    return 0.0


def f_risk_when_behind(c, opts) -> float:
    if c.kind != "step":
        return 0.0
    color = c.ctx.color
    behind = E.pip_count(c.ctx.obs, color) - E.pip_count(c.ctx.obs, E.opponent(color))
    return min(1.0, c.exposed / 2) if behind >= RISK_PIP_GAP else 0.0


_SHARED = [
    ("hit_opponent", "Hit my opponent's lone checkers.",
     "For a step: 1 if it hits a lone enemy checker. For a tile: 1 if the tile can start with a hit. Otherwise 0.",
     "The move hits an enemy checker.", ("tile", "step"), f_hit_opponent),
    ("avoid_blots", "Do not leave lone checkers within easy reach.",
     "1 divided by 1 plus the number of my lone checkers an enemy checker could hit with one die. "
     "1 means none are exposed.",
     "The step leaves few or no exposed lone checkers.", ("step",), f_avoid_blots),
    ("make_points", "Make safe points with two or more checkers.",
     "1 if the step lands on one of my lone checkers (making a point), 0.4 if it joins an existing point, otherwise 0.",
     "The step lands on my own checkers.", ("step",), f_make_points),
    ("run_back_checkers", "Bring my back checkers forward.",
     "How far from home the moved checker starts: 0 within 6 points of home, up to 1 from the bar or the far end.",
     "A checker from the back moves.", ("step",), f_run_back_checkers),
    ("bear_off", "Bear checkers off.",
     "1 if the step takes a checker off the board, otherwise 0.", "A checker is borne off.",
     ("step",), f_bear_off),
    ("block_opponent", "Build a wall of points.",
     "0 unless the step makes my longest run of neighbouring points longer. Then (new length minus 1) divided by 5 (at most 1).",
     "The step extends my wall.", ("step",), f_block_opponent),
    ("play_big_tiles_first", "Play big tiles first.",
     "For a tile: the total of the numbers on its moves divided by 24 (the double six, four moves of 6, is 1). Otherwise 0.",
     "A tile with many steps is played.", ("tile",), f_play_big_tiles_first),
    ("save_doubles", "Save my doubles for later.",
     "For a tile: 0 for a double, 1 for any other tile. Otherwise 0.",
     "A tile that is not a double is played.", ("tile",), f_save_doubles),
    ("double_with_purpose", "Only spend a double when it hits, makes a point or bears off.",
     "For a tile: 1 for any tile that is not a double, for the empty 0-0 tile, and for a double that can start "
     "with a hit, a point or a bear-off. 0 for any other double.",
     "A tile is played that does not waste a double.", ("tile",), f_double_with_purpose),
    ("risk_when_behind", "Take risks when I am behind in the race.",
     "0 unless I am at least 10 pips behind. Then, for a step: the number of my lone checkers an enemy "
     "checker could hit with one die, divided by 2 (at most 1).",
     "The step leaves a lone checker in reach while I am behind.", ("step",), f_risk_when_behind),
]
_HOLDEM_ONLY = [
    ("spend_weak_tiles_first", "Spend my weakest tiles first.",
     "For a tile: 1 minus (the total of the numbers on its moves divided by 24). Otherwise 0.",
     "A tile with few steps is played.", ("tile",), f_spend_weak_tiles_first),
]


def _cards(game: str, rows) -> list[RuleCard]:
    return [RuleCard(game, name, sentence, feature, fired, (), fn, decisions)
            for name, sentence, feature, fired, decisions, fn in rows]


class IsraelisAdapter:
    game = "israelis"
    engine = E

    def start(self, rng) -> None:
        self.state = self.engine.new_state()
        self.public: list[str] = []
        self.private: list[str] = []
        self.deal_rng = rng
        self._key = None

    # ---- what the bot may see ------------------------------------------------
    def observe(self, color: str) -> dict:
        """Israelis hands are public, so the bot sees the state (minus the server's seed)."""
        return {k: v for k, v in self.state.items() if k != "seed"}

    def _record(self, events: list[str]) -> None:
        self.private.extend(events)
        self.public.extend(events)

    # ---- the loop ------------------------------------------------------------
    def length(self) -> int:
        return self.state["rounds"]

    def position_key(self, side: int):
        return self._key

    def starts_turn(self, decision) -> bool:
        """Picking a tile starts a turn; the checker steps that tile gives belong to the same turn."""
        return decision.cands[0].kind == "tile"

    def _result(self):
        result = self.state["result"]
        winner = result["winner"]
        return Outcome(None if winner is None else (0 if winner == E.WHITE else 1), result["reason"])

    def _auto(self, action: str, color: str = E.WHITE) -> None:
        ok, err, events = self.engine.perform(self.state, color, action, None, self.deal_rng)
        if not ok:
            raise RuntimeError(f"Automatic {action} was refused: {err}")
        self._record(events)

    def advance(self, rng, limit: int):
        st = self.state
        while True:
            if st["result"]:
                return self._result()
            if st["rounds"] >= limit:
                return Outcome(None, "move_limit")
            if st["phase"] != "play":
                self._auto("draft_auto")
                continue
            kind = E.decision(st)
            color = st["turn"]
            if kind == E.DECISION_DONE:
                self._auto("done", color)
                continue
            obs = self.observe(color)
            ctx = IsrCtx(obs, color)
            answers = E.legal_answers(obs)
            cands = ([TileCand(ctx, a) for a in answers] if kind == E.DECISION_TILE
                     else [StepCand(ctx, a) for a in answers])
            self._key = (tuple(obs["points"]), obs["bar"][E.WHITE], obs["bar"][E.BLACK],
                         obs["off"][E.WHITE], obs["off"][E.BLACK], color, kind,
                         tuple(sorted(obs["hands"][color])), (obs["pending"] or {}).get("tile"))
            return Decision(0 if color == E.WHITE else 1, cands)

    def safe(self, cands: list) -> list:
        """Built-in safety. Tiles: do not burn a tile that cannot move a checker (the empty 0-0 or a
        blocked tile) while another tile can. Steps: do not leave more lone checkers in easy reach
        than the safest step does, unless the step hits or bears off, or I am at least 10 pips behind."""
        if not cands:
            return cands
        if cands[0].kind == "tile":
            return [c for c in cands if c.first_steps] or cands
        least = min(c.exposed for c in cands)
        ctx = cands[0].ctx
        behind = E.pip_count(ctx.obs, ctx.color) - E.pip_count(ctx.obs, E.opponent(ctx.color))
        if behind >= RISK_PIP_GAP:      # far behind in the race: a gamble is allowed, so risk-taking skills can act
            return cands
        return [c for c in cands if c.hit or c.to == E.OFF or c.exposed <= least]

    def nudge(self, cand) -> float:
        """Built-in safety: a small push away from leaving lone checkers in easy reach."""
        if cand.kind == "step":
            return -SAFETY_NUDGE * min(1.0, cand.exposed / 2)
        return 0.0

    def apply(self, cand, rng) -> None:
        color = cand.ctx.color
        if cand.kind == "tile":
            ok, err, events = self.engine.perform(self.state, color, "play_tile", {"tile": cand.key}, self.deal_rng)
        else:
            ok, err, events = self.engine.perform(
                self.state, color, "move", {"from": cand.frm, "to": cand.to}, self.deal_rng)
        if not ok:
            raise RuntimeError(f"Skill bot chose an illegal move: {err}")
        self._record(events)


class HoldemAdapter(IsraelisAdapter):
    game = "israelis_holdem"
    engine = H

    def start(self, rng) -> None:
        super().start(rng)
        self._deal_no = 0
        self._prev_dealt = False

    def observe(self, color: str) -> dict:
        """Only the seat's own redacted view: the opponent's tiles are never given to the bot."""
        view = H.view_for(self.state, color)
        hands = {E.WHITE: [], E.BLACK: []}
        hands[color] = list(view["hands"][color])
        return {
            "points": list(view["points"]), "bar": dict(view["bar"]), "off": dict(view["off"]),
            "hands": hands, "pending": view["pending"], "phase": view["phase"], "turn": view["turn"],
            "result": view["result"], "played": view["played"], "turns": view["turns"],
            "hand_counts": dict(view["hand_counts"]),
        }

    def _record(self, events: list[str]) -> None:
        """Keep the full log on the server; the public log has the deals replaced by markers."""
        for ev in events:
            self.private.append(ev)
            if ev.startswith("d:"):
                if not self._prev_dealt:
                    self._deal_no += 1
                    self.public.append(f"n:{self._deal_no}")
                self._prev_dealt = True
            else:
                self._prev_dealt = False
                self.public.append(ev)


register_game("israelis", _cards("israelis", _SHARED), IsraelisAdapter)
register_game("israelis_holdem", _cards("israelis_holdem", _SHARED + _HOLDEM_ONLY), HoldemAdapter)
