"""Changing the skills of the built fighter or the skill file, in all four games: the counter starts over and a
player in a running tournament of that game is disqualified (their live match is forfeited, the bracket goes on)."""
import json
from unittest import mock

import chess
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.games import bot_runner
from apps.games.models import Game
from apps.skills import fighters, qualify, registry
from apps.skills.models import SkillFighter
from apps.skills.testing import count_games, fighter_loadout, give_fighter
from apps.tournaments import disqualify, engine
from apps.tournaments.models import Match, Tournament, TournamentParticipant
from apps.users import rating_lock

User = get_user_model()
GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]


def changed(version, weight=3):
    """The same fighter with other skills."""
    rule = list(registry.catalog(version.loadout["game"]))[-1]
    return {**version.loadout, "skills": [{"rule": rule, "weight": weight}]}


class Scenario:
    """A running 4-player tournament of one game; every player has a built fighter with 5 counted games."""

    def __init__(self, game, players=4, status=Tournament.Status.ONGOING, type=Tournament.Type.GAUNTLET, tag="",
                 files=False):
        self.game = game
        self.users = [User.objects.create_user(f"{game}_{tag}{i}") for i in range(players)]
        self.versions = [give_fighter(u, game) for u in self.users]
        # a skill file saved before the tournament starts
        self.files = [give_fighter(u, game, "file", weight=9) for u in self.users] if files else []
        for user, version in zip(self.users, self.versions):
            count_games(user, version, 5)
        self.tournament = Tournament.objects.create(
            name=f"{game} cup", type=type, game_type=game, status=status,
            start_time=timezone.now(), capacity=players, rounds_total=2)
        for seed, user in enumerate(self.users):
            self.tournament.players.add(user)
            TournamentParticipant.objects.filter(tournament=self.tournament, user=user).update(seed=seed)
        if status == Tournament.Status.ONGOING:
            with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
                engine.generate_pairings(self.tournament, 1)

    def entry(self, i):
        return TournamentParticipant.objects.get(tournament=self.tournament, user=self.users[i])

    def match_of(self, i, round_num=1):
        return Match.objects.filter(tournament=self.tournament, round_num=round_num, is_armageddon=False,
                                    player1=self.users[i]).first() or Match.objects.get(
            tournament=self.tournament, round_num=round_num, is_armageddon=False, player2=self.users[i])

    def game_of(self, i):
        return Game.objects.get(tournament_match=self.match_of(i))

    def edit_skills(self, i, weight=3):
        fighter = fighters.slot_fighter(self.users[i], self.game)
        return fighters.save_version(fighter, changed(self.versions[i], weight), editor=self.users[i])

    def finish(self, match, winner):
        game = Game.objects.filter(tournament_match=match).exclude(status__in=Game.TERMINAL_STATUSES).get()
        white_wins = winner.pk == game.white_id
        game.status = Game.Status.WHITE_WINS if white_wins else Game.Status.BLACK_WINS
        game.result = Game.Result.WHITE_WIN if white_wins else Game.Result.BLACK_WIN
        game.winner = winner
        game.result_reason = "checkmate"
        game.save()


