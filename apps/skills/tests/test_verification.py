"""Named verification tests per game: legal moves, takes a win, blocks an opponent's win, safety, and
still plays when every move is bad. Chess rules that the match report cannot reach (castle, promote_pawn)
are tested here too. Some of these checks live in test_engine.py; the class docstrings say where."""
import json
import random

import chess
from django.test import SimpleTestCase

from apps.games import breakthrough_engine as bt
from apps.games import israelis_engine as isr
from apps.games import israelis_holdem_engine as holdem
from apps.skills import presets, registry
from apps.skills.engine import SkillBot, play_match
from apps.skills.tests.test_engine import choose_in_chess, fighter


def _chess_decision(fen):
    adapter = registry.adapter_for("chess")
    adapter.start(random.Random(1))
    adapter.board = chess.Board(fen)
    adapter.seen = {adapter._key(adapter.board): 1}
    return adapter, adapter.advance(random.Random(1), 200)


def _bt_decision(fen, side=None):
    adapter = registry.adapter_for("breakthrough")
    adapter.start(random.Random(1))
    adapter.table.current_fen = fen
    return adapter, adapter.advance(random.Random(1), 150)


def _bt_pick(fen, loadout, seed):
    adapter, decision = _bt_decision(fen)
    chosen, record = SkillBot(loadout).choose(adapter, decision, 3, random.Random(seed))
    return chosen.key, record


def _isr_position(game="israelis", *, points, hands, off=0, bar=0, pending=None, opp_off=0):
    """A White-to-move play-phase position. ``points`` maps point -> signed checker count."""
    engine = isr if game == "israelis" else holdem
    state = engine.new_state()
    state["phase"] = "play"
    state["points"] = [0] * 25
    for point, count in points.items():
        state["points"][point] = count
    state["hands"] = {"w": list(hands), "b": ["11"]}
    state["off"] = {"w": off, "b": opp_off}
    state["bar"] = {"w": bar, "b": 0}
    state["pending"] = pending
    adapter = registry.adapter_for(game)
    adapter.start(random.Random(1))
    adapter.state = state
    return adapter, adapter.advance(random.Random(1), 100)


def _isr_pick(position, loadout, seed, turn=3):
    adapter, decision = position
    chosen, record = SkillBot(loadout).choose(adapter, decision, turn, random.Random(seed))
    return chosen.key, record


class ChessVerificationTests(SimpleTestCase):
    """Legal moves, immediate win, safety and "every move is bad" are in test_engine.py
    (LegalityParityTests, BotBehaviourTests, EveryMoveLosesTests). Blocking a win and the two rules the
    match report cannot reach are tested here."""

    # Black to move; White threatens Qxf7#. Only a few moves stop it.
    SCHOLARS = "r1bqkbnr/pppp1ppp/2n5/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR b KQkq - 3 3"

    def _stops_mate(self, board, move):
        after = board.copy()
        after.push(move)
        for reply in list(after.legal_moves):
            after.push(reply)
            mate = after.is_checkmate()
            after.pop()
            if mate:
                return False
        return True

    def test_bot_blocks_the_opponents_mate_in_one(self):
        board = chess.Board(self.SCHOLARS)
        stopping = {m.uci() for m in board.legal_moves if self._stops_mate(board, m)}
        self.assertTrue(stopping)
        self.assertLess(len(stopping), len(list(board.legal_moves)) / 3)     # a real test: most moves lose
        greedy = fighter("chess", ("capture_value", 10, {"safe_only": False}), ("push_pawn", 5, {}))
        careless = fighter("chess", ("safe_move", -10, {}))
        for loadout in (greedy, careless):
            for seed in range(25):
                self.assertIn(choose_in_chess(self.SCHOLARS, loadout, seed)[0], stopping)

    def test_castle_rule_values_and_choice(self):
        fen = "r3k2r/pppppppp/8/8/8/8/PPPPPPPP/R3K2R w KQkq - 0 1"
        adapter, decision = _chess_decision(fen)
        card = registry.catalog("chess")["castle"]
        values = {c.key: card.feature(c, {}) for c in decision.cands}
        self.assertEqual({k for k, v in values.items() if v == 1.0}, {"e1g1", "e1c1"})
        self.assertEqual(sum(values.values()), 2.0)                            # nothing else scores
        lover = fighter("chess", ("castle", 10, {}))
        self.assertIn(choose_in_chess(fen, lover)[0], ("e1g1", "e1c1"))
        _, record = choose_in_chess(fen, lover)
        self.assertEqual(record["fired"]["rule"], "castle")
        hater = fighter("chess", ("castle", -10, {}))
        self.assertTrue(all(choose_in_chess(fen, hater, s)[0] not in ("e1g1", "e1c1") for s in range(15)))

    def test_castle_is_not_offered_when_the_lobby_forbids_it(self):
        _, decision = _chess_decision("r3k2r/8/8/8/8/5q2/8/R3K2R w KQkq - 0 1")   # f1 and d1 are attacked
        card = registry.catalog("chess")["castle"]
        self.assertEqual({c.key for c in decision.cands if card.feature(c, {})}, set())

    def test_promote_pawn_rule_values_and_choice(self):
        fen = "4k3/P7/8/8/8/8/8/4K3 w - - 0 1"
        adapter, decision = _chess_decision(fen)
        card = registry.catalog("chess")["promote_pawn"]
        values = {c.key: card.feature(c, {}) for c in decision.cands}
        self.assertEqual((values["a7a8q"], values["a7a8r"], values["a7a8b"], values["a7a8n"]), (1.0, 0.3, 0.3, 0.3))
        self.assertEqual(values["e1e2"], 0.0)
        lover = fighter("chess", ("promote_pawn", 10, {}))
        key, record = choose_in_chess(fen, lover)
        self.assertEqual((key, record["fired"]["rule"]), ("a7a8q", "promote_pawn"))
        bot = SkillBot(fighter("chess", ("promote_pawn", -10, {})))
        picks = {bot.choose(adapter, decision, 5, random.Random(s))[0].key for s in range(15)}
        self.assertFalse(any(p.startswith("a7") for p in picks))


