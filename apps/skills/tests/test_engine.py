import itertools
import random

import chess
from django.test import SimpleTestCase

from apps.games import breakthrough_engine as bt
from apps.games import chess_engine as lobby_chess
from apps.games import israelis_engine as isr
from apps.skills import presets, registry
from apps.skills.engine import MatchTimeout, SkillBot, play_match
from apps.skills.games import chess as chess_game
from apps.skills.games.breakthrough import BreakthroughAdapter
from apps.skills.validation import validate_loadout


def fighter(game, *skills, name="Test Bot"):
    return validate_loadout({"format_version": 1, "game": game, "name": name,
                             "skills": [{"rule": r, "weight": w, **opts} for r, w, opts in skills]})


def choose_in_chess(fen, loadout, seed=1):
    adapter = registry.adapter_for("chess")
    adapter.start(random.Random(1))
    adapter.board = chess.Board(fen)
    adapter.seen = {adapter._key(adapter.board): 1}
    decision = adapter.advance(random.Random(1), 200)
    chosen, record = SkillBot(loadout).choose(adapter, decision, 5, random.Random(seed))
    return chosen.key, record


class DeterminismTests(SimpleTestCase):
    def test_same_seed_same_match_and_other_seeds_differ(self):
        for game in registry.GAMES:
            a, b = presets.ready_fighters(game)[0], presets.sparring_bot(game)
            first = play_match(game, [a, b], seed="s1")
            again = play_match(game, [a, b], seed="s1")
            self.assertEqual(first.moves, again.moves, game)
            self.assertEqual(first.decisions, again.decisions, game)
            others = {tuple(play_match(game, [a, b], seed=f"s{i}").moves) for i in range(2, 6)}
            self.assertGreater(len(others | {tuple(first.moves)}), 1, f"{game}: seeds never change the match")

    def test_ties_are_broken_with_the_seed(self):
        no_skill = fighter("chess", ("castle", 0, {}))
        picks = {choose_in_chess(chess.STARTING_FEN, no_skill, seed=s)[0] for s in range(30)}
        self.assertGreater(len(picks), 3)

    def test_match_timeout_is_enforced(self):
        a, b = presets.ready_fighters("chess")[0], presets.sparring_bot("chess")
        with self.assertRaises(MatchTimeout):
            play_match("chess", [a, b], seed=1, timeout=0)

    def test_limit_stops_the_match_as_a_draw(self):
        a, b = presets.ready_fighters("chess")[0], presets.sparring_bot("chess")
        result = play_match("chess", [a, b], seed=1, limit=10)
        self.assertEqual((result.reason, result.winner, result.length), ("move_limit", None, 10))

    def test_limits_come_from_settings(self):
        from django.test import override_settings
        from apps.skills import conf
        self.assertEqual(conf.move_limit("chess"), 200)
        self.assertEqual(conf.move_limit("breakthrough"), 150)
        self.assertEqual((conf.move_limit("israelis"), conf.move_limit("israelis_holdem")), (100, 100))
        with override_settings(SKILLS_MOVE_LIMITS={"chess": 7}):
            self.assertEqual(conf.move_limit("chess"), 7)
            result = play_match("chess", [presets.ready_fighters("chess")[0], presets.sparring_bot("chess")], seed=1)
            self.assertEqual((result.reason, result.length), ("move_limit", 7))


