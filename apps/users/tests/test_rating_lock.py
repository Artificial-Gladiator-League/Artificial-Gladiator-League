"""The 30-game rule for fighters: what counts, who may join a tournament, and what a change does."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.games.models import Game
from apps.skills import fighters, qualify
from apps.skills.testing import count_games, fighter_loadout, give_fighter
from apps.tournaments import engine
from apps.tournaments.models import Tournament, TournamentParticipant
from apps.users import rating_lock

User = get_user_model()


def finished_game(white, black, **extra):
    from apps.skills import choice
    defaults = dict(white=white, black=black, game_type="chess", status=Game.Status.WHITE_WINS,
                    result=Game.Result.WHITE_WIN, winner=white,
                    white_fighter=choice.pick(white, "chess"), black_fighter=choice.pick(black, "chess"))
    defaults.update(extra)
    return Game.objects.create(**defaults)


class RatedGamesCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = User.objects.create_user("alice", password="pw")
        cls.b = User.objects.create_user("bob", password="pw")
        give_fighter(cls.a, "chess")
        give_fighter(cls.b, "chess")

    def test_a_finished_lobby_game_counts_for_both_players_once(self):
        game = finished_game(self.a, self.b)
        self.assertEqual((rating_lock.progress(self.a, "chess").done, rating_lock.progress(self.b, "chess").done), (1, 1))
        game.save()                                             # saving the game again never counts it again
        self.assertEqual(rating_lock.progress(self.a, "chess").done, 1)

    def test_tournament_games_and_guest_games_do_not_count(self):
        finished_game(self.a, self.b, is_tournament_game=True)
        finished_game(self.a, self.b, is_guest_game=True)
        self.assertEqual(rating_lock.progress(self.a, "chess").done, 0)

    def test_progress_label_is_rated_games_out_of_thirty(self):
        count_games(self.a, __import__("apps.skills.choice", fromlist=["x"]).pick(self.a, "chess"), 12)
        self.assertEqual(rating_lock.progress(self.a, "chess").label, "12/30 rated games")


class JoinRuleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("joiner", password="pw")

    def test_effects_of_the_rule(self):
        # no fighter
        ok, reason = rating_lock.can_join_tournament(self.user, "chess")
        self.assertFalse(ok)
        self.assertIn("You need a fighter to play Chess", reason)
        # a new player
        version = give_fighter(self.user, "chess")
        ok, reason = rating_lock.can_join_tournament(self.user, "chess", version=version)
        self.assertEqual(ok, False)
        self.assertIn("As a new player you must complete 30 rated chess games", reason)
        # 29 is not enough, 30 is
        count_games(self.user, version, 29)
        self.assertFalse(rating_lock.can_join_tournament(self.user, "chess", version=version)[0])
        count_games(self.user, version, 1)
        self.assertEqual(rating_lock.can_join_tournament(self.user, "chess", version=version), (True, "OK"))
        # different skills: the rule applies again, with the "changed" wording
        fighter = fighters.slot_fighter(self.user, "chess")
        changed = fighters.save_version(fighter, fighter_loadout("chess", self.user.ai_name, weight=1)
                                        | {"skills": [{"rule": "give_check", "weight": 2}]}, editor=self.user)
        ok, reason = rating_lock.can_join_tournament(self.user, "chess", version=changed)
        self.assertFalse(ok)
        self.assertIn("Your skills changed", reason)
        self.assertIn("0 so far, 30 to go", reason)

    def test_a_rename_or_identical_save_does_not_start_over(self):
        version = give_fighter(self.user, "chess")
        count_games(self.user, version, 30)
        fighter = fighters.slot_fighter(self.user, "chess")
        saved = fighters.save_version(fighter, version.loadout, editor=self.user)
        self.assertTrue(rating_lock.can_join_tournament(self.user, "chess", version=saved)[0])
        self.assertEqual(rating_lock.progress(self.user, "chess").done, 30)
        renamed = fighters.save_version(fighter, {**version.loadout, "name": self.user.ai_name}, editor=self.user)
        self.assertTrue(rating_lock.can_join_tournament(self.user, "chess", version=renamed)[0])

    def test_changing_the_other_fighter_starts_over_and_the_counter_follows_what_plays(self):
        built = give_fighter(self.user, "chess", "built")
        count_games(self.user, built, 30)
        file = give_fighter(self.user, "chess", "file", weight=9)
        file = fighters.save_version(file.fighter, {**file.loadout, "skills": [{"rule": "give_check", "weight": 2}]},
                                     editor=self.user)
        self.assertEqual(rating_lock.progress(self.user, "chess").done, 0)       # the file changed: back to 0
        self.assertFalse(rating_lock.can_join_tournament(self.user, "chess", version=built)[0])
        self.assertFalse(rating_lock.can_join_tournament(self.user, "chess", version=file)[0])
        count_games(self.user, file, 1)                          # the file played: the counter follows it
        self.assertEqual(rating_lock.progress(self.user, "chess").done, 1)
        self.assertFalse(rating_lock.can_join_tournament(self.user, "chess", version=built)[0])

    def test_qa_tournaments_and_guests(self):
        give_fighter(self.user, "chess")
        self.assertEqual(rating_lock.can_join_tournament(self.user, "chess", tournament_type="qa"), (True, "OK"))
        guest = User.objects.create_user("guesty", password="pw", is_guest=True)
        self.assertFalse(rating_lock.can_join_tournament(guest, "chess")[0])


def tournament(**extra):
    defaults = dict(name="Test", type=Tournament.Type.QA, game_type="chess", status=Tournament.Status.OPEN,
                    start_time=timezone.now() + timedelta(days=1), capacity=2, rounds_total=1, current_round=0)
    defaults.update(extra)
    return Tournament.objects.create(**defaults)


@override_settings(MONEY_TOURNAMENT_GEO_ENABLED=False)
@mock.patch("apps.tournaments.tasks.send_registration_confirmation")
class TournamentFighterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = User.objects.create_user("alice", password="pw", email="a@example.com")
        cls.b = User.objects.create_user("bob", password="pw", email="b@example.com")

    def join(self, user, t, **data):
        client = Client()
        client.force_login(user)
        return client.post(reverse("tournaments:join", args=[t.pk]), data)

    def test_a_player_with_too_few_counted_games_cannot_join_a_ranked_tournament(self, mail):
        give_fighter(self.a, "chess")
        t = tournament(type=Tournament.Type.GAUNTLET)
        response = self.join(self.a, t)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TournamentParticipant.objects.exists())

    def test_with_30_counted_games_the_player_joins_and_the_version_is_kept(self, mail):
        version = give_fighter(self.a, "chess")
        count_games(self.a, version, 30)
        t = tournament(type=Tournament.Type.GAUNTLET)
        self.assertEqual(self.join(self.a, t).status_code, 302)
        participant = TournamentParticipant.objects.get(user=self.a)
        self.assertEqual((participant.fighter_version, participant.fighter_source), (version, "built"))

    def test_a_rename_while_registered_keeps_the_entry_and_the_version_that_plays(self, mail):
        version = give_fighter(self.a, "chess")
        count_games(self.a, version, 30)
        t = tournament(type=Tournament.Type.GAUNTLET)
        self.join(self.a, t)
        fighters.save_version(fighters.slot_fighter(self.a, "chess"),
                              {**version.loadout, "name": self.a.ai_name}, editor=self.a)
        participant = TournamentParticipant.objects.get(user=self.a)
        self.assertEqual(engine._fighter_for(self.a, "chess", participant), version)

    def test_a_player_who_changed_their_skills_after_registering_leaves_a_tournament_that_has_not_started(self, mail):
        version = give_fighter(self.a, "chess")
        count_games(self.a, version, 30)
        t = tournament(type=Tournament.Type.GAUNTLET)
        self.join(self.a, t)
        fighters.save_version(fighters.slot_fighter(self.a, "chess"),
                              {**version.loadout, "skills": [{"rule": "give_check", "weight": 2}]}, editor=self.a)
        self.assertFalse(TournamentParticipant.objects.filter(user=self.a).exists())

    def test_with_two_fighters_the_join_form_asks_and_the_choice_is_kept(self, mail):
        built = give_fighter(self.a, "chess", "built")
        file = give_fighter(self.a, "chess", "file")
        t = tournament()
        refused = self.join(self.a, t)
        self.assertFalse(TournamentParticipant.objects.exists())
        self.assertEqual(refused.status_code, 302)
        self.join(self.a, t, fighter="file")
        participant = TournamentParticipant.objects.get(user=self.a)
        self.assertEqual((participant.fighter_version, participant.fighter_source), (file, "file"))

    def test_a_tournament_game_is_created_with_the_registered_versions_and_never_counts(self, mail):
        va, vb = give_fighter(self.a, "chess"), give_fighter(self.b, "chess")
        t = tournament()
        for user, version in ((self.a, va), (self.b, vb)):
            t.players.add(user)
            TournamentParticipant.objects.filter(tournament=t, user=user).update(fighter_version=version)
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            engine.generate_pairings(t, 1)
        game = Game.objects.get(tournament_match__tournament=t)
        self.assertEqual({game.white_fighter, game.black_fighter}, {va, vb})
        self.assertEqual(rating_lock.progress(self.a, "chess").done, 0)

    def test_the_detail_page_shows_the_progress_and_the_join_form_carries_the_choice(self, mail):
        built = give_fighter(self.a, "chess", "built")
        give_fighter(self.a, "chess", "file")
        count_games(self.a, built, 5)
        page = Client()
        page.force_login(self.a)
        html = page.get(reverse("tournaments:detail", args=[tournament(type=Tournament.Type.GAUNTLET).pk])).content.decode()
        self.assertIn("25 games to go", " ".join(html.split()))
