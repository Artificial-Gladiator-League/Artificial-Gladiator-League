"""Rules of apps.games.israelis_engine: draft locks, tile moves, bar entry, bearing off."""
from django.test import SimpleTestCase

from apps.games import israelis_engine as E


def _play_state(points: dict, hand_w=("12",), hand_b=("34",), bar=None):
    """A Play-phase position with White to move: ``points`` maps point -> signed count."""
    s = E.new_state()
    s["phase"] = "play"
    s["points"] = [0] * 25
    for p, n in points.items():
        s["points"][p] = n
    s["bar"] = {"w": 0, "b": 0, **(bar or {})}
    s["hands"] = {"w": list(hand_w), "b": list(hand_b)}
    s["pool"] = {"A": [], "B": [], "C": []}
    return s


class DraftLockTests(SimpleTestCase):
    def test_taking_from_a_locks_group_until_opponent_takes_from_it(self):
        s = E.new_state()
        self.assertTrue(E.draft_take(s, "w", "11")[0])
        self.assertTrue(E.draft_take(s, "b", "12")[0])           # Black takes from C
        self.assertNotIn("22", E.draft_options(s, "w"))         # A still locked for White
        self.assertFalse(E.draft_take(s, "w", "22")[0])
        self.assertIn("05", E.draft_options(s, "w"))            # B and C stay open
        self.assertTrue(E.draft_take(s, "w", "13")[0])
        self.assertTrue(E.draft_take(s, "b", "22")[0])           # Black takes from A
        self.assertIn("33", E.draft_options(s, "w"))            # lock moved to Black
        self.assertNotIn("33", E.draft_options(s, "b"))

    def test_lock_is_lifted_when_opponent_already_has_fourteen(self):
        s = E.new_state()
        E.draft_take(s, "w", "11")
        s["hands"]["b"] = ["x"] * E.HAND_SIZE
        self.assertIn("22", E.draft_options(s, "w"))

    def test_auto_draft_deals_fourteen_each_and_starts_play(self):
        s = E.new_state()
        events = E.draft_auto(s)
        self.assertEqual(len(events), 28)
        self.assertEqual((len(s["hands"]["w"]), len(s["hands"]["b"])), (14, 14))
        self.assertEqual(sorted(s["hands"]["w"] + s["hands"]["b"]), sorted(E.ALL_TILES))
        self.assertEqual((s["phase"], s["turn"]), ("play", "w"))
        self.assertEqual(E.replay(events)[-1]["hands"], s["hands"])


class TileMoveTests(SimpleTestCase):
    def test_double_grants_four_moves_and_done_only_after_all(self):
        s = _play_state({13: 4, 1: -2}, hand_w=("33", "12"))
        self.assertTrue(E.play_tile(s, "w", "33")[0])
        self.assertEqual(s["pending"]["dice"], [3, 3, 3, 3])
        for frm, to in ((13, 10), (13, 10), (10, 7)):
            self.assertTrue(E.move(s, "w", frm, to)[0])
        self.assertFalse(E.done(s, "w")[0])                      # one move left
        self.assertTrue(E.move(s, "w", 13, 10)[0])
        self.assertTrue(E.awaiting_done(s))
        self.assertFalse(E.move(s, "w", 10, 7)[0])               # no fifth move
        self.assertTrue(E.done(s, "w")[0])
        self.assertEqual(s["turn"], "b")
        self.assertEqual(s["points"][7], 1)
        self.assertEqual(s["points"][10], 2)

    def test_zero_zero_is_a_pass(self):
        s = _play_state({13: 2, 1: -2}, hand_w=("00", "12"))
        before = list(s["points"])
        self.assertTrue(E.play_tile(s, "w", "00")[0])
        self.assertTrue(E.awaiting_done(s))
        self.assertTrue(E.done(s, "w")[0])
        self.assertEqual(s["points"], before)
        self.assertEqual(s["turn"], "b")
        self.assertEqual(s["played"][-1], {"player": "w", "tile": "00"})

    def test_zero_tile_grants_a_single_move(self):
        s = _play_state({13: 2, 1: -2}, hand_w=("05",))
        E.play_tile(s, "w", "05")
        self.assertEqual(s["pending"]["dice"], [5])

    def test_stuck_with_moves_left_is_a_draw(self):
        # White on the bar, Black holds every entry point 19..24.
        s = _play_state({p: -2 for p in range(19, 25)} | {6: 2}, hand_w=("12",), bar={"w": 1})
        self.assertTrue(E.play_tile(s, "w", "12")[0])
        self.assertEqual(s["result"], {"winner": None, "reason": "no_legal_move"})


class BarEntryTests(SimpleTestCase):
    def test_checker_on_bar_must_enter_first_and_may_hit(self):
        s = _play_state({13: 2, 23: -2, 22: -1, 1: -1}, hand_w=("23",), bar={"w": 1})
        E.play_tile(s, "w", "23")
        steps = E.legal_steps(s)
        self.assertTrue(steps)
        self.assertTrue(all(st["from"] == "bar" for st in steps))
        self.assertNotIn(23, [st["to"] for st in steps])        # 25-2 is blocked
        self.assertFalse(E.move(s, "w", 13, 10)[0])              # must enter first
        self.assertTrue(E.move(s, "w", "bar", 22)[0])           # 25-3 hits the blot
        self.assertEqual(s["bar"], {"w": 0, "b": 1})
        self.assertEqual(s["points"][22], 1)
        self.assertTrue(E.move(s, "w", 13, 11)[0])               # then free to move


class BearOffTests(SimpleTestCase):
    def test_exact_and_overshoot_bear_off(self):
        s = _play_state({5: 1, 3: 1, 19: -2}, hand_w=("46",))
        s["off"]["w"] = 13
        E.play_tile(s, "w", "46")
        offs = {st["from"] for st in E.legal_steps(s) if st["to"] == "off"}
        self.assertEqual(offs, {5})                              # the 6 overshoots only from the highest point
        self.assertTrue(E.move(s, "w", 5, "off")[0])
        self.assertEqual(s["pending"]["dice"], [4])
        self.assertTrue(E.move(s, "w", 3, "off")[0])             # now 3 is the highest point
        self.assertEqual(s["result"], {"winner": "w", "reason": "bear_off"})

    def test_no_bear_off_while_a_checker_is_outside_home(self):
        s = _play_state({7: 1, 2: 1, 19: -2}, hand_w=("26",))
        E.play_tile(s, "w", "26")
        self.assertNotIn("off", [st["to"] for st in E.legal_steps(s)])
        self.assertFalse(E.move(s, "w", 2, "off")[0])