class LegalityParityTests(SimpleTestCase):
    """The skill bot offers exactly the moves the lobby's own engines accept, and no others."""

    def test_chess_candidates_equal_the_lobby_engines_legal_moves(self):
        checked = []

        def observe(adapter, step, turn, chosen):
            board = adapter.board
            offered = {c.key for c in step.cands}
            every_uci = set()
            for frm, to in itertools.product(chess.SQUARES, chess.SQUARES):
                for promo in ("", "q", "r", "b", "n"):
                    uci = chess.square_name(frm) + chess.square_name(to) + promo
                    if lobby_chess.is_legal_move(board, uci):
                        every_uci.add(uci)
            self.assertLessEqual(offered, every_uci, board.fen())            # nothing the lobby would refuse
            for extra in every_uci - offered:                                # python-chess also accepts
                move = chess.Move.from_uci(extra)                           # "king takes rook" for castling
                self.assertTrue(board.is_castling(move), (extra, board.fen()))
                self.assertIn(board.uci(move), offered)
            self.assertTrue(lobby_chess.is_legal_move(board, chosen.key))
            checked.append(1)

        a, b = presets.ready_fighters("chess")[0], presets.sparring_bot("chess")
        play_match("chess", [a, b], seed=3, limit=24, observer=observe)
        self.assertEqual(len(checked), 24)

    def test_chess_candidates_match_the_lobby_in_special_positions(self):
        """Castling, en passant, promotion, check and a pinned piece: the offered moves are exactly
        the ones the lobby's is_legal_move accepts (apart from its alias for castling)."""
        fens = [
            "r3k2r/pppppppp/8/8/8/8/PPPPPPPP/R3K2R w KQkq - 0 1",           # both castles
            "4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1",                            # en passant
            "4k3/P7/8/8/8/8/8/4K3 w - - 0 1",                               # promotion
            "4k3/8/8/8/8/8/4r3/4K2R w - - 0 1",                             # in check, must answer
            "4k3/4r3/8/8/8/8/4B3/4K3 w - - 0 1",                            # bishop is pinned
            "r3k2r/8/8/8/8/5q2/8/R3K2R w KQkq - 0 1",                       # cannot castle through check
        ]
        for fen in fens:
            adapter = registry.adapter_for("chess")
            adapter.start(random.Random(1))
            adapter.board = chess.Board(fen)
            offered = {c.key for c in adapter.advance(random.Random(1), 200).cands}
            accepted = set()
            for frm, to in itertools.product(chess.SQUARES, chess.SQUARES):
                for promo in ("", "q", "r", "b", "n"):
                    uci = chess.square_name(frm) + chess.square_name(to) + promo
                    if lobby_chess.is_legal_move(adapter.board, uci):
                        accepted.add(uci)
            self.assertLessEqual(offered, accepted, fen)
            for extra in accepted - offered:
                self.assertTrue(adapter.board.is_castling(chess.Move.from_uci(extra)), (extra, fen))

    def test_an_illegal_move_is_refused_before_it_is_played(self):
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        decision = adapter.advance(random.Random(1), 200)
        bad = chess_game.ChessCand(decision.cands[0].ctx, chess.Move.from_uci("e2e5"))
        with self.assertRaises(RuntimeError):
            adapter.apply(bad, random.Random(1))
        self.assertEqual(adapter.public, [])

    def test_chess_game_ending_uses_the_lobby_rules(self):
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        adapter.board = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")     # Black is stalemated
        out = adapter.advance(random.Random(1), 200)
        self.assertEqual((out.reason, out.winner), (lobby_chess.get_game_outcome(adapter.board), None))
        adapter.board = chess.Board("R5k1/5ppp/8/8/8/8/8/6K1 b - - 0 1")    # Black is mated
        out = adapter.advance(random.Random(1), 200)
        self.assertEqual((out.reason, out.winner), ("checkmate", 0))

    def test_breakthrough_candidates_equal_the_lobby_engines_legal_moves(self):
        checked = []

        def observe(adapter, step, turn, chosen):
            fen = adapter.table.current_fen
            self.assertEqual({c.key for c in step.cands}, set(bt.legal_moves(fen)))
            self.assertTrue(bt.is_legal_move(fen, chosen.key))
            checked.append(1)

        a, b = presets.ready_fighters("breakthrough")[1], presets.sparring_bot("breakthrough")
        result = play_match("breakthrough", [a, b], seed=4, observer=observe)
        self.assertGreater(len(checked), 10)
        self.assertIn(result.reason, ("breakthrough", "elimination", "no_moves"))

    def test_israelis_candidates_equal_the_engines_legal_answers(self):
        for game, module_name in (("israelis", "israelis_engine"), ("israelis_holdem", "israelis_holdem_engine")):
            checked = []

            def observe(adapter, step, turn, chosen, checked=checked):
                self.assertEqual({c.key for c in step.cands}, set(isr.legal_answers(adapter.state)))
                self.assertEqual(adapter.state["turn"], step.cands[0].ctx.color)
                checked.append(1)

            a, b = presets.ready_fighters(game)[2], presets.sparring_bot(game)
            result = play_match(game, [a, b], seed=5, observer=observe)
            self.assertGreater(len(checked), 100, game)
            self.assertIn(result.reason, ("bear_off", "no_progress", "round_cap"), game)

    def test_every_match_ends_with_a_known_reason_and_a_replayable_move_list(self):
        for game in registry.GAMES:
            result = play_match(game, [presets.ready_fighters(game)[0], presets.sparring_bot(game)], seed=9)
            self.assertTrue(result.moves)
            self.assertEqual(len(result.decisions), result.turns)


