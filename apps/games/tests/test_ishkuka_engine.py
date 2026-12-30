"""Rules of apps.games.ishkuka_engine (Ishkuka.lud plus the site's promotion and draw rules)."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from apps.games import ishkuka_engine as E


def _state(pieces, turn="w", **kwargs):
    return E.make_state(pieces, turn, **kwargs)


def _moves(state):
    return set(E.legal_moves(state))


def _from(state, square):
    """Destinations (with any promotion suffix) of the legal moves that start on ``square``."""
    return {m[len(square):] for m in _moves(state) if m.startswith(square) and "=" not in m[:len(square) + 1]}


def _play(case, state, *moves):
    for move in moves:
        ok, error = E.apply_move(state, move)
        case.assertTrue(ok, f"{move}: {error}")
    return state


# Queens parked where they do not interfere.
QUEENS = {"h1": "wQ", "j10": "bQ"}


class SetupTests(SimpleTestCase):
    def test_starting_position(self):
        state = E.new_state()
        pieces = E.client_view(state)["pieces"]
        self.assertEqual(len(pieces), 48)
        for f, piece in zip("abcdefghijkl", "R.B.OKJQ.B.R"):
            if piece != ".":
                self.assertEqual((pieces[f"{f}1"], pieces[f"{f}12"]), ("w" + piece, "b" + piece))
        for f, piece in zip("abcdefghijkl", ".N.S....S.N."):
            if piece != ".":
                self.assertEqual((pieces[f"{f}3"], pieces[f"{f}10"]), ("w" + piece, "b" + piece))
        for square in ("b1", "d1", "i1", "k1", "b12", "d12", "i12", "k12"):
            self.assertNotIn(square, pieces)
        for square in ("a2", "b2", "c2", "d2", "i2", "j2", "k2", "l2", "e4", "f4", "g4", "h4"):
            self.assertEqual(pieces[square], "wP")
        for square in ("a11", "c11", "d11", "i11", "l11", "e9", "h9"):
            self.assertEqual(pieces[square], "bP")
        for square in ("d4", "i4"):
            self.assertNotIn(square, pieces)
        self.assertEqual(state["turn"], "w")

    def test_first_pawn_moves_from_second_and_fourth_rank(self):
        state = E.new_state()
        self.assertEqual(_from(state, "a2"), {"a3", "a4", "a5", "a6"})
        self.assertEqual(_from(state, "e4"), {"e5", "e6", "e3"})
        _play(self, state, "a2a6")
        self.assertEqual(_from(state, "a11"), {"a10", "a9", "a8", "a7"})

    def test_pawn_jump_needs_an_empty_path_and_an_unmoved_pawn(self):
        state = _state({**QUEENS, "a2": "wP", "a5": "bN"}, unmoved=["a2"])
        self.assertEqual(_from(state, "a2"), {"a3", "a4", "a1"})
        state = _state({**QUEENS, "a2": "wP"})
        self.assertEqual(_from(state, "a2"), {"a3", "a1"})


class PieceTests(SimpleTestCase):
    def _targets(self, piece, extra=None):
        return _from(_state({"a1": "wQ", "l12": "bQ", "f6": "w" + piece, **(extra or {})}), "f6")

    def test_one_step_pieces(self):
        ring = {"e5", "e6", "e7", "f5", "f7", "g5", "g6", "g7"}
        self.assertEqual(self._targets("O"), ring)
        state = _state({"f6": "wQ", "l12": "bQ"})
        self.assertEqual(_from(state, "f6"), ring)

    def test_king_rook_bishop_knight(self):
        king = self._targets("K")
        self.assertTrue({"f12", "a6", "l6", "c3", "k11"} <= king)
        rook = self._targets("R")
        self.assertIn("f12", rook)
        self.assertNotIn("g7", rook)
        bishop = self._targets("B")
        self.assertIn("k11", bishop)
        self.assertNotIn("f7", bishop)
        self.assertEqual(self._targets("N"), {"g8", "h7", "h5", "g4", "e4", "d5", "d7", "e8"})

    def test_spy_slides_up_to_three_or_leaps(self):
        spy = self._targets("S")
        self.assertTrue({"f9", "i9", "c6", "g8", "e4"} <= spy)
        self.assertNotIn("f10", spy)
        blocked = self._targets("S", {"f7": "wP"})
        self.assertFalse({"f7", "f8", "f9"} & blocked)
        self.assertIn("e8", blocked)  # a leap ignores what is in between

    def test_pawn_steps_back_and_captures_only_forward_diagonally(self):
        state = _state({**QUEENS, "f6": "wP", "f7": "bN", "g7": "bN", "e5": "bN"})
        self.assertEqual(_from(state, "f6"), {"g7", "f5"})

    def test_reaching_the_last_rank_forces_a_promotion_choice(self):
        state = _state({**QUEENS, "a11": "wP"})
        self.assertEqual({m for m in _moves(state) if m.startswith("a11a12")},
                         {f"a11a12={t}" for t in "KRBNSJ"})
        black = _state({**QUEENS, "a2": "bP"}, turn="b")
        self.assertIn("a2a1=S", _moves(black))


class JokerTests(SimpleTestCase):
    BASE = {"a1": "wQ", "l12": "bQ", "f6": "wJ"}

    def test_one_step_before_any_move(self):
        self.assertEqual(_from(_state(self.BASE), "f6"), {"e5", "e6", "e7", "f5", "f7", "g5", "g6", "g7"})

    def test_copies_the_last_moved_piece(self):
        targets = _from(_state({**self.BASE, "h8": "bR"}, last="h8"), "f6")
        self.assertIn("f11", targets)
        self.assertNotIn("g7", targets)

    def test_as_a_pawn_it_only_goes_forward(self):
        state = _state({**self.BASE, "g7": "bN", "g5": "bN", "h9": "bP"}, last="h9", unmoved=["f6"])
        self.assertEqual(_from(state, "f6"), {"f7", "g7"})

    def test_as_a_pawn_it_never_promotes(self):
        state = _state({"a1": "wQ", "l10": "bQ", "f11": "wJ", "h9": "bP"}, last="h9")
        self.assertEqual({m for m in _moves(state) if m.startswith("f11")}, {"f11f12"})

    def test_cannot_move_after_queen_oracle_or_joker(self):
        for piece in "QOJ":
            state = _state({**self.BASE, "h8": "b" + piece}, last="h8")
            self.assertEqual(_from(state, "f6"), set(), piece)

    def test_copies_the_new_type_after_a_promotion(self):
        state = _state({**QUEENS, "a11": "wP", "f6": "bJ"})
        _play(self, state, "a11a12=R")
        self.assertIn("f2", _from(state, "f6"))
        self.assertNotIn("g7", _from(state, "f6"))

    def test_copies_the_new_type_after_a_transform(self):
        state = _state({**QUEENS, "e3": "wO", "f6": "bJ"})
        _play(self, state, "e3=B")
        self.assertIn("h8", _from(state, "f6"))
        self.assertNotIn("f7", _from(state, "f6"))

    def test_a_move_that_arms_an_enemy_joker_is_illegal(self):
        state = _state({"a1": "wQ", "l12": "bQ", "a10": "bJ", "f5": "wR", "d2": "wN"})
        # A rook move lets the Joker hit a1 like a rook, unless the rook lands in the way.
        self.assertEqual(_from(state, "f5"), {"a5"})
        self.assertTrue(_from(state, "d2"))

    def test_check_from_a_joker_is_escaped_by_changing_what_it_copies(self):
        state = _state({"a1": "wQ", "l12": "bQ", "a10": "bJ", "k7": "bR", "d5": "wN"}, last="k7")
        self.assertTrue(E.queen_attacked(state))
        self.assertIn("d5e7", _moves(state))


class CastlingTests(SimpleTestCase):
    def _queen(self, extra=None, unmoved=("h1", "l1"), **kwargs):
        return _state({"h1": "wQ", "l1": "wR", "c10": "bQ", **(extra or {})}, unmoved=unmoved, **kwargs)

    def test_queen_castles_h_to_k(self):
        state = self._queen()
        _play(self, state, "h1k1")
        pieces = E.client_view(state)["pieces"]
        self.assertEqual((pieces.get("k1"), pieces.get("i1"), pieces.get("l1")), ("wQ", "wR", None))
        self.assertEqual(state["unmoved"], [])

    def test_queen_castle_needs_unmoved_pieces_empty_and_safe_squares(self):
        self.assertNotIn("h1k1", _moves(self._queen(unmoved=("h1",))))
        self.assertNotIn("h1k1", _moves(self._queen(unmoved=("l1",))))
        self.assertNotIn("h1k1", _moves(self._queen({"j1": "wN"})))
        for file in "hijk":
            self.assertNotIn("h1k1", _moves(self._queen({f"{file}8": "bR"})), file)
        self.assertIn("h1k1", _moves(self._queen({"l8": "bR"})))  # the rook may be attacked

    def test_an_empty_castling_square_counts_as_occupied(self):
        self.assertNotIn("h1k1", _moves(self._queen({"j2": "bP"})))  # diagonal attack on i1

    def test_jokers_count_on_the_way_but_not_on_the_destination(self):
        rook_moved_last = {"b7": "bR"}
        self.assertNotIn("h1k1", _moves(self._queen({**rook_moved_last, "i8": "bJ"}, last="b7")))
        self.assertIn("h1k1", _moves(self._queen({**rook_moved_last, "k8": "bJ"}, last="b7")))

    def test_oracle_castles_e_to_b(self):
        pieces = {"e1": "wO", "a1": "wR", "h3": "wQ", "c10": "bQ"}
        state = _state(pieces, unmoved=["e1", "a1"])
        for file in "edcb":
            self.assertNotIn("e1b1", _moves(_state({**pieces, f"{file}8": "bR"}, unmoved=["e1", "a1"])), file)
        _play(self, state, "e1b1")
        view = E.client_view(state)["pieces"]
        self.assertEqual((view.get("b1"), view.get("d1"), view.get("a1")), ("wO", "wR", None))

    def test_black_castles_both_ways(self):
        state = _state({"h12": "bQ", "l12": "bR", "e12": "bO", "a12": "bR", "h3": "wQ"}, turn="b",
                       unmoved=["h12", "l12", "e12", "a12"])
        self.assertTrue({"h12k12", "e12b12"} <= _moves(state))


class TransformTests(SimpleTestCase):
    def test_seven_choices_while_not_attacked(self):
        state = _state({**QUEENS, "e5": "wO"})
        self.assertEqual({m for m in _moves(state) if m.startswith("e5=")}, {f"e5={t}" for t in "KRBNSJP"})

    def test_not_allowed_while_attacked(self):
        state = _state({**QUEENS, "e5": "wO", "e9": "bR"}, last="e9")
        self.assertFalse([m for m in _moves(state) if m.startswith("e5=")])

    def test_only_into_types_captured_from_its_own_side(self):
        def choices(state):
            return {m[3:] for m in _moves(state) if m.startswith("e1=")}

        start = E.new_state()
        self.assertEqual(choices(start), set())
        enemy_lost = E.make_state({"e1": "wO", "h1": "wQ", "j10": "bQ"}, captured={"w": "", "b": "N"})
        self.assertEqual(choices(enemy_lost), set())  # only an enemy piece was taken
        self.assertEqual(choices({**start, "captured": {"w": "P", "b": ""}}), {"P"})
        self.assertEqual(choices({**start, "captured": {"w": "PN", "b": "R"}}), {"P", "N"})

    def test_captures_are_recorded_and_promotions_do_not_count(self):
        state = _state({**QUEENS, "e1": "wO", "a5": "wR", "a8": "bP", "d9": "bN"}, captured={"w": "", "b": ""})
        _play(self, state, "a5a8")
        self.assertEqual(state["captured"], {"w": "", "b": "P"})
        _play(self, state, "d9b8")  # Black lost a pawn, not White
        self.assertEqual({m for m in _moves(state) if m.startswith("e1=")}, set())
        state = E.loads(E.dumps(state))
        self.assertEqual(state["captured"], {"w": "", "b": "P"})

    def test_a_game_saved_without_captures_works_them_out_from_the_board(self):
        state = E.new_state()
        board = list(state["board"])
        board[E.square_index("a2")] = E.EMPTY
        del state["captured"]
        loaded = E.loads(E.dumps({**state, "board": "".join(board)}))
        self.assertEqual(loaded["captured"], {"w": "P", "b": ""})

    def test_pawn_made_on_the_last_rank_is_not_promoted_and_can_only_step_back(self):
        state = _state({"h1": "wQ", "j10": "bQ", "c12": "wO"})
        _play(self, state, "c12=P", "j10j9")
        self.assertEqual(E.client_view(state)["pieces"]["c12"], "wP")
        self.assertEqual({m for m in _moves(state) if m.startswith("c12")}, {"c12c11"})
        _play(self, state, "c12c11", "j9j10")
        self.assertIn("c11c12=R", _moves(state))

    def test_capturing_back_onto_the_last_rank_promotes(self):
        state = _state({**QUEENS, "c11": "wP", "d12": "bN"})
        self.assertIn("c11d12=B", _moves(state))

    def test_a_transformed_pawn_has_no_long_first_move(self):
        state = _state({**QUEENS, "b2": "wO"}, unmoved=["b2"])
        _play(self, state, "b2=P", "j10j9")
        self.assertEqual(_from(state, "b2"), {"b3", "b1"})


class OracleLossTests(SimpleTestCase):
    TRAP = {"a1": "wO", "a8": "bR", "b8": "bR", "h1": "wQ", "l12": "bQ", "k11": "wN"}

    def test_move_something_else_and_the_oracle_leaves_the_board(self):
        state = _state(self.TRAP, last="a8")
        view = E.client_view(state)
        self.assertTrue(view["oracle_lost"])
        self.assertFalse([m for m in view["moves"] if m.startswith("a1")])
        _play(self, state, "k11i10")
        self.assertNotIn("a1", E.client_view(state)["pieces"])

    def test_a_rescue_keeps_the_oracle(self):
        state = _state({**self.TRAP, "f4": "wR"}, last="a8")
        self.assertFalse(E.client_view(state)["oracle_lost"])
        self.assertNotIn("k11i10", _moves(state))  # it would leave the Oracle attacked

    def test_queen_safety_is_checked_after_the_removal(self):
        # Removing the Oracle would open rank 1 to the Queen, and nothing else can help: a draw.
        state = _state({"a1": "wQ", "b1": "wO", "l1": "bR", "h2": "bR", "l12": "bQ"}, last="l1")
        self.assertEqual(_moves(state), set())
        self.assertFalse(E.queen_attacked(state))


class PromotionSafetyTests(SimpleTestCase):
    def test_only_choices_that_keep_the_queen_safe_are_offered(self):
        state = _state({"a1": "wQ", "l10": "bQ", "a8": "bJ", "e11": "wP"})
        offered = {m[-1] for m in _moves(state) if m.startswith("e11e12")}
        self.assertEqual(offered, set("BNSJ"))  # a Joker copying a Rook or King would hit a1

    def test_only_choices_that_keep_the_oracle_safe_are_offered(self):
        state = _state({"l1": "wQ", "j10": "bQ", "a1": "wO", "a8": "bJ", "e11": "wP"})
        offered = {m[-1] for m in _moves(state) if m.startswith("e11e12")}
        self.assertEqual(offered, set("BNSJ"))

    def test_pawn_move_with_no_safe_choice_is_illegal(self):
        # A Joker promotion freezes every enemy Joker, so with all six choices one is always safe.
        # Narrow the choices to reach the case.
        state = _state({"a1": "wQ", "l10": "bQ", "a8": "bJ", "e11": "wP"})
        with mock.patch.object(E, "PROMOTION_TYPES", "KR"):
            self.assertFalse([m for m in _moves(state) if m.startswith("e11e12")])


class EnPassantTests(SimpleTestCase):
    def test_every_skipped_square_after_2_3_and_4_squares(self):
        for to in (4, 5, 6):
            # A Black pawn next to each skipped square a3 .. a{to - 1}, one rank above it.
            captures = [(f"b{rank + 1}", f"a{rank}") for rank in range(3, to)]
            pieces = {**QUEENS, "a2": "wP", **{pawn: "bP" for pawn, _ in captures}}
            for pawn, target in captures:
                with self.subTest(to=to, target=target):
                    state = _play(self, _state(pieces, unmoved=["a2"], captured={"w": "", "b": ""}), f"a2a{to}")
                    state["quiet"] = 10
                    _play(self, state, pawn + target)
                    board = E.client_view(state)["pieces"]
                    self.assertEqual((board[target], board.get(f"a{to}"), board.get(pawn)), ("bP", None, None))
                    self.assertEqual(state["captured"], {"w": "P", "b": ""})
                    self.assertEqual((state["quiet"], len(state["seen"]), state["en_passant"]), (0, 1, None))

    def test_two_squares_from_the_4th_rank_and_a_black_jumper(self):
        state = _play(self, _state({**QUEENS, "e4": "wP", "d6": "bP"}, unmoved=["e4"]), "e4e6", "d6e5")
        self.assertNotIn("e6", E.client_view(state)["pieces"])
        state = _play(self, _state({**QUEENS, "c11": "bP", "d7": "wP"}, "b", unmoved=["c11"]), "c11c7", "d7c8")
        self.assertNotIn("c7", E.client_view(state)["pieces"])

    def test_expires_after_one_turn(self):
        state = _state({**QUEENS, "a2": "wP", "b4": "bP"}, unmoved=["a2"])
        _play(self, state, "a2a4")
        self.assertIn("b4a3", _moves(state))
        _play(self, state, "j10j9", "h1h2")
        self.assertNotIn("b4a3", _moves(state))

    def test_jokers_cannot_capture_en_passant(self):
        state = _state({**QUEENS, "a2": "wP", "b4": "bJ"}, unmoved=["a2"])
        _play(self, state, "a2a4")
        self.assertIn("b4b3", _moves(state))  # it does move like the pawn
        self.assertNotIn("b4a3", _moves(state))

    def test_a_transformed_pawn_may_capture_en_passant(self):
        state = _state({**QUEENS, "a2": "wP", "b4": "bO"}, unmoved=["a2"], captured={"w": "", "b": "P"})
        _play(self, state, "h1h2", "b4=P", "a2a4")
        self.assertIn("b4a3", _moves(state))

    def test_may_not_leave_the_queen_or_oracle_attacked(self):
        for royal in ("bQ", "bO"):
            # Both pawns leave rank 4; and the captured pawn alone opens a diagonal.
            for pieces in (
                {"h4": royal, "a4": "wR"},
                {"e6": royal, "a2": "wB"},
            ):
                with self.subTest(royal=royal, pieces=pieces):
                    others = {"h1": "wQ", "c2": "wP", "d4": "bP"}
                    if royal == "bO":
                        others["j10"] = "bQ"
                    state = _play(self, _state({**others, **pieces}, unmoved=["c2"]), "c2c4")
                    self.assertNotIn("d4c3", _moves(state))
                    safe = _play(self, _state({**others, **{s: p for s, p in pieces.items() if p == royal}},
                                              unmoved=["c2"]), "c2c4")
                    self.assertIn("d4c3", _moves(safe))

    def test_capturing_the_attacker_saves_the_oracle(self):
        state = _play(self, _state({**QUEENS, "d5": "bO", "c2": "wP", "d4": "bP"}, unmoved=["c2"]), "c2c4", "d4c3")
        self.assertEqual(E.client_view(state)["pieces"]["d5"], "bO")

    def test_allowed_under_the_oracle_removal_rule(self):
        state = _state({"h1": "wQ", "l9": "bQ", "a12": "bO", "a5": "wR", "b5": "wR", "j2": "wP", "k4": "bP"},
                       unmoved=["j2"])
        _play(self, state, "j2j4")
        self.assertTrue(E.client_view(state)["oracle_lost"])
        _play(self, state, "k4j3")
        self.assertFalse({"a12", "j4"} & set(E.client_view(state)["pieces"]))

    def test_kept_in_the_game_and_the_repetition_key(self):
        state = _play(self, _state({**QUEENS, "a2": "wP", "b4": "bP"}, unmoved=["a2"]), "a2a4")
        self.assertNotEqual(E._position_key(state), E._position_key({**state, "en_passant": None}))
        loaded = E.loads(E.dumps(state))
        self.assertEqual(E.client_view(loaded)["en_passant"], {"b4a3": "a4"})

    def test_a_game_saved_before_en_passant_still_loads(self):
        state = _play(self, _state({**QUEENS, "a2": "wP", "b4": "bP"}, unmoved=["a2"]), "a2a4")
        key = E._position_key({**state, "en_passant": None})
        del state["en_passant"]
        loaded = E.loads(E.dumps(state))
        self.assertIsNone(loaded["en_passant"])
        self.assertEqual(E._position_key(loaded), key)
        self.assertNotIn("b4a3", _moves(loaded))


class InsufficientMaterialTests(SimpleTestCase):
    DRAW = {"winner": None, "reason": "insufficient_material"}

    def _after_a_queen_move(self, extra):
        return _play(self, _state({**QUEENS, **extra}), "h1h2")["result"]

    def test_drawn_sets(self):
        for extra in (
            {},
            {"c3": "wJ"}, {"c3": "wJ", "d8": "bJ", "f5": "wJ"},
            {"c3": "wN"}, {"c3": "bN"},
            {"c3": "wB"}, {"c4": "bB"},
            {"c3": "wB", "e5": "wB", "d8": "bB"}, {"c4": "wB", "d7": "bB"},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self._after_a_queen_move(extra), self.DRAW)

    def test_any_other_piece_keeps_the_game_going(self):
        for extra in (
            *({"c3": "w" + piece} for piece in "OKRSP"),
            {"c3": "wB", "c4": "bB"}, {"c3": "wN", "d8": "bN"}, {"c3": "wN", "d8": "bB"},
            {"c3": "wN", "d8": "bJ"}, {"c3": "wB", "d8": "bJ"}, {"c3": "wJ", "d8": "bP"},
            *({"c3": "wN", "d8": "b" + piece} for piece in "OP"),
            *({"c3": "wB", "e5": "wB", "d8": "b" + piece} for piece in "OP"),
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(self._after_a_queen_move(extra))

    def test_reached_by_a_capture_or_a_promotion(self):
        self.assertEqual(self._after_a_queen_move({"h2": "bR"}), self.DRAW)
        state = _play(self, _state({**QUEENS, "a11": "wP"}), "a11a12=N")
        self.assertEqual(state["result"], self.DRAW)

    def test_stalemate_is_checked_first(self):
        state = _play(self, _state({"a12": "bQ", "c11": "wQ", "e11": "wN"}), "e11c12")
        self.assertEqual(state["result"], {"winner": None, "reason": "stalemate"})

    def test_replay_of_an_older_game_that_played_on(self):
        with mock.patch.object(E, "new_state", lambda: _state(QUEENS)):
            self.assertEqual(len(E.replay_views(["h1h2", "j10j9", "h2h1"])), 4)


class GameEndTests(SimpleTestCase):
    MATE = {"a12": "bQ", "l11": "wR", "k1": "wR", "h1": "wQ"}
    REPEAT = {"a1": "wQ", "l12": "bQ", "f6": "wR"}  # the Rook keeps it from being a material draw
    CYCLE = ("a1a2", "l12l11", "a2a1", "l11l12")

    def test_checkmate(self):
        state = _play(self, _state(self.MATE), "k1k12")
        self.assertEqual(state["result"], {"winner": "w", "reason": "checkmate"})
        self.assertEqual(E.apply_move(state, "a12a11")[0], False)

    def test_no_move_without_check_is_a_draw(self):
        state = _play(self, _state({"a12": "bQ", "b1": "wR", "l10": "wR", "h1": "wQ"}), "l10l11")
        self.assertEqual(state["result"], {"winner": None, "reason": "stalemate"})

    def test_third_occurrence_is_a_draw(self):
        state = _state(self.REPEAT, last="l12")
        _play(self, state, *self.CYCLE, *self.CYCLE[:3])
        self.assertIsNone(state["result"])
        _play(self, state, self.CYCLE[3])
        self.assertEqual(state["result"], {"winner": None, "reason": "repetition"})

    def test_unmoved_flags_and_last_moved_type_tell_positions_apart(self):
        for state in (_state(self.REPEAT, last="l12", unmoved=["a1"]), _state(self.REPEAT)):
            _play(self, state, *self.CYCLE, *self.CYCLE)
            self.assertIsNone(state["result"])

    def test_move_limit_and_checkmate_priority(self):
        state = _state(self.MATE)
        state["quiet"] = E.MOVE_LIMIT_PLIES - 1
        self.assertEqual(_play(self, E.loads(E.dumps(state)), "h1h2")["result"],
                         {"winner": None, "reason": "move_limit"})
        self.assertEqual(_play(self, state, "k1k12")["result"]["reason"], "checkmate")

    def test_pawn_moves_count_towards_the_limit_and_captures_reset_it(self):
        state = _state({**QUEENS, "a5": "wP", "c5": "wR", "c8": "bN"})
        state["quiet"] = 10
        self.assertEqual(_play(self, E.loads(E.dumps(state)), "a5a6")["quiet"], 11)
        self.assertEqual(_play(self, state, "c5c8")["quiet"], 0)

    def test_reload_gives_the_same_moves(self):
        game = SimpleNamespace(current_fen=E.STARTING_FEN, move_list=[])
        for move in ("e4e6", "e9e7", "h4h5"):
            self.assertTrue(E.make_move(game, move)[0])
        self.assertEqual(game.move_list, ["e4e6", "e9e7", "h4h5"])
        self.assertEqual(game.current_fen.split()[1], "b")
        replayed = E.replay_views(game.move_list)
        self.assertEqual(len(replayed), 4)
        self.assertEqual(replayed[-1], E.client_view(E.load(game)))
