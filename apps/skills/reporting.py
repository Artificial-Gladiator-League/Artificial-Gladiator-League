"""Numbers for the match report: batches of matches, pass/fail checks and the skill-sensitivity test."""
from __future__ import annotations

import collections
import copy
import math
import random
import statistics
from dataclasses import dataclass

from apps.skills import presets, registry
from apps.skills.engine import SkillBot, play_match
from apps.skills.validation import validate_loadout

# Pass/fail thresholds (from the Phase 1 brief)
MAX_LIMIT_STOP_RATE = 0.10
MAX_WIN_RATE_VS_SPARRING = 0.75
MAX_POSITION_REPEATS = 3
# My own extra checks, so the sparring bot is "beatable but not random"
MIN_FIGHTER_WIN_RATE = 0.35
MAX_FIGHTER_WIN_RATE = 0.65
MIN_SPARRING_VS_BASELINE = 0.60
SIGNIFICANT_P = 0.01           # same positions: does the choice differ more than by tie-break luck?
SIGNIFICANT_MATCH_P = 0.01     # whole matches: does the skill show up more in the moves played?
MIN_RELEVANT_POSITIONS = 30    # fewer chances than this to use a skill: reported as "rare", not failed


@dataclass
class Row:
    fighter: str
    fighter_first: bool
    outcome: str          # "win", "loss" or "draw" for the ready fighter
    reason: str
    length: int
    turns: int
    max_repeat: int
    seconds: float
    moves: tuple


def _outcome(winner, fighter_first: bool) -> str:
    if winner is None:
        return "draw"
    return "win" if (winner == 0) == fighter_first else "loss"


def _init_worker() -> None:
    import django
    django.setup()


def make_pool(workers: int):
    """A pool of worker processes for the report (None means: do everything in this process)."""
    if workers <= 1:
        return None
    import multiprocessing
    return multiprocessing.get_context("spawn").Pool(workers, initializer=_init_worker)


def _map(pool, function, tasks):
    return pool.map(function, tasks, chunksize=2) if pool else [function(t) for t in tasks]


def _play_one(task) -> Row:
    game, fighter, opponent, i, base_seed = task
    first = i % 2 == 0
    result = play_match(game, [fighter, opponent] if first else [opponent, fighter],
                        seed=f"{base_seed}:{game}:{fighter['name']}:{i}")
    return Row(fighter["name"], first, _outcome(result.winner, first), result.reason,
               result.length, result.turns, result.max_repeat, result.seconds, tuple(result.moves))


def run_batch(game: str, fighters: list[dict], opponent: dict, matches: int, base_seed, pool=None) -> list[Row]:
    """Each fighter plays the opponent ``matches`` times, taking turns to move first."""
    return _map(pool, _play_one, [(game, f, opponent, i, base_seed) for f in fighters for i in range(matches)])


def baseline_bot(game: str) -> dict:
    """A bot with no skills worth anything: it only has the built-in safety check."""
    rule = next(iter(registry.catalog(game)))
    return validate_loadout({"format_version": 1, "game": game, "name": "Baseline bot",
                             "skills": [{"rule": rule, "weight": 0}]})


def summarise(rows: list[Row]) -> dict:
    total = len(rows)
    by_fighter = {}
    for row in rows:
        stats = by_fighter.setdefault(row.fighter, {"win": 0, "loss": 0, "draw": 0})
        stats[row.outcome] += 1
    for stats in by_fighter.values():
        stats["games"] = sum(stats.values())
        stats["win_rate"] = stats["win"] / stats["games"]
    decisive = [r for r in rows if r.outcome != "draw"]
    first_wins = sum(1 for r in decisive if (r.outcome == "win") == r.fighter_first)
    seconds = [r.seconds for r in rows]
    return {
        "matches": total,
        "by_fighter": by_fighter,
        "wins": sum(1 for r in rows if r.outcome == "win"),
        "losses": sum(1 for r in rows if r.outcome == "loss"),
        "draws": sum(1 for r in rows if r.outcome == "draw"),
        "limit_stops": sum(1 for r in rows if r.reason == "move_limit"),
        "reasons": dict(sorted(collections.Counter(r.reason for r in rows).items(), key=lambda kv: -kv[1])),
        "limit_rate": sum(1 for r in rows if r.reason == "move_limit") / total,
        "repetition_endings": sum(1 for r in rows if r.reason == "repetition"),
        "avg_length": statistics.mean(r.length for r in rows),
        "avg_turns": statistics.mean(r.turns for r in rows),
        "max_repeat": max(r.max_repeat for r in rows),
        "duplicate_games": total - len({r.moves for r in rows}),
        "first_mover_win_rate": first_wins / len(decisive) if decisive else None,
        "avg_seconds": statistics.mean(seconds),
        "worst_seconds": max(seconds),
    }


