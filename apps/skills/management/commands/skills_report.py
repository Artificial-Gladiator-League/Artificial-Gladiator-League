"""Play batches of skill matches per game and print the Phase 1 fun report.

    python manage.py skills_report                      # all games, 300 matches each
    python manage.py skills_report --game chess --matches 120
    python manage.py skills_report --sensitivity        # also test that changing a skill changes play
    python manage.py skills_report --json report.json

Matches are played by several worker processes. The same --seed always gives the same report.
Exit code 1 if any pass/fail check fails.
"""
import json
import os
import sys
import time

from django.core.management.base import BaseCommand

from apps.skills import conf, presets, registry, reporting


class Command(BaseCommand):
    help = "Play skill matches (ready fighters vs the sparring bot) and report how fun they are."

    def add_arguments(self, parser):
        parser.add_argument("--game", action="append", choices=registry.GAMES, help="Limit to one game (repeatable).")
        parser.add_argument("--matches", type=int, default=300,
                            help="Matches per game, shared between the 3 ready fighters (default 300).")
        parser.add_argument("--per-fighter", type=int, help="Matches per ready fighter (overrides --matches).")
        parser.add_argument("--baseline-matches", type=int, default=60,
                            help="Matches of the sparring bot against the no-skill bot (default 60).")
        parser.add_argument("--seed", default="report", help="Base seed: the same seed gives the same report.")
        parser.add_argument("--workers", type=int, default=min(6, os.cpu_count() or 1),
                            help="Worker processes (1 = play everything in this process).")
        parser.add_argument("--sensitivity", action="store_true",
                            help="Also test that changing one skill changes how a fighter plays.")
        parser.add_argument("--sensitivity-only", action="store_true",
                            help="Run only the sensitivity test (no match report).")
        parser.add_argument("--only-rule", action="append",
                            help="Sensitivity: test only this rule (repeatable), for a closer look at one skill.")
        parser.add_argument("--sensitivity-matches", type=int, default=24)
        parser.add_argument("--json", dest="json_path", help="Also write the numbers to this file.")

    def handle(self, *args, **opts):
        games = opts["game"] or list(registry.GAMES)
        pool = reporting.make_pool(opts["workers"])
        report, failed = {}, False
        started = time.monotonic()
        try:
            for game in games:
                per_fighter = opts["per_fighter"] or -(-opts["matches"] // 3)
                per_fighter += per_fighter % 2          # even, so each colour is played equally often
                fighters = presets.ready_fighters(game)
                sparring = presets.sparring_bot(game)
                self.stdout.write(self.style.MIGRATE_HEADING(
                    f"\n== {registry.GAME_LABELS[game]} ({per_fighter * 3} matches, limit {conf.move_limit(game)}) =="))
                entry = {}
                if not opts["sensitivity_only"]:
                    rows = []
                    for fighter in fighters:       # one chunk per fighter, spread over the worker processes
                        chunk_started = time.monotonic()
                        rows += reporting.run_batch(game, [fighter], sparring, per_fighter, opts["seed"], pool)
                        self.stdout.write(f"  [{fighter['name']}: {per_fighter} matches in "
                                          f"{time.monotonic() - chunk_started:.0f}s]")
                    summary = reporting.summarise(rows)
                    baseline = reporting.sparring_vs_baseline(game, opts["baseline_matches"], opts["seed"], pool)
                    results = reporting.checks(summary, baseline)
                    self._print(game, summary, baseline, results)
                    entry = {"summary": summary, "baseline_score": baseline,
                             "checks": [{"check": n, "pass": ok, "value": v} for n, ok, v in results]}
                    failed |= not all(ok for _, ok, _ in results)
                if opts["sensitivity"] or opts["sensitivity_only"]:
                    sens = []
                    for fighter in fighters:
                        part = reporting.sensitivity(game, fighter, sparring, matches=opts["sensitivity_matches"],
                                                     base_seed=opts["seed"], pool=pool,
                                                     only_rules=opts["only_rule"])
                        if not part:
                            continue
                        self._print_sensitivity(fighter["name"], part)
                        sens.append({"fighter": fighter["name"], "skills": part})
                        failed |= not all(s["significant"] or s["rare"] for s in part)
                    entry["sensitivity"] = sens
                report[game] = entry
        finally:
            if pool:
                pool.close()
                pool.join()
        if opts["json_path"]:
            with open(opts["json_path"], "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2, default=str)
        self.stdout.write(f"\nTotal time: {time.monotonic() - started:.0f}s")
        self.stdout.write("\n" + (self.style.ERROR("SOME CHECKS FAILED") if failed else self.style.SUCCESS("ALL CHECKS PASSED")))
        if failed:
            sys.exit(1)

    def _print(self, game, s, baseline, results):
        unit = "plies" if game in ("chess", "breakthrough") else "rounds"
        w = self.stdout.write
        for name, st in s["by_fighter"].items():
            w(f"  {name:10s} vs sparring: {st['win']} wins, {st['loss']} losses, {st['draw']} draws "
              f"(win rate {st['win_rate']:.1%})")
        w(f"  Totals: {s['wins']} fighter wins, {s['losses']} sparring wins, {s['draws']} draws")
        w("  How games ended: " + ", ".join(f"{k} {v}" for k, v in s["reasons"].items()))
        w(f"  Stopped by move limit: {s['limit_stops']} ({s['limit_rate']:.1%})")
        w(f"  Average length: {s['avg_length']:.1f} {unit} ({s['avg_turns']:.0f} decisions)")
        w(f"  Matches that repeat an earlier one move for move: {s['duplicate_games']} of {s['matches']}")
        w(f"  Most times one position occurred: {s['max_repeat']}")
        fm = s["first_mover_win_rate"]
        w(f"  Side moving first wins {fm:.1%} of decided games" if fm is not None else "  No decided games")
        w(f"  Time per match: average {s['avg_seconds']:.2f}s, worst {s['worst_seconds']:.2f}s")
        w(f"  Sparring bot vs a no-skill bot: scores {baseline:.1%}")
        for name, ok, value in results:
            w(("  PASS " if ok else "  FAIL ") + f"{name}: {value}")

    def _print_sensitivity(self, fighter, sens):
        w = self.stdout.write
        w(f"  Skill sensitivity, {fighter} (one skill's strength reversed):")
        for s in sens:
            status = "RARE " if s["rare"] else ("PASS " if s["significant"] else "FAIL ")
            w("    " + status +
              f"{s['rule']}: where it can matter ({s['positions']} positions) the choice differs in "
              f"{s['variant_differs']:.1%} (control {s['control_differs']:.1%}, p={s['p_positions']:.2g}); "
              f"preference for the skill {s['preference_with']:+.3f} vs {s['preference_reversed']:+.3f} "
              f"when reversed (p={s['p_matches']:.2g})"
              + (" [too few chances in random matches to test: covered by unit tests]" if s["rare"] else ""))