@override_settings(SKILLS_ENABLED_GAMES=GAMES, MONEY_TOURNAMENT_GEO_ENABLED=False)
class CounterTests(TestCase):
    def test_every_skill_change_of_either_fighter_starts_the_counter_over_in_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                user = User.objects.create_user(f"counter_{game}")
                built = give_fighter(user, game, "built")
                file = give_fighter(user, game, "file", weight=9)
                count_games(user, built, 12)
                fighters.save_version(file.fighter, changed(file), editor=user)             # the file the counter ignores
                self.assertEqual(rating_lock.progress(user, game).done, 0)
                count_games(user, built, 12)
                fighters.save_version(built.fighter, changed(built), editor=user)           # the built fighter
                self.assertEqual(rating_lock.progress(user, game).done, 0)

    def test_a_rename_or_the_same_skills_do_not_start_over(self):
        for game in GAMES:
            with self.subTest(game=game):
                user = User.objects.create_user(f"same_{game}")
                version = give_fighter(user, game)
                count_games(user, version, 7)
                fighters.save_version(version.fighter, {**version.loadout, "name": user.ai_name}, editor=user)
                fighters.save_version(version.fighter, version.loadout, editor=user)
                self.assertEqual(rating_lock.progress(user, game).done, 7)

    def test_restoring_older_skills_starts_over(self):
        for game in GAMES:
            with self.subTest(game=game):
                user = User.objects.create_user(f"restore_{game}")
                v1 = give_fighter(user, game)
                fighters.save_version(v1.fighter, changed(v1), editor=user)
                count_games(user, v1, 4)
                fighters.restore_version(v1.fighter, v1, user=user)
                self.assertEqual(rating_lock.progress(user, game).done, 0)

    def test_a_change_in_one_game_never_touches_another_game(self):
        user = User.objects.create_user("twogames")
        chess_v, bt_v = give_fighter(user, "chess"), give_fighter(user, "breakthrough")
        count_games(user, chess_v, 3)
        count_games(user, bt_v, 3)
        fighters.save_version(chess_v.fighter, changed(chess_v), editor=user)
        self.assertEqual((rating_lock.progress(user, "chess").done, rating_lock.progress(user, "breakthrough").done),
                         (0, 3))


