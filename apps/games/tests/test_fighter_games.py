"""Live games are played by fighters: who plays, which version is pinned, and that a running game never changes."""
from unittest import mock

import chess
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.games import bot_runner
from apps.games.models import Game
from apps.skills import fighters
from apps.skills.testing import fighter_loadout, give_fighter

User = get_user_model()
AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


def make_client(user):
    client = Client()
    client.force_login(user)
    return client


class LobbyFighterGateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.host = User.objects.create_user("host", password="pw")
        cls.guest = User.objects.create_user("joiner", password="pw")

    def create(self, user, **data):
        payload = {"game_type": "chess", "color": "white", "base_minutes": "3", "increment_seconds": "1", **data}
        return make_client(user).post(reverse("games:create_lobby_game"), payload, **AJAX)

    def test_no_fighter_blocks_the_game_and_points_to_the_builder_and_the_upload(self):
        response = self.create(self.host)
        self.assertEqual(response.status_code, 403)
        body = response.json()
        self.assertTrue(body["no_fighter"])
        self.assertIn("You need a fighter to play Chess", body["error"])
        self.assertIn("/skills/new/?game=chess", body["builder_url"])
        self.assertIn("tab=skill-files", body["upload_url"])
        self.assertFalse(Game.objects.exists())

    def test_the_only_fighter_is_selected_and_pinned_to_the_hosts_side(self):
        for source in ("built", "file"):
            Game.objects.all().delete()
            from django.db.models import QuerySet
            from apps.skills.models import SkillFighter
            QuerySet.delete(SkillFighter.objects.all())     # SkillFighter's own delete() is refused on purpose
            version = give_fighter(self.host, "chess", source)
            response = self.create(self.host)
            self.assertEqual(response.status_code, 200, response.content)
            game = Game.objects.get()
            self.assertEqual((game.white_fighter, game.black_fighter), (version, None), source)

    def test_with_both_the_player_must_choose_and_the_choice_is_pinned(self):
        built = give_fighter(self.host, "chess", "built")
        file = give_fighter(self.host, "chess", "file")
        refused = self.create(self.host)
        self.assertEqual((refused.status_code, refused.json()["code"]), (403, "choose"))
        self.assertFalse(Game.objects.exists())
        self.assertEqual(self.create(self.host, fighter="file").status_code, 200)
        self.assertEqual(Game.objects.get().white_fighter, file)
        Game.objects.all().delete()
        self.assertEqual(self.create(self.host, fighter="built").status_code, 200)
        self.assertEqual(Game.objects.get().white_fighter, built)

    def test_a_fighter_that_is_not_yours_cannot_be_chosen(self):
        give_fighter(self.host, "chess", "built")
        theirs = give_fighter(self.guest, "chess", "file")
        for bogus in (str(theirs.fighter_id), str(theirs.pk), "file", "../x"):
            response = self.create(self.host, fighter=bogus)
            self.assertEqual(response.status_code, 403, bogus)
            self.assertEqual(response.json()["code"], "invalid", bogus)
        self.assertFalse(Game.objects.exists())

    def test_every_ai_game_type_needs_its_own_fighter(self):
        give_fighter(self.host, "chess", "built")
        for game_type in ("breakthrough", "israelis", "israelis_holdem"):
            response = self.create(self.host, game_type=game_type, israelis_mode="ai")
            self.assertEqual(response.status_code, 403, game_type)
            self.assertTrue(response.json()["no_fighter"], game_type)

    def test_an_israelis_human_table_needs_no_fighter(self):
        response = self.create(self.host, game_type="israelis", israelis_mode="hvh")
        self.assertEqual(response.status_code, 200)
        game = Game.objects.get()
        self.assertEqual((game.white_fighter, game.black_fighter), (None, None))

    def test_joining_pins_the_joiners_fighter_and_needs_one(self):
        host_version = give_fighter(self.host, "chess", "built")
        self.create(self.host)
        game = Game.objects.get()
        refused = make_client(self.guest).post(reverse("games:join_game", args=[game.pk]), {}, **AJAX)
        self.assertEqual((refused.status_code, refused.json()["no_fighter"]), (403, True))
        game.refresh_from_db()
        self.assertIsNone(game.black)
        joiner_version = give_fighter(self.guest, "chess", "file")
        joined = make_client(self.guest).post(reverse("games:join_game", args=[game.pk]), {}, **AJAX)
        self.assertEqual(joined.status_code, 200, joined.content)
        game.refresh_from_db()
        self.assertEqual((game.white_fighter, game.black_fighter), (host_version, joiner_version))
        self.assertEqual(game.black, self.guest)

    def test_changing_a_fighter_never_touches_a_game_that_already_has_it(self):
        host_version = give_fighter(self.host, "chess", "built")
        self.create(self.host)
        game = Game.objects.get()
        fighter = fighters.slot_fighter(self.host, "chess")
        fighters.save_version(fighter, fighter_loadout("chess", self.host.ai_name, weight=1), editor=self.host)
        game.refresh_from_db()
        self.assertEqual(game.white_fighter, host_version)
        self.assertEqual(game.white_fighter.number, 1)
        self.assertEqual(fighter.versions.count(), 2)

    def test_the_choices_page_describes_every_game_for_the_signed_in_user(self):
        give_fighter(self.host, "chess", "built")
        give_fighter(self.host, "chess", "file")
        data = make_client(self.host).get(reverse("games:fighter_choices")).json()
        self.assertTrue(data["chess"]["needs_choice"])
        self.assertEqual([o["source"] for o in data["chess"]["options"]], ["built", "file"])
        self.assertTrue(data["breakthrough"]["missing"])
        self.assertEqual(Client().get(reverse("games:fighter_choices")).status_code, 302)


