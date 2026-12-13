"""The skill bot and the match loop. Pure Python: no database, no web request.

A bot never invents moves. The game adapter lists the legal moves from the existing engine; the bot
only scores and picks among them:

1. an immediate win is always taken;
2. the adapter's built-in safety check removes moves that give pieces away for free;
3. every remaining move scores the sum of ``weight x feature`` over the fighter's skills
   (feature from 0 to 1; a skill outside its from_turn / until_turn window scores 0);
4. the best score wins; ties are broken with the match's seeded random generator.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from apps.skills import conf, registry

WIN_RULE = "win_now"
WIN_TEXT = "Take the win."


class MatchTimeout(Exception):
    """The match ran past its wall-clock limit."""


class Cand:
    """One legal choice. Adapters subclass this and add whatever their rules need."""
    __slots__ = ("key", "kind", "wins_now", "turn", "ctx")

    def __init__(self, key: str, kind: str, ctx, wins_now: bool = False):
        self.key = key
        self.kind = kind
        self.ctx = ctx
        self.wins_now = wins_now
        self.turn = 0


@dataclass
class Decision:
    side: int
    cands: list


@dataclass
class Outcome:
    winner: int | None
    reason: str


@dataclass
class Skill:
    card: registry.RuleCard
    weight: float
    options: dict
    from_turn: int | None
    until_turn: int | None

    def active(self, turn: int) -> bool:
        return (self.from_turn is None or turn >= self.from_turn) and \
               (self.until_turn is None or turn <= self.until_turn)


class SkillBot:
    def __init__(self, loadout: dict):
        self.loadout = loadout
        self.name = loadout["name"]
        cards = registry.catalog(loadout["game"])
        self.skills = []
        for item in loadout["skills"]:
            options = {k: v for k, v in item.items() if k not in ("rule", "weight")}
            self.skills.append(Skill(cards[item["rule"]], float(item["weight"]), options,
                                     options.get("from_turn"), options.get("until_turn")))

    def choose(self, adapter, decision: Decision, turn: int, rng: random.Random):
        """Return (chosen candidate, record) where record says which skills decided the move."""
        cands = decision.cands
        for cand in cands:
            cand.turn = turn
        wins = [c for c in cands if c.wins_now]
        if wins:
            chosen = rng.choice(wins)
            return chosen, {"fired": {"rule": WIN_RULE, "value": 0, "text": WIN_TEXT}, "contrib": {}}
        cands = adapter.safe(cands)
        best, best_score, best_parts = [], None, {}
        for cand in cands:
            total, parts = adapter.nudge(cand), {}
            for skill in self.skills:
                if not skill.active(turn) or cand.kind not in skill.card.decisions:
                    continue
                value = skill.card.feature(cand, skill.options)
                value = 0.0 if value != value else min(1.0, max(0.0, float(value)))
                if value:
                    parts[skill.card.name] = skill.weight * value
                    total += parts[skill.card.name]
            if best_score is None or total > best_score + 1e-9:
                best, best_score, best_parts = [(cand, parts)], total, parts
            elif total > best_score - 1e-9:
                best.append((cand, parts))
        chosen, parts = rng.choice(best)
        parts = {k: round(v, 2) for k, v in parts.items() if abs(v) > 1e-9}
        fired = None
        if parts:
            top = max(parts, key=lambda k: abs(parts[k]))
            fired = {"rule": top, "value": parts[top]}
        return chosen, {"fired": fired, "contrib": parts}


@dataclass
class MatchResult:
    game: str
    seed: str
    names: list
    winner: int | None            # 0, 1 or None for a draw
    reason: str
    length: int                   # plies (chess, Breakthrough) or rounds (Israelis, Hold'em)
    turns: int                    # decisions made by the bots
    moves: list                   # public move strings, safe to send to a browser
    decisions: list               # one record per decision: who, which move, which skill fired
    max_repeat: int               # most times one position occurred
    seconds: float
    private_events: list = field(default_factory=list)   # full event log (hidden info): server only

    def to_dict(self, include_private: bool = False) -> dict:
        out = {
            "game": self.game, "seed": self.seed, "names": self.names, "winner": self.winner,
            "reason": self.reason, "length": self.length, "turns": self.turns, "moves": self.moves,
            "decisions": self.decisions, "max_repeat": self.max_repeat,
        }
        if include_private:
            out["private_events"] = self.private_events
        return out


def play_match(game: str, loadouts: list[dict], *, seed, limit: int | None = None,
               timeout: float | None = None, observer=None) -> MatchResult:
    """Play one match between two fighters. Fighter 0 moves first (White / the starter).

    The same loadouts and seed always give the same match. ``observer(adapter, decision, turn,
    chosen)`` is for the report tooling: it is called before each chosen move is played.
    """
    started = time.monotonic()
    deadline = started + (conf.match_timeout_seconds() if timeout is None else timeout)
    limit = conf.move_limit(game) if limit is None else limit
    rng = random.Random(f"{seed}:play")
    adapter = registry.adapter_for(game)
    adapter.start(random.Random(f"{seed}:deal"))
    bots = [SkillBot(loadouts[0]), SkillBot(loadouts[1])]
    turns = [0, 0]
    decisions = []
    repeats: dict = {}
    outcome = None
    while outcome is None:
        if time.monotonic() > deadline:
            raise MatchTimeout(f"The match took longer than {deadline - started:.0f} seconds.")
        step = adapter.advance(rng, limit)
        if isinstance(step, Outcome):
            outcome = step
            break
        key = adapter.position_key(step.side)
        repeats[key] = repeats.get(key, 0) + 1
        # A turn is one move in chess and Breakthrough, and one tile with all its checker steps in Israelis.
        starts_turn = getattr(adapter, "starts_turn", None)
        if starts_turn is None or starts_turn(step):
            turns[step.side] += 1
        chosen, record = bots[step.side].choose(adapter, step, turns[step.side], rng)
        if observer is not None:
            observer(adapter, step, turns[step.side], chosen)
        first = len(adapter.public)
        adapter.apply(chosen, rng)
        decisions.append({"ev": first, "side": step.side, "turn": turns[step.side],
                          "move": chosen.key, **record})
    return MatchResult(
        game=game, seed=str(seed), names=[b.name for b in bots], winner=outcome.winner,
        reason=outcome.reason, length=adapter.length(), turns=len(decisions),
        moves=list(adapter.public), decisions=decisions,
        max_repeat=max(repeats.values()) if repeats else 1,
        seconds=time.monotonic() - started, private_events=list(adapter.private),
    )