class BreakthroughVerificationTests(SimpleTestCase):
    """Legal moves equal to the lobby's are tested in test_engine.py (LegalityParityTests)."""

    def test_bot_takes_a_winning_step_even_if_it_dislikes_it(self):
        fen = "8/W7/8/8/8/8/8/B7 w"                    # a7a8 reaches the last row
        hater = fighter("breakthrough", ("advance", -10, {}), ("hold_home_row", 10, {}))
        for seed in range(10):
            key, record = _bt_pick(fen, hater, seed)
            self.assertEqual((key[3], record["fired"]["rule"]), ("8", "win_now"))      # any step onto row 8 wins

    def test_bot_takes_the_last_enemy_piece(self):
        fen = "8/8/8/8/8/8/1B6/W7 w"                   # a1xb2 removes Black's only piece
        key, record = _bt_pick(fen, fighter("breakthrough", ("capture", -10, {})), 1)
        self.assertEqual((key, record["fired"]["rule"]), ("a1b2", "win_now"))

    def test_bot_stops_an_enemy_piece_that_would_reach_the_last_row(self):
        # Black's b2 piece wins next move (b1 is empty). Only capturing it stops that.
        fen = "8/8/8/8/8/8/1B6/W1W5 w"
        careless = [fighter("breakthrough", ("advance", 10, {})),
                    fighter("breakthrough", ("capture", -10, {})),
                    fighter("breakthrough", ("block_opponent", -10, {}), ("rush_runner", 10, {}))]
        for loadout in careless:
            for seed in range(8):
                key, _ = _bt_pick(fen, loadout, seed)
                self.assertIn(key, ("a1b2", "c1b2"), loadout["skills"])

    def _loses_the_piece(self, fen, uci):
        grid, turn = bt._fen_to_grid(fen)
        fr, fc = bt._sq_to_coords(uci[:2])
        tr, tc = bt._sq_to_coords(uci[2:])
        after = [row[:] for row in grid]
        after[tr][tc], after[fr][fc] = after[fr][fc], bt.EMPTY
        answers = bt._legal_moves_for(after, bt._opponent_turn(turn))
        return uci[2:] in {a[2:] for a in answers}       # an enemy move lands on the moved piece

    def test_bot_does_not_walk_a_piece_into_a_free_capture(self):
        fen = "8/8/4B3/8/3W4/8/8/8 w"                   # d4d5 is taken by the e6 piece; c5 and e5 are safe
        _, decision = _bt_decision(fen)
        adapter = registry.adapter_for("breakthrough")
        self.assertIn("d4d5", {c.key for c in decision.cands})
        self.assertTrue(self._loses_the_piece(fen, "d4d5"))
        runner = fighter("breakthrough", ("advance", 10, {}), ("rush_runner", 10, {}))
        for seed in range(20):
            key, _ = _bt_pick(fen, runner, seed)
            self.assertIn(key, ("d4c5", "d4e5"))
            self.assertFalse(self._loses_the_piece(fen, key))

    def test_bot_still_plays_a_legal_move_when_every_move_loses_a_piece(self):
        fen = "8/8/1BBBBB2/8/3W4/8/8/8 w"               # every step of the d4 piece can be captured
        legal = set(bt.legal_moves(fen))
        self.assertTrue(all(self._loses_the_piece(fen, m) for m in legal), legal)
        for loadout in (fighter("breakthrough", ("advance", 10, {})),
                        fighter("breakthrough", ("hold_home_row", 10, {})),
                        fighter("breakthrough", ("stay_protected", -10, {}))):
            for seed in range(6):
                self.assertIn(_bt_pick(fen, loadout, seed)[0], legal)
        adapter, decision = _bt_decision(fen)
        self.assertTrue(adapter.safe(decision.cands))

    def test_hold_home_row_keeps_the_number_of_guards_asked_for(self):
        fen = "8/8/8/8/8/8/3W4/WWWW4 w"                 # 4 guards on the back row, one other piece
        rule = fighter("breakthrough", ("hold_home_row", 10, {"keep": 4}))
        picks = {_bt_pick(fen, rule, s)[0] for s in range(30)}
        self.assertTrue(all(p.startswith("d2") for p in picks), picks)
        loose = fighter("breakthrough", ("hold_home_row", 10, {"keep": 3}))      # 4 guards > 3: rule is off
        self.assertTrue(any(not p.startswith("d2") for p in {_bt_pick(fen, loose, s)[0] for s in range(30)}))


