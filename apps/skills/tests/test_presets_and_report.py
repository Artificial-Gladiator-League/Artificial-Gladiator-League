import math

from django.test import SimpleTestCase

from apps.skills import presets, registry, reporting
from apps.skills.validation import validate_loadout


class PresetTests(SimpleTestCase):
    def test_every_game_has_a_sparring_bot_and_three_ready_fighters(self):
        for game in registry.GAMES:
            ready = presets.ready_fighters(game)
            self.assertEqual([f["name"] for f in ready], ["Berserker", "Fortress", "Squeezer"], game)
            spar = presets.sparring_bot(game)
            self.assertEqual(spar["name"], "Sparring Partner")
            for loadout in [spar, *ready]:
                self.assertEqual(validate_loadout(loadout), loadout)     # already in normal form
                self.assertEqual(loadout["game"], game)
                self.assertLessEqual(len(loadout["skills"]), 5)

    def test_ready_fighters_have_different_personalities(self):
        for game in registry.GAMES:
            sets = [frozenset(s["rule"] for s in f["skills"]) for f in presets.ready_fighters(game)]
            self.assertEqual(len(set(sets)), 3, game)


class StatisticsTests(SimpleTestCase):
    def test_two_proportion_test(self):
        z, p = reporting.two_proportion_p(60, 100, 20, 100)
        self.assertGreater(z, 5)
        self.assertLess(p, 1e-6)
        _, p_same = reporting.two_proportion_p(30, 100, 31, 100)
        self.assertGreater(p_same, 0.5)
        self.assertEqual(reporting.two_proportion_p(0, 50, 0, 50), (0.0, 1.0))
        self.assertEqual(reporting.two_proportion_p(0, 0, 0, 0), (0.0, 1.0))      # a skill with no chances

    def test_welch_test(self):
        _, p = reporting.welch_p([0.5, 0.6, 0.55, 0.52, 0.58], [0.1, 0.12, 0.09, 0.11, 0.13])
        self.assertLess(p, 1e-4)
        self.assertEqual(reporting.welch_p([1.0, 1.0], [1.0, 1.0]), (0.0, 1.0))
        self.assertTrue(math.isinf(reporting.welch_p([1.0, 1.0], [2.0, 2.0])[0]))


class SensitivityTests(SimpleTestCase):
    def test_reversing_a_strong_skill_changes_play_clearly(self):
        game = "breakthrough"
        fighter = presets.ready_fighters(game)[0]            # Berserker: rush_runner, stay_protected, capture
        results = reporting.sensitivity(game, fighter, presets.sparring_bot(game), matches=6, base_seed="t")
        self.assertEqual([r["rule"] for r in results], ["rush_runner", "stay_protected", "capture"])
        advance = results[0]
        self.assertGreater(advance["variant_differs"], advance["control_differs"] + 0.2)
        self.assertLess(advance["p_positions"], 0.001)
        self.assertGreater(advance["preference_with"], advance["preference_reversed"])