class BotBehaviourTests(SimpleTestCase):
    def test_immediate_win_is_always_taken(self):
        # White to move: Ra8 is mate. The fighter hates giving check and loves captures.
        loadout = fighter("chess", ("give_check", -10, {}), ("capture_value", 10, {}))
        key, record = choose_in_chess("6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1", loadout)
        self.assertEqual(key, "a1a8")
        self.assertEqual(record["fired"]["rule"], "win_now")

    def test_breakthrough_takes_the_winning_step(self):
        adapter = BreakthroughAdapter()
        adapter.start(random.Random(1))
        adapter.table.current_fen = "8/W7/8/8/8/8/8/B7 w"       # a white piece one step from the far row
        decision = adapter.advance(random.Random(1), 150)
        chosen, _ = SkillBot(fighter("breakthrough", ("hold_home_row", 10, {}))).choose(
            adapter, decision, 1, random.Random(1))
        self.assertTrue(chosen.key.endswith("8"))

    def test_safety_check_does_not_give_the_queen_away(self):
        # Qxd5 wins a pawn that is defended by the e6 pawn: the queen would be lost.
        fen = "4k3/8/4p3/3p4/8/8/8/3QK3 w - - 0 1"
        greedy = fighter("chess", ("capture_value", 10, {"safe_only": False}))
        for seed in range(10):
            self.assertNotEqual(choose_in_chess(fen, greedy, seed)[0], "d1d5")

    def test_mate_in_one_beats_a_tempting_capture(self):
        # Ra8 is mate. Nxc3 wins a free queen, and this fighter wants captures badly.
        loadout = fighter("chess", ("capture_value", 10, {"safe_only": False}), ("safe_move", 10, {}))
        fen = "6k1/5ppp/2p5/8/8/2q5/5PPP/RN4K1 w - - 0 1"
        for seed in range(10):
            key, record = choose_in_chess(fen, loadout, seed)
            self.assertEqual((key, record["fired"]["rule"]), ("a1a8", "win_now"))
        board = chess.Board(fen)
        self.assertTrue(board.is_capture(chess.Move.from_uci("b1c3")))   # the temptation really exists

    def test_unsafe_capture_is_offered_but_filtered_out_by_the_safety_check(self):
        fen = "4k3/8/4p3/3p4/8/8/8/3QK3 w - - 0 1"       # Qxd5 loses the queen to exd5
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        adapter.board = chess.Board(fen)
        adapter.seen = {adapter._key(adapter.board): 1}
        cands = adapter.advance(random.Random(1), 200).cands
        self.assertIn("d1d5", {c.key for c in cands})
        self.assertNotIn("d1d5", {c.key for c in adapter.safe(cands)})

    def test_safety_check_saves_a_piece_that_is_attacked(self):
        # The knight on e4 is attacked by a pawn and nothing else is going on.
        fen = "4k3/8/8/3p4/4N3/8/8/4K3 w - - 0 1"
        lazy = fighter("chess", ("push_pawn", 5, {}))
        picks = {choose_in_chess(fen, lazy, seed)[0] for seed in range(10)}
        self.assertFalse(any(p.startswith("e1") for p in picks))   # moving the king is not a rescue
        # every chosen move either moves the knight off the attacked square or captures the pawn
        self.assertTrue(all(p.startswith("e4") for p in picks), picks)

    def test_breakthrough_safety_stops_an_enemy_runner(self):
        adapter = BreakthroughAdapter()
        adapter.start(random.Random(1))
        # Black has a piece on its 7th row, about to reach rank 1. White can capture it.
        adapter.table.current_fen = "8/8/8/8/8/8/1B6/W1W5 w"
        decision = adapter.advance(random.Random(1), 150)
        bot = SkillBot(fighter("breakthrough", ("advance", 10, {})))
        chosen, _ = bot.choose(adapter, decision, 1, random.Random(1))
        self.assertEqual(chosen.key, "a1b2" if "a1b2" in {c.key for c in decision.cands} else "c1b2")

    def test_skill_window_turns_are_respected(self):
        loadout = fighter("chess", ("castle", 10, {"until_turn": 3}))
        bot = SkillBot(loadout)
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        adapter.board = chess.Board("r3k2r/pppppppp/8/8/8/8/PPPPPPPP/R3K2R w KQkq - 0 1")
        decision = adapter.advance(random.Random(1), 200)
        early, _ = bot.choose(adapter, decision, 3, random.Random(1))
        late_picks = {bot.choose(adapter, decision, 4, random.Random(s))[0].key for s in range(30)}
        self.assertIn(early.key, ("e1g1", "e1c1"))
        self.assertGreater(len(late_picks), 1)        # window over: castling is no longer preferred

    def test_the_worked_example_capture_value(self):
        """capture_value: 0 for non-captures, value / 9 for captures, 0 for a losing safe_only capture."""
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        # White queen d1 can take a queen on d8 (value 9, safe) and a defended pawn on a7.
        adapter.board = chess.Board("3qk3/p7/8/8/8/8/8/3QK3 w - - 0 1")
        decision = adapter.advance(random.Random(1), 200)
        cards = registry.catalog("chess")["capture_value"]
        by_key = {c.key: c for c in decision.cands}
        self.assertEqual(cards.feature(by_key["d1d8"], {"safe_only": True}), 1.0)       # queen: 9 / 9
        self.assertEqual(cards.feature(by_key["d1d2"], {"safe_only": True}), 0.0)       # not a capture
        # Qxa7 is safe here; put a defender behind the pawn so the exchange loses the queen:
        adapter.board = chess.Board("4k3/p7/1b6/8/8/8/8/Q3K3 w - - 0 1")
        decision = adapter.advance(random.Random(1), 200)
        by_key = {c.key: c for c in decision.cands}
        self.assertEqual(cards.feature(by_key["a1a7"], {"safe_only": True}), 0.0)       # taken back, loses material
        self.assertAlmostEqual(cards.feature(by_key["a1a7"], {"safe_only": False}), 1 / 9)

    def test_fired_skill_is_the_biggest_absolute_contribution(self):
        loadout = fighter("chess", ("capture_value", 5, {}), ("safe_move", -3, {}), ("give_check", 1, {}))
        key, record = choose_in_chess("3qk3/8/8/8/8/8/8/3QK3 w - - 0 1", loadout)
        self.assertEqual(key, "d1d8")
        self.assertEqual(record["fired"], {"rule": "capture_value", "value": 5.0})
        self.assertIn("contrib", record)

    def test_a_negative_weight_means_avoid(self):
        loadout = fighter("chess", ("capture_value", -10, {"safe_only": False}))
        key, record = choose_in_chess("3qk3/8/8/8/8/8/8/3QK3 w - - 0 1", loadout)
        self.assertNotEqual(key, "d1d8")