class _TileGameChecks:
    """The checks Israelis and Israelis Hold'em share. Subclasses set ``game``."""
    game = "israelis"
    engine = isr

    def position(self, **kwargs):
        return _isr_position(self.game, **kwargs)

    def test_bot_takes_the_tile_that_bears_off_the_last_checker(self):
        # One checker left on point 4. Tiles 44 and 66 bear it off; 12 and 03 cannot.
        pos = self.position(points={4: 1, 1: -15}, hands=["12", "44", "66", "03"], off=14)
        hater = fighter(self.game, ("bear_off", -10, {}), ("play_big_tiles_first", -10, {}))
        for seed in range(15):
            key, record = _isr_pick(pos, hater, seed)
            self.assertIn(key, ("44", "66"))
            self.assertEqual(record["fired"]["rule"], "win_now")

    def test_bot_takes_the_step_that_bears_off_the_last_checker(self):
        pending = {"tile": "66", "dice": [6], "steps": []}
        pos = self.position(points={4: 1, 1: -15}, hands=["12"], off=14, pending=pending)
        key, record = _isr_pick(pos, fighter(self.game, ("bear_off", -10, {})), 1)
        self.assertEqual((key, record["fired"]["rule"]), ("4/off", "win_now"))

    def test_a_tile_is_only_offered_if_the_lobby_would_accept_it_with_a_checker_on_the_bar(self):
        # White is on the bar and Black holds points 22 to 24: dice 1, 2 and 3 cannot enter, 4 and 5 can.
        pos = self.position(points={10: 14, 24: -3, 23: -3, 22: -3, 1: -6}, hands=["12", "13", "45", "00"], bar=1)
        adapter, decision = pos
        offered = {c.key for c in decision.cands}
        self.assertEqual(offered, {"45"})
        self.assertEqual(offered, set(self.engine.legal_answers(adapter.state)))
        key, _ = _isr_pick(pos, fighter(self.game, ("play_big_tiles_first", -10, {})), 1)
        self.assertEqual(key, "45")

    def test_safety_does_not_leave_lone_checkers_in_easy_reach(self):
        # Black's checkers on point 2 can hit a lone White checker on points 3 to 8 with one die.
        # 8/6 leaves two lone checkers in reach; 20/18 leaves none that Black can hit.
        pending = {"tile": "02", "dice": [2], "steps": []}
        pos = self.position(points={8: 2, 20: 2, 2: -15}, hands=["11"], pending=pending)
        adapter, decision = pos
        offered = {c.key for c in decision.cands}
        self.assertIn("8/6", offered)
        self.assertNotIn("8/6", {c.key for c in adapter.safe(decision.cands)})
        careless = [fighter(self.game, ("run_back_checkers", -10, {})),
                    fighter(self.game, ("avoid_blots", -10, {})),
                    fighter(self.game, ("make_points", -10, {}))]
        for loadout in careless:
            for seed in range(10):
                self.assertEqual(_isr_pick(pos, loadout, seed)[0], "20/18")

    def test_a_step_that_hits_may_take_a_risk(self):
        pending = {"tile": "02", "dice": [2], "steps": []}
        pos = self.position(points={8: 2, 20: 2, 6: -1, 1: -14}, hands=["11"], pending=pending)
        adapter, decision = pos
        hit = next(c for c in decision.cands if c.key == "8/6")
        self.assertTrue(hit.hit)
        self.assertIn("8/6", {c.key for c in adapter.safe(decision.cands)})

    def test_safety_does_not_burn_a_tile_that_cannot_move(self):
        pos = self.position(points={13: 5, 6: 5, 1: -15}, hands=["00", "12", "35"])
        offered = {c.key for c in pos[1].cands}
        self.assertEqual(offered, {"00", "12", "35"})
        for loadout in (fighter(self.game, ("save_doubles", -10, {})),
                        fighter(self.game, ("double_with_purpose", 10, {}))):
            for seed in range(10):
                self.assertIn(_isr_pick(pos, loadout, seed)[0], ("12", "35"))

    def test_bot_still_plays_a_legal_move_when_every_move_is_bad(self):
        # Every step of the 1 leaves two lone checkers in easy reach.
        pending = {"tile": "01", "dice": [1], "steps": []}
        pos = self.position(points={8: 1, 5: 1, 2: -15}, hands=["11"], pending=pending)
        adapter, decision = pos
        legal = set(self.engine.legal_answers(adapter.state))
        self.assertTrue(all(adapter.safe([c])[0].exposed >= 2 for c in decision.cands if c.key in legal))
        self.assertTrue(adapter.safe(decision.cands))
        for loadout in (fighter(self.game, ("avoid_blots", 10, {})), fighter(self.game, ("make_points", -10, {}))):
            for seed in range(6):
                self.assertIn(_isr_pick(pos, loadout, seed)[0], legal)
        # and a hand where no tile can move at all
        stuck = self.position(points={4: 1, 24: -15}, hands=["00"], off=14)
        self.assertEqual(_isr_pick(stuck, fighter(self.game, ("save_doubles", 10, {})), 1)[0], "00")


    def test_rare_rules_bear_off_run_back_checkers_and_risk_when_behind(self):
        cards = registry.catalog(self.game)
        home = self.position(points={5: 2, 3: 1, 20: 0, 1: -15}, hands=["11"],
                             pending={"tile": "03", "dice": [3], "steps": []})
        values = {c.key: cards["bear_off"].feature(c, {}) for c in home[1].cands}
        self.assertEqual(values["3/off"], 1.0)
        self.assertEqual(values["5/2"], 0.0)
        back = self.position(points={24: 2, 6: 2, 1: -15}, hands=["11"],
                             pending={"tile": "01", "dice": [1], "steps": []})
        values = {c.key: cards["run_back_checkers"].feature(c, {}) for c in back[1].cands}
        self.assertEqual((values["24/23"], values["6/5"]), (1.0, 0.0))
        for black_point, expected in ((20, 0.5), (2, 0.0)):       # Black close to home: I am behind
            risk = self.position(points={24: 1, 12: 2, black_point: -2}, hands=["11"],
                                 pending={"tile": "01", "dice": [1], "steps": []})
            by_key = {c.key: cards["risk_when_behind"].feature(c, {}) for c in risk[1].cands}
            self.assertEqual(by_key["12/11"], expected, black_point)


    def test_safety_stands_down_when_far_behind_so_risk_taking_skills_can_act(self):
        pending = {"tile": "02", "dice": [2], "steps": []}
        # White has 345-ish pips to Black's few: White is far behind. 8/6 leaves lone checkers in reach.
        pos = self.position(points={8: 2, 20: 2, 2: -2}, hands=["11"], pending=pending)
        adapter, decision = pos
        self.assertIn("8/6", {c.key for c in adapter.safe(decision.cands)})
        risky = fighter(self.game, ("run_back_checkers", -10, {}))
        self.assertEqual(_isr_pick(pos, risky, 1)[0], "8/6")


