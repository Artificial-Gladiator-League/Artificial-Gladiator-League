import json
import os
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.games.models import Game
from apps.skills import fighters, service
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.service import fighter_snapshot, run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import CHESS_FIGHTER, NEW, form
from apps.skills.validation import GameNotEnabled
from apps.skills.tests import samples
from apps.tournaments.models import TournamentParticipant

LIST = "/skills/"
FAIL_TEXT = "The fight didn't finish. Try again."
Status = SkillMatch.Status


def page_url(match):
    return f"/skills/match/{match.pk}/"


def status_url(match):
    return f"/skills/match/{match.pk}/status/"


class FightTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.fighter, _ = fighters.create_fighter(self.owner, CHESS_FIGHTER)
        self.client.force_login(self.owner)

    def start(self, owner=None, fighter=None):
        """Queue a fight without a worker: the match stays queued, as it does until a worker picks it up."""
        pair = [CHESS_FIGHTER, samples.opponent("chess")]
        with mock.patch("apps.skills.tasks.run_skill_match.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                match = service.start_fight(owner or self.owner, "chess", pair, fighter_ids=((fighter or self.fighter).pk, None))
        return match, delay

    def raw_match(self, status, owner=None, names=("Queen Hunter", "Test Opponent"), **extra):
        # The second side has kind "sparring" like the fights saved before the ready-made fighters were removed.
        sides = [fighter_snapshot(CHESS_FIGHTER), fighter_snapshot(samples.opponent("chess"), "sparring")]
        for side, name in zip(sides, names):
            side["name"] = name
        return SkillMatch.objects.create(owner=owner, game="chess", status=status, seed="s", fighters=sides,
                                         error="Traceback: secret detail", **extra)


class FightRunsThroughStartFightTests(FightTestCase):
    def test_the_worker_plays_a_queued_fight_and_the_page_shows_it(self):
        match, delay = self.start()
        delay.assert_called_once_with(match.pk)
        self.assertEqual((match.status, match.moves, match.owner), (Status.QUEUED, [], self.owner))
        self.assertEqual([(s["name"], s["kind"]) for s in match.fighters],
                         [("Queen Hunter", "fighter"), ("Test Opponent", "fighter")])
        self.assertEqual(match.fighters[0]["fighter_id"], self.fighter.pk)

        self.assertContains(self.client.get(page_url(match)), "Getting ready...")
        self.assertEqual(self.client.get(status_url(match)).json(), {"state": "waiting"})

        SkillMatch.objects.filter(pk=match.pk).update(seed="fixed")
        run_match_now(match.pk)
        body = self.client.get(status_url(match)).json()
        self.assertEqual(body["state"], "done")
        replay = body["replay"]
        self.assertTrue(replay["moves"])
        self.assertIn(replay["outcome"]["kind"], ("win", "loss", "draw"))
        self.assertTrue(replay["outcome"]["detail"])
        self.assertTrue(any(m["text"].startswith("Turn ") and "Queen Hunter" in m["text"] and "(" in m["text"]
                            for m in replay["messages"]))
        self.assertEqual([c["rule"] for c in replay["cards"][0]], ["capture_value", "give_check"])
        self.assertNotIn("loadout", json.dumps(body))

    def test_fights_against_the_former_ready_made_fighters_stay_readable(self):
        match = self.raw_match(Status.QUEUED, owner=self.owner)
        run_match_now(match.pk)
        self.assertEqual(self.client.get(page_url(match)).status_code, 200)
        body = self.client.get(status_url(match)).json()
        self.assertEqual(body["state"], "done")
        self.assertEqual([c["rule"] for c in body["replay"]["cards"][1]][:1], ["capture_value"])

    def test_the_fight_now_rematch_and_keep_pages_are_gone(self):
        match, _ = self.start()
        for url in ("/skills/fight/", f"/skills/match/{match.pk}/again/", "/skills/keep/"):
            self.assertEqual(self.client.post(url, {"fighter": self.fighter.pk}).status_code, 404, url)

    def test_change_a_skill_opens_the_saved_fighter_or_the_builder_when_it_is_gone(self):
        match, _ = self.start()
        self.assertContains(self.client.get(page_url(match)), f"/skills/{self.fighter.pk}/edit/")
        fighters.delete_fighter(self.fighter, user=self.owner)
        page = self.client.get(page_url(match))
        self.assertContains(page, f'href="{NEW}"')
        self.assertNotContains(page, "/edit/")

    def test_my_fighters_and_the_edit_page_offer_no_fight_now(self):
        for url in (LIST, f"/skills/{self.fighter.pk}/edit/", NEW, "/users/profile/?tab=fighters"):
            body = self.client.get(url).content.decode()
            self.assertNotIn("Fight now", body, url)
            for name in ("Sparring Partner", "Berserker", "Fortress", "Squeezer"):
                self.assertNotIn(name, body, url)


@override_settings(SKILLS_ENABLED_GAMES=["chess"])      # these tests need games that are switched off
class DisabledGameTests(FightTestCase):
    def test_start_fight_refuses_a_game_that_is_not_enabled(self):
        pair = [samples.fighters("breakthrough")[0], samples.opponent("breakthrough")]
        with self.assertRaises(GameNotEnabled):
            service.start_fight(self.owner, "breakthrough", pair)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_the_pages_refuse_a_game_that_is_not_enabled(self):
        self.assertRedirects(self.client.get(f"{NEW}?game=israelis"), NEW, fetch_redirect_response=False)
        response = self.client.post(NEW, {**form(), "game": "israelis"})
        self.assertContains(response, "This game is not open yet", status_code=400)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_match_of_a_game_that_is_closed_later_cannot_be_opened(self):
        match, _ = self.start()
        with override_settings(SKILLS_ENABLED_GAMES=["breakthrough"]):
            self.assertEqual(self.client.get(page_url(match)).status_code, 404)
            self.assertEqual(self.client.get(status_url(match)).status_code, 404)


class FailedFightTests(FightTestCase):
    def test_failed_and_timed_out_fights_show_the_friendly_message_and_no_internal_text(self):
        for status in (Status.FAILED, Status.TIMED_OUT):
            match = self.raw_match(status, owner=self.owner)
            self.assertEqual(self.client.get(status_url(match)).json(), {"state": "failed"})
            page = self.client.get(page_url(match))
            self.assertContains(page, FAIL_TEXT)
            self.assertNotContains(page, ">Retry<")
            self.assertNotContains(page, "secret detail")
            self.assertNotContains(page, "Traceback")

    def test_a_worker_crash_ends_as_the_friendly_failure(self):
        match, _ = self.start()
        with mock.patch("apps.skills.service.play_match", side_effect=RuntimeError("secret detail")):
            run_match_now(match.pk)
        response = self.client.get(status_url(match))
        self.assertEqual(response.json(), {"state": "failed"})
        self.assertNotContains(response, "secret detail")

    def test_a_fight_nobody_picked_up_stops_waiting(self):
        fresh = self.raw_match(Status.QUEUED, owner=self.owner)
        stale = self.raw_match(Status.QUEUED, owner=self.owner)
        SkillMatch.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(self.client.get(status_url(fresh)).json(), {"state": "waiting"})
        self.assertEqual(self.client.get(status_url(stale)).json(), {"state": "failed"})

class ReplayAccessTests(FightTestCase):
    def test_only_the_person_who_fought_can_open_a_replay(self):
        match = self.raw_match(Status.FINISHED, owner=self.owner)
        for suffix in (page_url, status_url):
            self.assertEqual(self.client.get(suffix(match)).status_code, 200)
        stranger = Client()
        stranger.force_login(self.other)
        for client in (stranger, Client()):
            self.assertEqual(client.get(page_url(match)).status_code, 404)
            self.assertEqual(client.get(status_url(match)).status_code, 404)

    def test_a_fight_with_no_owner_cannot_be_opened_by_anyone(self):
        """Fights an old guest started have no owner; they stay in the database but nobody can open them."""
        match = self.raw_match(Status.FINISHED, owner=None)
        stranger = Client()
        stranger.force_login(self.other)
        for client in (Client(), self.client, stranger):
            self.assertEqual(client.get(page_url(match)).status_code, 404)
            self.assertEqual(client.get(status_url(match)).status_code, 404)

    def test_a_replay_that_does_not_exist_is_a_404(self):
        self.assertEqual(self.client.get("/skills/match/999999/").status_code, 404)

    def test_names_are_escaped_on_the_fight_page(self):
        match = self.raw_match(Status.FINISHED, owner=self.owner,
                               names=("<script>alert(1)</script>", "<img src=x onerror=alert(2)>"))
        body = self.client.get(page_url(match)).content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; vs &lt;img src=x onerror=alert(2)&gt;", body)


class GuestTests(FightTestCase):
    def setUp(self):
        super().setUp()
        self.guest = Client()

    def test_a_visitor_cannot_save_or_fight(self):
        before = SkillFighter.objects.count()
        saving = self.guest.post(NEW, form())
        self.assertEqual(saving.status_code, 302)
        self.assertIn("/users/login/", saving["Location"])
        self.assertEqual(SkillFighter.objects.count(), before)
        for url in (LIST, f"/skills/{self.fighter.pk}/edit/", f"/skills/{self.fighter.pk}/delete/"):
            self.assertEqual(self.guest.get(url).status_code, 302, url)
        self.assertEqual(self.guest.post("/skills/fight/", {"fighter": self.fighter.pk}).status_code, 404)

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_a_guest_account_reaches_only_the_guide(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        client = Client()
        client.force_login(account)
        self.assertEqual(client.get("/skills/guide/").status_code, 200)
        for url in (NEW, LIST, "/skills/chess/instructions.txt", f"/skills/{self.fighter.pk}/edit/",
                    f"/skills/{self.fighter.pk}/delete/"):
            self.assertEqual(client.get(url).status_code, 403, url)
        for url in ("/skills/ai/", "/skills/upload/", "/skills/files/upload/", NEW, f"/skills/{self.fighter.pk}/edit/"):
            self.assertEqual(client.post(url, form()).status_code, 403, url)
        self.assertEqual(SkillFighter.objects.count(), 1)

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_a_guest_account_cannot_save_even_if_the_page_is_reached_directly(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        with self.assertRaises(fighters.NotAllowed):
            fighters.create_fighter(account, CHESS_FIGHTER)


class RateLimitTests(FightTestCase):
    @override_settings(SKILLS_MAX_QUEUED_PER_USER=1)
    def test_only_so_many_fights_can_wait_at_once(self):
        self.start()
        with self.assertRaises(service.TooManyQueued) as caught:
            self.start()
        self.assertIn("You already have 1 fights waiting", str(caught.exception))
        self.assertEqual(SkillMatch.objects.count(), 1)
        other_fighter, _ = fighters.create_fighter(self.other, CHESS_FIGHTER)
        self.start(owner=self.other, fighter=other_fighter)         # another user is not affected
        self.assertEqual(SkillMatch.objects.count(), 2)


class SkillMatchesStayApartTests(FightTestCase):
    def test_a_finished_skill_match_never_changes_ratings_or_enters_a_tournament(self):
        user = self.owner
        before = (user.elo, user.elo_chess, user.wins, user.losses, user.draws, user.total_games)
        self.start()
        run_match_now(SkillMatch.objects.get().pk)
        self.assertEqual(SkillMatch.objects.get().status, Status.FINISHED)
        user.refresh_from_db()
        self.assertEqual((user.elo, user.elo_chess, user.wins, user.losses, user.draws, user.total_games), before)
        self.assertEqual(Game.objects.count(), 0)
        self.assertEqual(TournamentParticipant.objects.count(), 0)

    def test_games_tournaments_and_core_reach_fighters_only_through_the_three_live_modules(self):
        """Live games may use a user's fighter (choice, live, gate) but never skill matches, and nothing else of
        the skills app, so a skill fight can still never change a rating or enter a tournament."""
        import re

        allowed = {"choice", "live", "gate"}
        apps_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for package in ("games", "tournaments", "core"):
            for folder, _dirs, files in os.walk(os.path.join(apps_dir, package)):
                for name in files:
                    if name.endswith(".py") and "tests" not in folder and "migrations" not in folder:
                        with open(os.path.join(folder, name), encoding="utf-8", errors="ignore") as handle:
                            source = handle.read()
                        where = f"{package}/{name}"
                        self.assertNotIn("SkillMatch", source, where)
                        for found in re.findall(r"apps\.skills\.(\w+)", source):
                            self.assertIn(found, allowed, where)
                        for found in re.findall(r"from apps\.skills import ([^\n]+)", source):
                            names = {part.split(" as ")[0].strip() for part in found.split(",")}
                            self.assertLessEqual(names, allowed, where)
