"""Live play: fighters choosing the moves of real games, and who plays when a user has more than one fighter."""
import random

import chess
from django.db.models import QuerySet
from django.test import TestCase, override_settings

from apps.games import breakthrough_engine as bt
from apps.games import israelis_engine as E
from apps.games import israelis_holdem_engine as H
from apps.skills import choice, fighters, live, registry
from apps.skills.games.breakthrough import _Table
from apps.skills.models import SkillFighter
from apps.skills.tests.test_fighters import SkillsTestCase, loadout

ALL_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]


def two_rules(game, name, weights=(6, -3)):
    first, second = list(registry.catalog(game))[:2]
    return {"format_version": 1, "game": game, "name": name,
            "skills": [{"rule": first, "weight": weights[0]}, {"rule": second, "weight": weights[1]}]}


class LivePlayTests(SkillsTestCase):
    def version(self, user, game, name, source="built", weights=(6, -3)):
        self.give_name(user, name)
        return fighters.save_to_slot(user, two_rules(game, name, weights), game=game, source=source)[1]

    def test_chess_fighters_play_only_legal_moves_and_the_same_position_gives_the_same_move(self):
        white = self.version(self.owner, "chess", "Gladiator Owl")
        black = self.version(self.other, "chess", "Gladiator Fox")
        board = chess.Board()
        for _ in range(60):
            if board.is_game_over():
                break
            side = white if board.turn == chess.WHITE else black
            move = live.choose_move(side, "chess", board.fen(), "w" if board.turn else "b", ply=len(board.move_stack))
            self.assertIn(chess.Move.from_uci(move), board.legal_moves)
            self.assertEqual(move, live.choose_move(side, "chess", board.fen(), "w", ply=len(board.move_stack)))
            board.push_uci(move)
        self.assertGreater(len(board.move_stack), 20)

    def test_breakthrough_fighters_play_only_legal_moves(self):
        white = self.version(self.owner, "breakthrough", "Gladiator Owl")
        black = self.version(self.other, "breakthrough", "Gladiator Fox")
        table = _Table()
        for ply in range(80):
            if table.result_reason:
                break
            turn = table.current_fen.split()[1]
            move = live.choose_move(white if turn == bt.WHITE else black, "breakthrough", table.current_fen, turn, ply=ply)
            self.assertIn(move, bt.legal_moves(table.current_fen))
            ok, err = bt.make_move(table, move)
            self.assertTrue(ok, err)
        self.assertGreater(len(table.move_list), 10)

    def play_dice_game(self, game, engine):
        white = self.version(self.owner, game, "Gladiator Owl")
        black = self.version(self.other, game, "Gladiator Fox")
        rng = random.Random(7)
        state = engine.new_state(ai=True)
        ok, err, _ = engine.perform(state, E.WHITE, "draft_auto", None, rng)
        self.assertTrue(ok, err)
        turns = 0
        while not state["result"] and turns < 40:
            color = state["turn"]
            before = engine.copy_state(state)
            actions = live.play_israelis_turn(white if color == E.WHITE else black, game, state)
            self.assertEqual(state, before, "the live state must not be changed while a fighter decides")
            self.assertTrue(actions)
            for action, data in actions:
                ok, err, _ = engine.perform(state, color, action, data, rng)
                self.assertTrue(ok, f"{action} {data}: {err}")
            turns += 1
        self.assertGreater(turns, 5)

    def test_israelis_fighters_play_whole_turns(self):
        self.play_dice_game("israelis", E)

    def test_israelis_holdem_fighters_play_whole_turns(self):
        self.play_dice_game("israelis_holdem", H)

    def test_a_fighter_only_plays_its_own_game(self):
        chess_version = self.version(self.owner, "chess", "Gladiator Owl")
        with self.assertRaises(live.LiveError):
            live.choose_move(chess_version, "breakthrough", bt.STARTING_FEN, "w")


class ChoiceTests(SkillsTestCase):
    def make(self, user, game, source, name="Gladiator Owl"):
        self.give_name(user, name)
        return fighters.save_to_slot(user, loadout(name=name, game=game), game=game, source=source)

    def test_no_fighter_blocks_with_a_message_that_names_both_ways_to_get_one(self):
        with self.assertRaises(choice.ChoiceError) as caught:
            choice.pick(self.owner, "chess")
        self.assertEqual(caught.exception.code, "missing")
        self.assertIn("Build Fighter", caught.exception.message)
        self.assertIn("skill file", caught.exception.message)
        info = choice.describe(self.owner, "chess")
        self.assertTrue(info["missing"])
        self.assertIn("/skills/new/?game=chess", info["builder_url"])
        self.assertIn("tab=skill-files", info["upload_url"])

    def test_a_single_fighter_is_selected_without_asking(self):
        for source in ("built", "file"):
            QuerySet.delete(SkillFighter.objects.all())     # SkillFighter's own delete() is refused on purpose
            _, version = self.make(self.owner, "chess", source)
            self.assertEqual(choice.pick(self.owner, "chess"), version)
            self.assertEqual(choice.pick(self.owner, "chess", source), version)
            self.assertEqual(choice.describe(self.owner, "chess")["default"], source)

    def test_two_fighters_need_a_choice_and_the_choice_is_honoured(self):
        _, built = self.make(self.owner, "chess", "built")
        _, file = self.make(self.owner, "chess", "file")
        with self.assertRaises(choice.ChoiceError) as caught:
            choice.pick(self.owner, "chess")
        self.assertEqual(caught.exception.code, "choose")
        self.assertEqual(choice.pick(self.owner, "chess", "built"), built)
        self.assertEqual(choice.pick(self.owner, "chess", "file"), file)
        self.assertTrue(choice.describe(self.owner, "chess")["needs_choice"])

    def test_a_choice_cannot_reach_another_users_fighter_or_a_missing_slot(self):
        self.make(self.other, "chess", "built", "Gladiator Fox")
        self.make(self.owner, "chess", "built")
        for bogus in ("file", "nonsense", str(SkillFighter.objects.exclude(owner=self.owner).get().pk)):
            with self.assertRaises(choice.ChoiceError) as caught:
                choice.pick(self.owner, "chess", bogus)
            self.assertEqual(caught.exception.code, "invalid", bogus)

    def test_the_newest_version_is_the_one_that_plays(self):
        fighter, first = self.make(self.owner, "chess", "built")
        second = fighters.save_version(fighter, loadout(name="Gladiator Owl", weight=2), editor=self.owner)
        self.assertEqual(choice.pick(self.owner, "chess"), second)
        self.assertNotEqual(first, second)

    def test_a_closed_game_and_an_anonymous_user_have_no_options(self):
        self.make(self.owner, "chess", "built")
        with override_settings(SKILLS_ENABLED_GAMES=["breakthrough"]):
            self.assertEqual(choice.options(self.owner, "chess"), [])
        from django.contrib.auth.models import AnonymousUser
        self.assertEqual(choice.options(AnonymousUser(), "chess"), [])