def checks(summary: dict, baseline_rate: float) -> list[tuple[str, bool, str]]:
    rates = {name: st["win_rate"] for name, st in summary["by_fighter"].items()}
    top = max(rates, key=rates.get)
    outside = {n: r for n, r in rates.items() if not MIN_FIGHTER_WIN_RATE <= r <= MAX_FIGHTER_WIN_RATE}
    return [
        ("Stopped by the move limit under 10%", summary["limit_rate"] < MAX_LIMIT_STOP_RATE,
         f"{summary['limit_rate']:.1%}"),
        ("No fighter wins more than 75% against the sparring bot", rates[top] <= MAX_WIN_RATE_VS_SPARRING,
         f"highest is {top} at {rates[top]:.1%}"),
        ("Each ready fighter wins 35% to 65%", not outside,
         ", ".join(f"{n} {r:.1%}" for n, r in rates.items())),
        ("No position repeats more than 3 times", summary["max_repeat"] <= MAX_POSITION_REPEATS,
         f"most repeats {summary['max_repeat']}"),
        ("Sparring bot is not random (beats the no-skill bot at least 60%)",
         baseline_rate >= MIN_SPARRING_VS_BASELINE, f"{baseline_rate:.1%}"),
    ]


def _baseline_one(task) -> float:
    game, i, base_seed = task
    sparring, baseline = presets.sparring_bot(game), baseline_bot(game)
    first = i % 2 == 0
    result = play_match(game, [sparring, baseline] if first else [baseline, sparring],
                        seed=f"{base_seed}:{game}:baseline:{i}")
    out = _outcome(result.winner, first)
    return 1.0 if out == "win" else (0.5 if out == "draw" else 0.0)


def sparring_vs_baseline(game: str, matches: int, base_seed, pool=None) -> float:
    """The sparring bot's score against the no-skill bot (a win is 1, a draw is half)."""
    scores = _map(pool, _baseline_one, [(game, i, base_seed) for i in range(matches)])
    return sum(scores) / matches


# ── Statistics (normal approximation; fine for the sample sizes used here) ──
def two_proportion_p(x1: int, n1: int, x2: int, n2: int) -> tuple[float, float]:
    if n1 == 0 or n2 == 0:
        return 0.0, 1.0
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0.0
    if se == 0:
        return 0.0, 1.0
    z = (x1 / n1 - x2 / n2) / se
    return z, math.erfc(abs(z) / math.sqrt(2))


def welch_p(a: list[float], b: list[float]) -> tuple[float, float]:
    if len(a) < 2 or len(b) < 2:
        return 0.0, 1.0
    va, vb = statistics.variance(a), statistics.variance(b)
    se = math.sqrt(va / len(a) + vb / len(b))
    if se == 0:
        return (0.0, 1.0) if statistics.mean(a) == statistics.mean(b) else (math.inf, 0.0)
    t = (statistics.mean(a) - statistics.mean(b)) / se
    return t, math.erfc(abs(t) / math.sqrt(2))


# ── Does changing one skill change how a fighter plays? ─────────────────────
def _variant(fighter: dict, index: int) -> dict:
    """The same fighter with one skill's strength reversed."""
    changed = copy.deepcopy(fighter)
    changed["skills"][index]["weight"] = -changed["skills"][index]["weight"]
    return validate_loadout(changed)


def _relevant_values(adapter, step, turn, skill):
    """The moves on offer (after the built-in safety check) and the skill's value for each, if the
    skill can matter here: it is switched on this turn and its value differs between the moves."""
    if not skill.active(turn):
        return None
    offered = adapter.safe(step.cands)
    values = [min(1.0, max(0.0, float(skill.card.feature(c, skill.options)))) for c in offered]
    if len(offered) < 2 or max(values) - min(values) < 1e-9:
        return None
    return offered, values


