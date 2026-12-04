"""Rules of apps.games.israelis_engine: draft locks, tile moves, bar entry, bearing off, blocked steps."""
from django.test import SimpleTestCase

from apps.games import israelis_engine as E
from apps.games import israelis_holdem_engine as H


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


class BlockedStepTests(SimpleTestCase):
    """Blocked steps are dropped; a win beats everything; draws need a round with no step."""

    def test_bar_checker_with_blocked_entry_drops_the_tile_and_passes_the_turn(self):
        # White on the bar, Black holds every entry point 19..24.
        s = _play_state({p: -2 for p in range(19, 25)} | {6: 2}, hand_w=("12", "56"), bar={"w": 1})
        before = list(s["points"])
        self.assertTrue(E.play_tile(s, "w", "12")[0])
        self.assertIsNone(s["result"])
        self.assertIsNone(s["pending"])
        self.assertEqual(s["turn"], "b")
        self.assertEqual(s["points"], before)
        self.assertEqual(s["bar"]["w"], 1)
        self.assertEqual(s["hands"]["w"], ["56"])
        self.assertEqual(s["played"][-1], {"player": "w", "tile": "12"})
        self.assertFalse(s["round_steps"])

    def test_double_with_only_two_of_four_steps_playable(self):
        # 12 -> 9 -> 6 can be played, 6 -> 3 is blocked by two Black checkers.
        s = _play_state({12: 1, 3: -2, 20: -2}, hand_w=("33", "12"))
        self.assertTrue(E.play_tile(s, "w", "33")[0])
        self.assertTrue(E.move(s, "w", 12, 9)[0])
        self.assertIsNotNone(s["pending"])
        self.assertTrue(E.move(s, "w", 9, 6)[0])                 # the 3rd and 4th steps are lost
        self.assertIsNone(s["result"])
        self.assertIsNone(s["pending"])
        self.assertEqual(s["turn"], "b")
        self.assertEqual(s["points"][6], 1)
        self.assertEqual(s["points"][12], 0)
        self.assertTrue(s["round_steps"])
        self.assertFalse(E.done(s, "w")[0])                      # nothing left to confirm

    def test_last_checker_borne_off_with_the_first_step_is_a_win_not_a_draw(self):
        s = _play_state({2: 1, 19: -2}, hand_w=("33", "12"))
        s["off"]["w"] = 14
        self.assertTrue(E.play_tile(s, "w", "33")[0])
        self.assertIsNone(s["result"])
        self.assertTrue(E.move(s, "w", 2, "off")[0])             # three steps of the tile stay unplayed
        self.assertEqual(s["result"], {"winner": "w", "reason": "bear_off"})

    def test_round_without_any_step_is_a_draw(self):
        # Both players are on the bar and every entry point is blocked.
        points = {p: 2 for p in range(1, 7)} | {p: -2 for p in range(19, 25)}
        s = _play_state(points, hand_w=("12",), hand_b=("34",), bar={"w": 1, "b": 1})
        self.assertTrue(E.play_tile(s, "w", "12")[0])
        self.assertIsNone(s["result"])
        self.assertEqual(s["turn"], "b")
        self.assertTrue(E.play_tile(s, "b", "34")[0])
        self.assertEqual(s["result"], {"winner": None, "reason": "no_progress"})

    def test_round_with_a_step_starts_a_new_selection(self):
        s = _play_state({13: 1, 1: -1}, hand_w=("05",), hand_b=("05",))
        E.play_tile(s, "w", "05")
        self.assertTrue(E.move(s, "w", 13, 8)[0])
        self.assertTrue(E.done(s, "w")[0])
        self.assertTrue(E.play_tile(s, "b", "05")[0])
        self.assertTrue(E.move(s, "b", 1, 6)[0])
        self.assertTrue(E.done(s, "b")[0])
        self.assertIsNone(s["result"])
        self.assertEqual(s["phase"], "selection")
        self.assertFalse(s["round_steps"])                       # reset for the new round

    def test_draw_after_the_round_cap(self):
        s = _play_state({13: 1, 1: -1}, hand_w=("05",), hand_b=())
        s["rounds"] = E.MAX_ROUNDS - 1
        E.play_tile(s, "w", "05")
        E.move(s, "w", 13, 8)
        E.done(s, "w")
        self.assertEqual(s["result"], {"winner": None, "reason": "round_cap"})

    def test_holdem_round_without_any_step_is_a_draw(self):
        points = {p: 2 for p in range(1, 7)} | {p: -2 for p in range(19, 25)}
        s = H.new_state()
        s["phase"] = "play"
        s["points"] = [0] * 25
        for p, n in points.items():
            s["points"][p] = n
        s["bar"] = {"w": 1, "b": 1}
        s["hands"] = {"w": ["12"], "b": ["34"]}
        self.assertTrue(H.play_tile(s, "w", "12")[0])
        self.assertTrue(H.play_tile(s, "b", "34")[0])
        self.assertEqual(s["result"], {"winner": None, "reason": "no_progress"})

    def test_holdem_blocked_tile_passes_the_turn_and_the_deal_goes_on(self):
        s = H.new_state()
        s["phase"] = "play"
        s["points"] = [0] * 25
        for p in range(19, 25):
            s["points"][p] = -2
        s["points"][6] = 2
        s["bar"] = {"w": 1, "b": 0}
        s["hands"] = {"w": ["12", "56"], "b": ["34"]}
        self.assertTrue(H.play_tile(s, "w", "12")[0])
        self.assertIsNone(s["pending"])
        self.assertEqual(s["turn"], "b")
        self.assertIsNone(s["result"])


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

    def test_only_tiles_that_can_enter_may_be_chosen(self):
        # White enters on 25-d: points 24 (d=1) and 23 (d=2) are blocked, 22 (d=3) is open.
        s = _play_state({13: 2, 24: -2, 23: -2}, hand_w=("00", "11", "12", "03", "22", "13"), bar={"w": 1})
        self.assertEqual(E.legal_answers(s), ["03", "13"])      # (0,3) single step, (1,3) via its 3
        self.assertFalse(E.can_enter(s, "w", "00"))
        self.assertFalse(E.can_enter(s, "w", "11"))
        self.assertFalse(E.can_enter(s, "w", "12"))
        self.assertTrue(E.can_enter(s, "w", "03"))
        self.assertFalse(E.play_tile(s, "w", "11")[0])
        self.assertFalse(E.select_tile(s, "w", "12")[0])
        self.assertEqual(len(s["hands"]["w"]), 6)
        self.assertTrue(E.play_tile(s, "w", "13")[0])

    def test_any_tile_may_be_burned_when_none_can_enter(self):
        s = _play_state({13: 2, 24: -2, 23: -2}, hand_w=("00", "11", "12"), bar={"w": 1})
        self.assertEqual(E.legal_answers(s), ["00", "11", "12"])
        self.assertTrue(E.play_tile(s, "w", "00")[0])

    def test_tile_choice_is_free_without_a_checker_on_the_bar(self):
        s = _play_state({13: 2, 24: -2, 23: -2}, hand_w=("00", "11", "03"))
        self.assertEqual(E.legal_answers(s), ["00", "03", "11"])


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


