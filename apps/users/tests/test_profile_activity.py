"""The Activity calendar and replays show the games of the profile's owner, never of whoever is looking."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.games.models import Game
from apps.tournaments.models import Match, Tournament

User = get_user_model()


def played(white, black, winner, **extra):
    return Game.objects.create(white=white, black=black, winner=winner, status=Game.Status.WHITE_WINS,
                               result="1-0", move_list=["e2e4", "e7e5"], is_guest_game=False, **extra)


class OtherProfileActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="pw", ai_name="Owner Owl")
        cls.viewer = User.objects.create_user("viewer", password="pw", ai_name="Viewer Owl")
        cls.rival = User.objects.create_user("rival", password="pw", ai_name="Rival Owl")
        cls.guest = User.objects.create_user("guesty", password="pw", is_guest=True)
        cls.theirs = played(cls.rival, cls.owner, cls.rival)          # owner played black
        cls.mine = played(cls.viewer, cls.rival, cls.viewer)          # the viewer's own game, not the owner's
        cls.private = Game.objects.create(white=cls.owner, black=cls.rival, status=Game.Status.WHITE_WINS,
                                          result="1-0", move_list=["d2d4"], is_guest_game=True)

    def setUp(self):
        self.client.force_login(self.viewer)

    def days(self, **params):
        data = self.client.get(reverse("users:activity_heatmap"), params).json()
        return [game for day in data["days"] for game in day["games"]]

    def test_the_calendar_lists_the_owners_games_not_the_viewers(self):
        games = self.days(user="owner")
        self.assertEqual([(g["id"], g["opponent"], g["played_as"]) for g in games], [(self.theirs.pk, "rival", "black")])
        self.assertEqual([g["id"] for g in self.days()], [self.mine.pk])        # no ?user= means the viewer's own

    def test_the_public_profile_page_asks_for_the_owner_and_counts_their_games(self):
        page = self.client.get(reverse("users:public_profile", args=["owner"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "const PROFILE_OWNER = 'owner'")
        chess = next(s for s in page.context["game_type_stats"] if s["game_type"] == "chess")
        self.assertEqual((chess["overall"]["wins"], chess["overall"]["losses"]), (0, 1))

    def test_a_replay_is_seen_from_the_owners_side_and_hides_nothing_new(self):
        data = self.client.get(reverse("users:game_moves", args=[self.theirs.pk]), {"user": "owner"}).json()
        self.assertEqual((data["white"], data["black"], data["user_color"]), ("rival", "owner", "black"))
        self.assertEqual(self.client.get(reverse("users:game_moves", args=[self.theirs.pk])).json()["user_color"], "black")

    def test_a_game_the_viewer_may_not_open_is_not_served(self):
        self.assertEqual(self.client.get(reverse("users:game_moves", args=[self.private.pk]), {"user": "owner"}).status_code, 404)
        self.assertEqual(self.private.pk in [g["id"] for g in self.days(user="owner")], False)

    def test_guests_erased_accounts_and_unknown_names_have_no_calendar(self):
        for name in ("guesty", "Deleted user", "nobody"):
            self.assertEqual(self.client.get(reverse("users:activity_heatmap"), {"user": name}).status_code, 404, name)

class OtherProfileTournamentMatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="pw", ai_name="Owner Owl")
        cls.viewer = User.objects.create_user("viewer", password="pw", ai_name="Viewer Owl")
        cls.rival = User.objects.create_user("rival", password="pw", ai_name="Rival Owl")
        cls.tournament = Tournament.objects.create(
            name="Open", type=Tournament.Type.GAUNTLET, game_type="chess", status=Tournament.Status.OPEN,
            start_time=timezone.now(), capacity=4, rounds_total=2, current_round=0)

    def match(self, guest_game):
        match = Match.objects.create(tournament=self.tournament, round_num=1, player1=self.owner, player2=self.rival,
                                     winner=self.owner, result="1-0", match_status=Match.MatchStatus.COMPLETED)
        Game.objects.create(white=self.owner, black=self.rival, winner=self.owner, status=Game.Status.WHITE_WINS,
                            result="1-0", move_list=["e2e4"], is_guest_game=guest_game, is_tournament_game=True, tournament_match=match)
        return match

    def calendar(self):
        self.client.force_login(self.viewer)
        data = self.client.get(reverse("users:activity_heatmap"), {"user": "owner"}).json()
        return [g for day in data["days"] for g in day["games"]]

    def test_a_match_the_viewer_may_open_is_listed_and_replayable(self):
        match = self.match(guest_game=False)
        self.assertEqual([(g["type"], g["id"], g["tournament"]) for g in self.calendar()], [("match", match.pk, "Open")])
        replay = self.client.get(reverse("users:match_moves", args=[match.pk]), {"user": "owner"}).json()
        self.assertEqual((replay["white"], replay["user_color"]), ("owner", "white"))

    def test_a_match_the_viewer_may_not_open_is_neither_listed_nor_replayable(self):
        match = self.match(guest_game=True)
        self.assertEqual(self.calendar(), [])
        self.assertEqual(self.client.get(reverse("users:match_moves", args=[match.pk]), {"user": "owner"}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(len([g for day in self.client.get(reverse("users:activity_heatmap")).json()["days"]
                              for g in day["games"]]), 1)       # the owner still sees their own