def _preference(adapter, step, turn, skill, chosen):
    """How much better than the average offered move the chosen one scores on this skill."""
    found = _relevant_values(adapter, step, turn, skill)
    if found is None:
        return None
    offered, values = found
    own = min(1.0, max(0.0, float(skill.card.feature(chosen, skill.options))))
    return own - statistics.mean(values)


def _sens_skill(task) -> dict:
    """Reverse one skill's strength and measure, only where that skill can matter (it is switched
    on and the offered moves differ in its value), whether play changes."""
    game, fighter, opponent, index, matches, base_seed = task
    skill_data = fighter["skills"][index]
    variant = _variant(fighter, index)
    rule = skill_data["rule"]
    variant_bot, control_bot, base_bot = SkillBot(variant), SkillBot(fighter), SkillBot(fighter)
    skill = base_bot.skills[index]

    compared = {"n": 0, "variant_diff": 0, "control_diff": 0}
    with_skill, without = [], []
    for i in range(matches):
        first = i % 2 == 0
        side = 0 if first else 1
        seed = f"{base_seed}:{game}:sens:{rule}:{i}"
        counter = {"n": 0}
        prefs = []

        def observe(adapter, step, turn, chosen, side=side, seed=seed, counter=counter, prefs=prefs):
            if step.side != side:
                return
            pref = _preference(adapter, step, turn, skill, chosen)
            if pref is None:
                return
            counter["n"] += 1
            key = f"{seed}:{counter['n']}"
            mine, _ = variant_bot.choose(adapter, step, turn, random.Random(key + ":v"))
            same, _ = control_bot.choose(adapter, step, turn, random.Random(key + ":c"))
            compared["n"] += 1
            compared["variant_diff"] += mine.key != chosen.key
            compared["control_diff"] += same.key != chosen.key
            prefs.append(pref)

        play_match(game, [fighter, opponent] if first else [opponent, fighter], seed=seed, observer=observe)
        if prefs:
            with_skill.append(statistics.mean(prefs))

        # the same skill, reversed, playing its own match
        flipped = []

        def observe_flipped(adapter, step, turn, chosen, side=side, flipped=flipped):
            if step.side == side:
                pref = _preference(adapter, step, turn, skill, chosen)
                if pref is not None:
                    flipped.append(pref)

        play_match(game, [variant, opponent] if first else [opponent, variant],
                   seed=f"{base_seed}:{game}:flip:{rule}:{i}", observer=observe_flipped)
        if flipped:
            without.append(statistics.mean(flipped))

    z1, p1 = two_proportion_p(compared["variant_diff"], compared["n"], compared["control_diff"], compared["n"])
    t, p2 = welch_p(with_skill, without)
    enough = compared["n"] >= MIN_RELEVANT_POSITIONS and len(with_skill) >= 5 and len(without) >= 5
    pref_with = statistics.mean(with_skill) if with_skill else 0.0
    pref_without = statistics.mean(without) if without else 0.0
    return {
        "rule": rule, "weight": skill_data["weight"], "positions": compared["n"],
        "variant_differs": compared["variant_diff"] / max(1, compared["n"]),
        "control_differs": compared["control_diff"] / max(1, compared["n"]),
        "p_positions": p1, "z_positions": z1,
        "preference_with": pref_with, "preference_reversed": pref_without,
        "p_matches": p2, "t_matches": t, "enough_chances": enough,
        "significant": enough and p1 < SIGNIFICANT_P and compared["variant_diff"] > compared["control_diff"]
                       and p2 < SIGNIFICANT_MATCH_P and pref_with > pref_without,
        "rare": not enough,
    }


def sensitivity(game: str, fighter: dict, opponent: dict, *, matches: int, base_seed, pool=None,
                only_rules=None) -> list[dict]:
    """For each skill of ``fighter``: reverse its strength and compare, over many positions and
    many matches, how the play changes against a control (the unchanged fighter with another
    random tie-break). ``only_rules`` limits it to some skills."""
    tasks = [(game, fighter, opponent, index, matches, base_seed)
             for index, skill in enumerate(fighter["skills"])
             if skill["weight"] != 0 and (not only_rules or skill["rule"] in only_rules)]
    return _map(pool, _sens_skill, tasks)