class AlternatingStarterTests(SimpleTestCase):
    @staticmethod
    def _play_rounds(eng, rounds, seed=1):
        """Play random legal turns until ``rounds`` deals were made; returns (state, events)."""
        import random
        rng = random.Random(seed)
        s = eng.new_state(ai=True)
        s["seed"] = "fixed"
        events = list(eng.perform(s, "w", "draft_auto", {})[2])
        while not s["result"] and s["draft_round"] < rounds:
            answers = E.legal_answers(s)
            act = E.answer_to_action(s, rng.choice(answers))
            ok, err, new = eng.perform(s, s["turn"], act[0], act[1])
            assert ok, err
            events += new
        return s, events

    def test_starter_alternates_and_redeal_is_immediate(self):
        for eng in (E, H):
            with self.subTest(engine=eng.FEN_PREFIX):
                s = eng.new_state()
                s["seed"] = "fixed"
                eng.perform(s, "w", "draft_auto", {})
                self.assertEqual((s["phase"], s["turn"], s["starter"]), ("play", "w", "w"))
                starters = [s["starter"]]
                for _ in range(2):
                    s, _events = self._play_rounds(eng, s["draft_round"] + 1)
                    if s["result"]:
                        break
                    starters.append(s["turn"])
                    self.assertEqual(s["phase"], "play")      # dealt at once, no idle Selection
                self.assertEqual(starters[:2], ["w", "b"])

    def test_replay_reproduces_every_redeal(self):
        for eng in (E, H):
            with self.subTest(engine=eng.FEN_PREFIX):
                s, events = self._play_rounds(eng, 3)
                if s["result"]:
                    self.skipTest("random game ended before the third deal")
                last = eng.replay(events)[-1]
                self.assertEqual(last["hands"], s["hands"])
                self.assertEqual((last["turn"], last["starter"], last["draft_round"]),
                                 (s["turn"], s["starter"], s["draft_round"]))
                self.assertEqual(s["starter"], "w")           # round 3: White again

    def test_same_seed_deals_the_same_tiles(self):
        for eng in (E, H):
            with self.subTest(engine=eng.FEN_PREFIX):
                a, b = eng.new_state(), eng.new_state()
                a["seed"] = b["seed"] = "same"
                eng.draft_auto(a)
                eng.draft_auto(b)
                self.assertEqual(a["hands"], b["hands"])
                self.assertEqual(eng.new_state()["seed"], None)  # the shared start FEN carries no seed

    def test_seed_is_never_sent_to_clients(self):
        s = E.new_state()
        E.draft_auto(s)
        self.assertNotIn("seed", E.client_view(s))
        self.assertNotIn("seed", E.loads(E.model_position(s)))
        h = H.new_state()
        H.draft_auto(h)
        self.assertNotIn("seed", H.view_for(h, "w"))
        self.assertEqual(H.view_for(h, "w")["starter"], "w")


class DealClockDelayTests(SimpleTestCase):
    def test_clock_waits_for_the_deal_animation_of_a_new_deal_only(self):
        from apps.games import israelis_family as fam

        s = E.new_state()
        E.draft_auto(s)
        delay = fam.clock_start_delay("israelis", 0, s)
        self.assertAlmostEqual(delay, 28 * E.DRAFT_STEP_SECONDS + E.DRAFT_END_PAUSE_SECONDS)
        self.assertEqual(fam.clock_start_delay("israelis", s["draft_round"], s), 0.0)  # no deal made

    def test_holdem_deals_instantly_so_its_clock_never_waits(self):
        from apps.games import israelis_family as fam

        h = H.new_state()
        H.draft_auto(h)
        self.assertEqual(fam.clock_start_delay("israelis_holdem", 0, h), 0.0)