@override_settings(SKILLS_ENABLED_GAMES=GAMES, MONEY_TOURNAMENT_GEO_ENABLED=False)
class DisqualificationTests(TestCase):
    def test_a_builder_change_during_a_live_match_forfeits_it_in_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game)
                with mock.patch("apps.games.bot_runner._broadcast_game_over"):
                    s.edit_skills(0)
                entry = s.entry(0)
                self.assertTrue(entry.eliminated)
                self.assertEqual(entry.eliminated_in_round, 1)
                self.assertEqual(entry.disqualified_reason, disqualify.REASON)
                match, played = s.match_of(0), s.game_of(0)
                self.assertEqual((match.winner, match.match_status), (s.users[1], Match.MatchStatus.COMPLETED))
                self.assertEqual((played.winner, played.result_reason), (s.users[1], "disqualified"))
                self.assertTrue(played.is_finished)
                self.assertFalse(s.entry(1).eliminated)                       # the opponent is still in
                self.assertEqual(rating_lock.progress(s.users[0], game).done, 0)

    def test_an_uploaded_file_asks_first_and_then_disqualifies_in_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                cache.clear()
                s = Scenario(game, files=True)
                user = s.users[0]
                file = s.files[0]
                client = Client()
                client.force_login(user)
                body = json.dumps(changed(file)).encode()
                response = client.post(reverse("skills:file_upload"),
                                       {"game": game, "file": SimpleUploadedFile("f.json", body)})
                self.assertEqual(response.status_code, 200)
                self.assertIn("disqualified", response.content.decode())
                self.assertEqual(file.fighter.versions.count(), 1)               # nothing saved yet
                self.assertFalse(s.entry(0).eliminated)
                cancel = client.post(reverse("skills:confirm_change"), {"cancel": "1"})
                self.assertEqual(cancel.status_code, 302)
                self.assertEqual(file.fighter.versions.count(), 1)
                self.assertFalse(s.entry(0).eliminated)
                client.post(reverse("skills:file_upload"), {"game": game, "file": SimpleUploadedFile("f.json", body)})
                with mock.patch("apps.games.bot_runner._broadcast_game_over"):
                    done = client.post(reverse("skills:confirm_change"), {"confirm": "1"})
                self.assertRedirects(done, reverse("tournaments:skill_disqualified", args=[s.tournament.pk]),
                                     fetch_redirect_response=False)
                self.assertEqual(file.fighter.versions.count(), 2)
                self.assertTrue(s.entry(0).eliminated)
                self.assertEqual(s.match_of(0).winner, s.users[1])
                page = client.get(done["Location"]).content.decode()
                self.assertIn("You were disqualified because you changed your skills during the tournament", page)
                self.assertIn("Back to my profile", page)

    def test_the_builder_form_asks_before_it_saves_in_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game)
                user = s.users[0]
                fighter = fighters.slot_fighter(user, game)
                rules = list(registry.catalog(game))
                client = Client()
                client.force_login(user)
                data = {"game": game, "name": user.ai_name, "skill": [rules[-1]], f"w__{rules[-1]}": "4"}
                response = client.post(reverse("skills:edit", args=[fighter.pk]), data)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(fighter.versions.count(), 1)
                self.assertFalse(s.entry(0).eliminated)
                with mock.patch("apps.games.bot_runner._broadcast_game_over"):
                    done = client.post(reverse("skills:confirm_change"), {"confirm": "1"})
                self.assertEqual(done.status_code, 302)
                self.assertEqual(fighter.versions.count(), 2)
                self.assertTrue(s.entry(0).eliminated)

    def test_between_rounds_the_bracket_goes_on_without_the_player(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game)
                with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
                    s.finish(s.match_of(0), s.users[0])                           # player 0 won and waits
                    s.edit_skills(0)                                              # ... and changes their skills
                    entry = s.entry(0)
                    self.assertEqual((entry.eliminated, entry.eliminated_in_round), (True, 1))
                    s.finish(s.match_of(2), s.users[2])
                tournament = Tournament.objects.get(pk=s.tournament.pk)
                self.assertEqual((tournament.status, tournament.champion), (Tournament.Status.COMPLETED, s.users[2]))

    def test_a_bracket_with_a_disqualified_winner_gives_the_opponent_a_bye(self):
        s = Scenario("chess", players=8)
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            for match_index, winner in ((0, 0), (2, 2), (4, 4)):
                s.finish(s.match_of(match_index), s.users[winner])
            s.edit_skills(0)                                                     # won match 0, then changes skills
            s.finish(s.match_of(6), s.users[6])
        byes = Match.objects.filter(tournament=s.tournament, round_num=2, result="bye")
        self.assertEqual([m.winner for m in byes], [s.users[2]])
        self.assertEqual(Match.objects.filter(tournament=s.tournament, round_num=2).count(), 2)
        self.assertEqual(Match.objects.get(tournament=s.tournament, round_num=2, bracket_position=0).winner, s.users[2])

    def test_an_armageddon_game_is_forfeited_too(self):
        s = Scenario("chess")
        drawn = s.game_of(0)
        drawn.status, drawn.result, drawn.result_reason = Game.Status.DRAW, Game.Result.DRAW, "agreement"
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"), \
                mock.patch("apps.tournaments.engine._broadcast_armageddon_countdown"):
            drawn.save()
        arm = Game.objects.get(armageddon_of=drawn)
        self.assertFalse(arm.is_finished)
        with mock.patch("apps.games.bot_runner._broadcast_game_over"):
            s.edit_skills(0)
        arm.refresh_from_db()
        self.assertEqual((arm.winner, arm.result_reason), (s.users[1], "disqualified"))
        self.assertEqual(s.match_of(0).winner, s.users[1])
        self.assertTrue(s.entry(0).eliminated)

    def test_a_running_qa_tournament_disqualifies_too_in_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game, players=2, type=Tournament.Type.QA)
                client = Client()
                client.force_login(s.users[0])
                fighter = fighters.slot_fighter(s.users[0], game)
                rule = list(registry.catalog(game))[-1]
                data = {"game": game, "name": s.users[0].ai_name, "skill": [rule], f"w__{rule}": "4"}
                self.assertEqual(client.post(reverse("skills:edit", args=[fighter.pk]), data).status_code, 200)
                with mock.patch("apps.games.bot_runner._broadcast_game_over"):
                    done = client.post(reverse("skills:confirm_change"), {"confirm": "1"})
                self.assertRedirects(done, reverse("tournaments:skill_disqualified", args=[s.tournament.pk]),
                                     fetch_redirect_response=False)
                self.assertTrue(s.entry(0).eliminated)
                self.assertEqual(s.match_of(0).winner, s.users[1])
                s.tournament.refresh_from_db()
                self.assertEqual((s.tournament.status, s.tournament.champion), (Tournament.Status.COMPLETED, s.users[1]))
                self.assertIn("You were disqualified because you changed your skills during the tournament",
                              client.get(done["Location"]).content.decode())

    def test_nothing_else_is_touched(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game)
                other = "breakthrough" if game != "breakthrough" else "chess"
                untouched = []
                for name, extra in (("qa lobby", dict(type=Tournament.Type.QA, game_type=game, status=Tournament.Status.OPEN)),
                                    ("done", dict(game_type=game, status=Tournament.Status.COMPLETED)),
                                    ("other game", dict(game_type=other, status=Tournament.Status.ONGOING))):
                    t = Tournament.objects.create(name=f"{game} {name}", start_time=timezone.now(), capacity=2,
                                                  rounds_total=1, **extra)
                    t.players.add(s.users[0])
                    untouched.append(t)
                s.edit_skills(0)
                self.assertTrue(s.entry(0).eliminated)
                for t in untouched:
                    self.assertFalse(TournamentParticipant.objects.get(tournament=t, user=s.users[0]).eliminated, t.name)
                # a rename or the same skills while a tournament runs is fine
                fighter = fighters.slot_fighter(s.users[1], game)
                fighters.save_version(fighter, {**s.versions[1].loadout, "name": s.users[1].ai_name}, editor=s.users[1])
                fighters.save_version(fighter, s.versions[1].loadout, editor=s.users[1])
                self.assertFalse(s.entry(1).eliminated)
                # an eliminated player is not disqualified a second time
                reason_before = s.entry(0).disqualified_reason
                s.edit_skills(0, weight=6)
                self.assertEqual(s.entry(0).disqualified_reason, reason_before)

    def test_a_tournament_that_has_not_started_removes_the_player(self):
        for game in GAMES:
            with self.subTest(game=game):
                s = Scenario(game, status=Tournament.Status.FULL)
                s.edit_skills(0)
                self.assertFalse(TournamentParticipant.objects.filter(tournament=s.tournament, user=s.users[0]).exists())
                s.tournament.refresh_from_db()
                self.assertEqual(s.tournament.status, Tournament.Status.OPEN)