def material_diff(board, side):
    values = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
    return sum((1 if p.color == side else -1) * values[p.piece_type] for p in board.piece_map().values())


def material_after_exchange(board, move):
    """Independent of the bot: my move, the opponent's best reply, my best answer; material change for me."""
    side, base = board.turn, material_diff(board, board.turn)
    after = board.copy()
    after.push(move)
    if after.is_checkmate():
        return 99
    worst = None
    for reply in list(after.legal_moves):
        after.push(reply)
        answers = []
        for answer in list(after.legal_moves):
            after.push(answer)
            answers.append(material_diff(after, side) - base)
            after.pop()
        after.pop()
        outcome = max(answers) if answers else None
        if outcome is not None:
            worst = outcome if worst is None else min(worst, outcome)
    return 0 if worst is None else worst


class EveryMoveLosesTests(SimpleTestCase):
    # A pawn on d5 attacks the white rook (c4) and knight (e4) at once and cannot be taken.
    FEN = "8/8/4p2k/3p4/2R1N3/8/8/4K3 w - - 0 1"

    def test_the_position_really_loses_material_whatever_white_plays(self):
        board = chess.Board(self.FEN)
        self.assertTrue(all(material_after_exchange(board, m) < 0 for m in board.legal_moves))

    def test_bot_still_plays_a_legal_move_that_loses_the_least(self):
        board = chess.Board(self.FEN)
        losses = {m.uci(): material_after_exchange(board, m) for m in board.legal_moves}
        least = max(losses.values())
        fighters = [
            fighter("chess", ("capture_value", 10, {"safe_only": False})),
            fighter("chess", ("safe_move", -10, {})),            # likes unsafe squares
            fighter("chess", ("push_pawn", 5, {}), ("give_check", 5, {})),
        ]
        for loadout in fighters:
            for seed in range(10):
                key, _ = choose_in_chess(self.FEN, loadout, seed)
                self.assertTrue(lobby_chess.is_legal_move(board, key), key)
                self.assertEqual(losses[key], least, (key, losses))

    def test_the_safety_check_never_empties_the_list(self):
        adapter = registry.adapter_for("chess")
        adapter.start(random.Random(1))
        adapter.board = chess.Board(self.FEN)
        adapter.seen = {adapter._key(adapter.board): 1}
        cands = adapter.advance(random.Random(1), 200).cands
        self.assertTrue(adapter.safe(cands))


class EveryRuleRunsTests(SimpleTestCase):
    def test_every_rule_of_every_game_plays_a_full_match_and_stays_in_range(self):
        for game in registry.GAMES:
            sparring = presets.sparring_bot(game)
            for rule, card in registry.catalog(game).items():
                for weight in (6, -6):
                    f = fighter(game, (rule, weight, {}))
                    result = play_match(game, [f, sparring], seed=f"{rule}{weight}", limit=40)
                    self.assertTrue(result.moves, (game, rule))
                    for d in result.decisions:
                        for value in d["contrib"].values():
                            self.assertLessEqual(abs(value), 6.0 + 1e-9, (game, rule))