class IsraelisVerificationTests(_TileGameChecks, SimpleTestCase):
    """Candidates equal to the lobby's legal answers during whole matches: test_engine.py
    (LegalityParityTests). Blocking an opponent's win: there is nothing to block in Israelis (a
    bear-off cannot be stopped by a move, except by hitting a lone checker, which hit_opponent rewards)."""


class HoldemTileRulesTests(_TileGameChecks, SimpleTestCase):
    """The same tile-play checks on Hold'em positions. Hold'em has no betting or bluffing: the rules
    are only about which tile to play and where to move. Blocking a win: nothing to block (see Israelis)."""
    game = "israelis_holdem"
    engine = holdem

    def test_the_bot_is_given_exactly_the_allowed_information(self):
        pos = self.position(points={13: 5, 6: 5, 1: -15}, hands=["12", "35"])
        adapter, _ = pos
        adapter.state["hands"]["b"] = ["06", "44", "55"]
        seen = adapter.observe("w")
        self.assertEqual(set(seen), {"points", "bar", "off", "hands", "pending", "phase", "turn", "result",
                                     "played", "turns", "hand_counts"})
        self.assertEqual(seen["hands"], {"w": ["12", "35"], "b": []})        # own tiles only
        self.assertEqual(seen["hand_counts"], {"w": 2, "b": 3})              # the opponent's tile count
        self.assertNotIn("06", json.dumps(seen))
        self.assertNotIn("55", json.dumps(seen))
        for secret in ("seed", "pool", "locks", "draft_log"):
            self.assertNotIn(secret, seen)