@override_settings(SKILLS_ENABLED_GAMES=GAMES, MONEY_TOURNAMENT_GEO_ENABLED=False)
class BotThreadTests(TestCase):
    """The bot thinks for seconds with an old copy of the game: its save must not undo a disqualification."""

    @staticmethod
    def move_for(game_type, fen, *args, **kwargs):
        if game_type == "breakthrough":
            from apps.games import breakthrough_engine as bt
            return bt.legal_moves(fen)[0], 0.0
        return next(iter(chess.Board(fen).legal_moves)).uci(), 0.0

    def test_the_bot_does_not_overwrite_a_forfeit(self):
        for game in ("chess", "breakthrough"):
            with self.subTest(game=game):
                s = Scenario(game)
                played = s.game_of(0)

                def think(game_type, fen, *args, **kwargs):
                    with mock.patch("apps.games.bot_runner._broadcast_game_over"):
                        s.edit_skills(0)                                          # disqualified while the bot thinks
                    return self.move_for(game_type, fen)

                with mock.patch.object(bot_runner, "_get_bot_move", side_effect=think), \
                        mock.patch.object(bot_runner, "_broadcast_game_over"), \
                        mock.patch.object(bot_runner, "_broadcast_state"), \
                        mock.patch.object(bot_runner, "enforce_thinking_time"):
                    bot_runner.run_bot_game(played.pk)
                played.refresh_from_db()
                self.assertEqual((played.winner, played.result_reason), (s.users[1], "disqualified"))
                self.assertEqual(s.match_of(0).winner, s.users[1])


@override_settings(SKILLS_ENABLED_GAMES=GAMES, MONEY_TOURNAMENT_GEO_ENABLED=False)
class ProfileTests(TestCase):
    def test_tournament_readiness_shows_all_four_games_and_the_warning(self):
        s = Scenario("chess")
        client = Client()
        client.force_login(s.users[0])
        page = " ".join(client.get(reverse("users:profile")).content.decode().split())
        for label in ("Chess", "Breakthrough", "Israelis", "Israelis Hold'em"):
            self.assertIn(label, page)
        self.assertEqual(page.count('data-readiness="'), 4)
        self.assertIn("cup is running. Changing your skills now disqualifies you.", page)
        with mock.patch("apps.games.bot_runner._broadcast_game_over"):
            s.edit_skills(0)
        page = " ".join(client.get(reverse("users:profile")).content.decode().split())
        self.assertIn("You were disqualified from chess cup because you changed your skills during the tournament.", page)
        self.assertIn("Your skills changed.", page)