@mock.patch("apps.games.bot_runner.MOVE_DELAY", 0)
@mock.patch("apps.games.bot_runner._broadcast_state")
@mock.patch("apps.games.bot_runner._broadcast_game_over")
class FighterGameLoopTests(TestCase):
    """The server's game loops play real games with the pinned fighters."""

    @classmethod
    def setUpTestData(cls):
        cls.white = User.objects.create_user("white", password="pw")
        cls.black = User.objects.create_user("black", password="pw")

    def game(self, game_type, white_fighter, black_fighter, fen):
        return Game.objects.create(
            white=self.white, black=self.black, white_fighter=white_fighter, black_fighter=black_fighter,
            game_type=game_type, current_fen=fen, status=Game.Status.ONGOING, time_control="3+1",
            white_time=180.0, black_time=180.0, increment=1, white_thinking_seconds=0, black_thinking_seconds=0,
            is_tournament_game=True)

    def test_a_chess_game_is_played_to_the_end_by_the_two_pinned_fighters(self, over, state):
        game = self.game("chess", give_fighter(self.white, "chess", "built"), give_fighter(self.black, "chess", "file"),
                         chess.STARTING_FEN)
        bot_runner.run_bot_game(game.pk)
        game.refresh_from_db()
        self.assertTrue(game.is_finished)
        self.assertGreater(len(game.move_list), 10)
        self.assertNotEqual(game.result_reason, "bot_error")
        board = chess.Board()
        for uci in game.move_list:          # every move was legal
            board.push_uci(uci)

    def test_a_breakthrough_game_is_played_to_the_end(self, over, state):
        from apps.games import breakthrough_engine as bt

        game = self.game("breakthrough", give_fighter(self.white, "breakthrough"),
                         give_fighter(self.black, "breakthrough"), bt.STARTING_FEN)
        bot_runner.run_bot_game(game.pk)
        game.refresh_from_db()
        self.assertTrue(game.is_finished)
        self.assertNotEqual(game.result_reason, "bot_error")

    def test_an_israelis_game_is_played_by_whole_turns(self, over, state):
        from apps.games import israelis_engine as isr

        game = self.game("israelis", give_fighter(self.white, "israelis"), give_fighter(self.black, "israelis"),
                         isr.AI_STARTING_FEN)
        for _ in range(40):
            step = bot_runner.israelis_bot_step(game.pk)
            self.assertNotIn("forfeit_color", step)
            if step.get("already_finished") or step["game"].is_finished:
                break
        game.refresh_from_db()
        self.assertTrue(game.move_list)
        self.assertNotEqual(game.result_reason, "bot_error")

    def test_a_side_with_no_fighter_forfeits_at_once(self, over, state):
        game = self.game("chess", give_fighter(self.white, "chess"), None, chess.STARTING_FEN)
        bot_runner.run_bot_game(game.pk)
        game.refresh_from_db()
        self.assertEqual((game.result, game.result_reason, game.move_list), (Game.Result.WHITE_WIN, "bot_error", []))

    def test_a_fighter_for_the_wrong_game_forfeits_instead_of_playing(self, over, state):
        wrong = give_fighter(self.black, "breakthrough")
        game = self.game("chess", give_fighter(self.white, "chess"), wrong, chess.STARTING_FEN)
        bot_runner.run_bot_game(game.pk)
        game.refresh_from_db()
        self.assertEqual(game.result_reason, "bot_error")
        self.assertEqual(game.winner, self.white)

    def test_armageddon_keeps_each_players_fighter_whatever_colour_they_get(self, over, state):
        from apps.games.chess_engine import create_armageddon

        white_version = give_fighter(self.white, "chess")
        black_version = give_fighter(self.black, "chess")
        drawn = self.game("chess", white_version, black_version, chess.STARTING_FEN)
        arm = create_armageddon(drawn)
        owner_of = {self.white.pk: white_version, self.black.pk: black_version}
        self.assertEqual(arm.white_fighter, owner_of[arm.white.pk])
        self.assertEqual(arm.black_fighter, owner_of[arm.black.pk])
