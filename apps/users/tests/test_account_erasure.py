"""Erasing a whole account deletes its fighters, versions and skill files, but keeps every match it played."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.games.models import Game
from apps.skills import fighters
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.tests.support import THEIRS, queue_challenge
from apps.skills.service import run_match_now
from apps.skills.tests.test_fighters import loadout
from apps.tournaments.models import Match, Tournament
from apps.users.deleted import DELETED_USERNAME, get_deleted_user
from apps.users.erasure import erase_account

User = get_user_model()


class AccountErasureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.leaving = User.objects.create_user("leaving", password="pw", ai_name="Leave Owl")
        cls.staying = User.objects.create_user("staying", password="pw", ai_name="Stay Owl")

    def played_games(self, rated=False):
        won = Game.objects.create(
            white=self.leaving, black=self.staying, winner=self.leaving, status=Game.Status.WHITE_WINS,
            result="1-0", move_list=["e2e4", "e7e5"], is_guest_game=not rated)      # unrated unless asked: no rating side effects
        lost = Game.objects.create(
            white=self.staying, black=self.leaving, winner=self.staying, status=Game.Status.WHITE_WINS,
            result="1-0", move_list=["d2d4"], is_guest_game=not rated)
        return won, lost

    def test_every_game_and_tournament_match_survives_and_shows_the_deleted_user(self):
        won, lost = self.played_games()
        tournament = Tournament.objects.create(
            name="T", type=Tournament.Type.GAUNTLET, game_type="chess", status=Tournament.Status.OPEN,
            start_time=timezone.now(), capacity=4, rounds_total=2, current_round=0)
        bracket = Match.objects.create(tournament=tournament, round_num=1, player1=self.leaving,
                                       player2=self.staying, winner=self.leaving, result="1-0",
                                       match_status=Match.MatchStatus.COMPLETED)

        erase_account(self.leaving)

        self.assertFalse(User.objects.filter(username="leaving").exists())
        ghost = User.objects.get(username=DELETED_USERNAME)
        self.assertFalse(ghost.is_active)
        self.assertFalse(ghost.has_usable_password())
        self.assertEqual(Game.objects.count(), 2)
        won.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual((won.white, won.black, won.winner), (ghost, self.staying, ghost))
        self.assertEqual((lost.white, lost.black, lost.winner), (self.staying, ghost, self.staying))
        self.assertEqual(won.move_list, ["e2e4", "e7e5"])
        bracket.refresh_from_db()
        self.assertEqual((bracket.player1, bracket.player2, bracket.winner), (ghost, self.staying, ghost))

    def test_the_opponent_still_sees_the_history_and_replays(self):
        won, lost = self.played_games(rated=True)
        erase_account(self.leaving)
        self.client.force_login(self.staying)
        for game in (won, lost):
            data = self.client.get(reverse("users:game_moves", args=[game.pk])).json()
            self.assertIn(DELETED_USERNAME, (data["white"], data["black"]))
            self.assertEqual(self.client.get(reverse("games:game_detail", args=[game.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("users:profile")).status_code, 200)
        days = self.client.get(reverse("users:activity_heatmap")).json()["days"]
        opponents = [game["opponent"] for day in days for game in day["games"]]
        self.assertEqual(opponents, [DELETED_USERNAME, DELETED_USERNAME])

    def test_the_deleted_user_is_one_shared_account_and_two_erasures_keep_all_games(self):
        also_leaving = User.objects.create_user("also_leaving", password="pw")
        Game.objects.create(white=self.leaving, black=also_leaving, status=Game.Status.DRAW, result="1/2-1/2",
                            is_guest_game=True)
        erase_account(self.leaving)
        erase_account(also_leaving)
        self.assertEqual(User.objects.filter(username=DELETED_USERNAME).count(), 1)
        game = Game.objects.get()
        self.assertEqual((game.white, game.black), (get_deleted_user(), get_deleted_user()))

    def test_fighters_versions_and_skill_files_go_but_matches_between_fighters_stay(self):
        mine, _ = fighters.create_fighter(self.leaving, loadout("Leaver"))
        fighters.save_version(mine, loadout("Leaver", weight=7), editor=self.leaving)
        filed, _ = fighters.save_to_slot(self.leaving, loadout("Filed", game="breakthrough"),
                                         source=SkillFighter.Source.FILE)
        theirs, _ = fighters.create_fighter(self.staying, THEIRS)
        match = run_match_now(queue_challenge(self, mine, theirs).pk)
        self.assertEqual(match.status, SkillMatch.Status.FINISHED)
        ids = [mine.pk, filed.pk]

        erase_account(self.leaving)

        self.assertFalse(SkillFighter.objects.filter(pk__in=ids).exists())
        self.assertFalse(SkillFighterVersion.objects.filter(fighter_id__in=ids).exists())
        self.assertTrue(SkillFighter.objects.filter(pk=theirs.pk).exists())          # the opponent's fighter is untouched
        match = SkillMatch.objects.get(pk=match.pk)
        self.assertEqual((match.status, match.owner, match.challenged_owner), (SkillMatch.Status.FINISHED, None, self.staying))
        self.assertTrue(match.moves)
        names = sorted(side["name"] for side in match.fighters)
        self.assertEqual(names, sorted([DELETED_USERNAME, "Rook Roller"]))
        self.assertTrue(all(side["loadout"] == {} for side in match.fighters if side["name"] == DELETED_USERNAME))

        self.client.force_login(self.staying)
        self.assertEqual(self.client.get(f"/skills/match/{match.pk}/").status_code, 200)
        body = self.client.get(f"/skills/match/{match.pk}/status/").json()
        self.assertEqual(body["state"], "done")
        self.assertIn(DELETED_USERNAME, [f["name"] for f in body["replay"]["fighters"]])

    def test_games_still_in_progress_are_closed_not_deleted(self):
        waiting = Game.objects.create(white=self.leaving, status=Game.Status.WAITING)
        ongoing = Game.objects.create(white=self.leaving, black=self.staying, status=Game.Status.ONGOING)
        erase_account(self.leaving)
        self.assertEqual(Game.objects.filter(pk__in=[waiting.pk, ongoing.pk]).count(), 2)
        self.assertEqual(set(Game.objects.values_list("status", flat=True)), {Game.Status.ABORTED})

    def test_the_privacy_page_erases_through_the_same_path(self):
        self.played_games()
        fighters.create_fighter(self.leaving, loadout("Gone"))
        self.client.force_login(self.leaving)
        self.client.post(reverse("users:gdpr_delete"))
        self.assertFalse(User.objects.filter(username="leaving").exists())
        self.assertFalse(SkillFighter.objects.exists())
        self.assertEqual(Game.objects.count(), 2)

    def test_the_account_erasure_is_the_only_way_versions_go(self):
        fighter, version = fighters.create_fighter(self.staying, loadout("Stays"))
        with self.assertRaises(ValueError):
            version.delete()
        with self.assertRaises(ValueError):
            SkillFighterVersion.objects.filter(pk=version.pk).delete()
        with self.assertRaises(ValueError):
            fighter.delete()
        erase_account(self.leaving)
        self.assertTrue(SkillFighterVersion.objects.filter(pk=version.pk).exists())
