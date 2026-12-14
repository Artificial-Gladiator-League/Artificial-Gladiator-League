import json
import os
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.games.models import Game
from apps.skills import fighters, presets, service
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.service import fighter_snapshot, run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import CHESS_FIGHTER, NEW, form
from apps.skills.validation import GameNotEnabled
from apps.tournaments.models import TournamentParticipant

FIGHT = "/skills/fight/"
LIST = "/skills/"
FAIL_TEXT = "The fight didn't finish. Try again."
Status = SkillMatch.Status


def page_url(match):
    return f"/skills/match/{match.pk}/"


def status_url(match):
    return f"/skills/match/{match.pk}/status/"


def again_url(match):
    return f"/skills/match/{match.pk}/again/"


class FightTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.fighter, _ = fighters.create_fighter(self.owner, CHESS_FIGHTER)
        self.client.force_login(self.owner)

    def start(self, client=None, **data):
        """Post a fight without a worker: the match stays queued, as it does until a worker picks it up."""
        data.setdefault("fighter", self.fighter.pk)
        data.setdefault("opponent", "sparring")
        with mock.patch("apps.skills.tasks.run_skill_match.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = (client or self.client).post(FIGHT, data)
        return response, delay

    def raw_match(self, status, owner=None, names=("Queen Hunter", "Sparring Partner"), **extra):
        sides = [fighter_snapshot(CHESS_FIGHTER), fighter_snapshot(presets.sparring_bot("chess"), "sparring")]
        for side, name in zip(sides, names):
            side["name"] = name
        return SkillMatch.objects.create(owner=owner, game="chess", status=status, seed="s", fighters=sides,
                                         error="Traceback: secret detail", **extra)


class FightRunsThroughStartFightTests(FightTestCase):
    def test_fight_now_goes_through_start_fight_and_the_worker_plays_it(self):
        with mock.patch("apps.skills.views.service.start_fight", wraps=service.start_fight) as start:
            response, delay = self.start(opponent="fortress")
        start.assert_called_once()
        self.assertEqual(start.call_args.args[1], "chess")
        match = SkillMatch.objects.get()
        self.assertRedirects(response, page_url(match), fetch_redirect_response=False)
        # The request only queued it: nothing was played yet.
        delay.assert_called_once_with(match.pk)
        self.assertEqual((match.status, match.moves, match.owner), (Status.QUEUED, [], self.owner))
        self.assertEqual([(s["name"], s["kind"]) for s in match.fighters],
                         [("Queen Hunter", "fighter"), ("Fortress", "ready")])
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

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=10)
    def test_every_opponent_choice_can_be_fought(self):
        for key, _label in presets.opponent_choices("chess"):
            self.start(opponent=key)
        self.assertEqual(SkillMatch.objects.count(), 4)
        self.assertEqual(sorted(m.fighters[1]["name"] for m in SkillMatch.objects.all()),
                         ["Berserker", "Fortress", "Sparring Partner", "Squeezer"])

    def test_an_unknown_opponent_is_refused(self):
        response, _ = self.start(opponent="stockfish")
        self.assertContains(response, "Pick who your fighter will face.", status_code=400)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_rematch_uses_the_same_fighters_a_new_seed_and_the_other_colours(self):
        response, _ = self.start()
        first = SkillMatch.objects.get()
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(again_url(first))
        second = SkillMatch.objects.exclude(pk=first.pk).get()
        self.assertRedirects(response, page_url(second), fetch_redirect_response=False)
        self.assertEqual([s["name"] for s in second.fighters], ["Sparring Partner", "Queen Hunter"])
        self.assertEqual([s["sha256"] for s in second.fighters], [s["sha256"] for s in reversed(first.fighters)])
        self.assertNotEqual(second.seed, first.seed)
        self.assertEqual(second.owner, self.owner)

    def test_change_a_skill_opens_the_saved_fighter_or_the_builder_when_it_is_gone(self):
        self.start()
        match = SkillMatch.objects.get()
        self.assertContains(self.client.get(page_url(match)), f"/skills/{self.fighter.pk}/edit/")
        fighters.delete_fighter(self.fighter, user=self.owner)
        page = self.client.get(page_url(match))
        self.assertContains(page, f"{NEW}?from={match.pk}")
        builder_page = self.client.get(f"{NEW}?from={match.pk}")
        self.assertContains(builder_page, 'value="Queen Hunter"')
        self.assertContains(builder_page, 'name="w__capture_value"')

    def test_my_fighters_and_the_edit_page_offer_fight_now(self):
        for url in (LIST, f"/skills/{self.fighter.pk}/edit/"):
            body = self.client.get(url).content.decode()
            self.assertIn("Fight now", body, url)
            for name in ("Sparring Partner", "Berserker", "Fortress", "Squeezer"):
                self.assertIn(name, body, url)


@override_settings(SKILLS_ENABLED_GAMES=["chess"])      # these tests need games that are switched off
class DisabledGameTests(FightTestCase):
    def test_start_fight_refuses_a_game_that_is_not_enabled(self):
        pair = [presets.ready_fighters("breakthrough")[0], presets.sparring_bot("breakthrough")]
        with self.assertRaises(GameNotEnabled):
            service.start_fight(self.owner, "breakthrough", pair)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_the_pages_refuse_a_game_that_is_not_enabled(self):
        with override_settings(SKILLS_ENABLED_GAMES=["breakthrough"]):
            self.assertEqual(self.start()[0].status_code, 404)
        response, _ = self.start(self.client, game="israelis", opponent="sparring", fighter="")
        self.assertContains(response, "This game is not open yet", status_code=400)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_match_of_a_game_that_is_closed_later_cannot_be_opened(self):
        self.start()
        match = SkillMatch.objects.get()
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
            self.assertContains(page, ">Retry<")
            self.assertNotContains(page, "secret detail")
            self.assertNotContains(page, "Traceback")

    def test_a_worker_crash_ends_as_the_friendly_failure(self):
        self.start()
        match = SkillMatch.objects.get()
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

    def test_retry_runs_it_again_with_the_same_colours(self):
        failed = self.raw_match(Status.FAILED, owner=self.owner)
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(again_url(failed), {"same_colours": "1"})
        retry = SkillMatch.objects.exclude(pk=failed.pk).get()
        self.assertEqual([s["name"] for s in retry.fighters], ["Queen Hunter", "Sparring Partner"])
        self.assertEqual(retry.status, Status.QUEUED)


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
            self.assertEqual(client.post(again_url(match)).status_code, 404)
            self.assertEqual(client.get(f"{NEW}?from={match.pk}").status_code, 404)

    def test_an_unsaved_guest_fight_belongs_to_that_guests_session(self):
        guest = Client()
        response, _ = self.start(guest, fighter="", **form())
        match = SkillMatch.objects.get()
        self.assertIsNone(match.owner)
        self.assertEqual(guest.get(page_url(match)).status_code, 200)
        self.assertEqual(guest.get(status_url(match)).status_code, 200)
        for other in (Client(), self.client):
            self.assertEqual(other.get(page_url(match)).status_code, 404)
            self.assertEqual(other.get(status_url(match)).status_code, 404)
        stranger = Client()
        stranger.force_login(self.other)
        self.assertEqual(stranger.get(page_url(match)).status_code, 404)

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

    def test_a_guest_can_build_and_fight_an_unsaved_fighter_but_not_save_it(self):
        self.assertContains(self.guest.get(NEW), "Fight now")
        response, delay = self.start(self.guest, fighter="", **form(), opponent="berserker")
        match = SkillMatch.objects.get()
        self.assertRedirects(response, page_url(match), fetch_redirect_response=False)
        delay.assert_called_once()
        self.assertEqual(match.fighters[0]["kind"], "fighter")

        before = SkillFighter.objects.count()
        saving = self.guest.post(NEW, form())
        self.assertEqual(saving.status_code, 302)
        self.assertIn("/users/login/", saving["Location"])
        self.assertEqual(SkillFighter.objects.count(), before)
        self.assertEqual(self.guest.post(FIGHT, {"fighter": self.fighter.pk, "opponent": "sparring"}).status_code, 404)
        for url in (LIST, f"/skills/{self.fighter.pk}/edit/", f"/skills/{self.fighter.pk}/delete/"):
            self.assertEqual(self.guest.get(url).status_code, 302, url)

    def test_an_invalid_guest_fighter_is_not_fought(self):
        response, _ = self.start(self.guest, fighter="", **form(name="", skills={}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_signed_in_user_must_save_before_fighting_from_the_builder(self):
        response, _ = self.start(fighter="", **form())
        self.assertContains(response, "Save your fighter first", status_code=400)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_guest_who_signs_up_can_save_the_fighter_they_fought_with(self):
        self.start(self.guest, fighter="", **form(name="Guest Hero"))
        self.assertFalse(SkillFighter.objects.filter(name="Guest Hero").exists())
        newcomer = get_user_model().objects.create_user("newcomer", password="pw")
        self.guest.force_login(newcomer)
        # Until the new account chooses its gladiator name, it cannot keep a fighter.
        self.assertRedirects(self.guest.post("/skills/keep/"), "/users/profile/gladiator-name/?next=%2Fskills%2F",
                             fetch_redirect_response=False)
        self.assertFalse(SkillFighter.objects.filter(owner=newcomer).exists())
        self.give_name(newcomer, "Newcomer Hero")
        self.assertContains(self.guest.get(LIST), "Save Guest Hero")
        response = self.guest.post("/skills/keep/")
        self.assertRedirects(response, LIST, fetch_redirect_response=False)
        saved = SkillFighter.objects.get(owner=newcomer)
        self.assertEqual((saved.owner, saved.name), (newcomer, "Newcomer Hero"))   # it takes the gladiator name
        self.assertNotContains(self.guest.get(LIST), "Save Guest Hero")

    def test_a_visitor_cannot_use_the_keep_button(self):
        self.assertEqual(self.guest.post("/skills/keep/").status_code, 302)

    def test_the_pending_fighter_name_is_escaped(self):
        session = self.client.session
        session["skills_guest_fighter"] = {**CHESS_FIGHTER, "name": "<script>alert(1)</script>"}
        session.save()
        body = self.client.get(LIST).content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_a_guest_account_reaches_only_the_pages_needed_to_try_a_fight(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        client = Client()
        client.force_login(account)
        self.assertEqual(client.get(NEW).status_code, 200)
        response, _ = self.start(client, fighter="", **form())
        match = SkillMatch.objects.get()
        self.assertRedirects(response, page_url(match), fetch_redirect_response=False)
        self.assertEqual(client.get(page_url(match)).status_code, 200)
        self.assertEqual(client.get(status_url(match)).status_code, 200)
        # Everything else under /skills/ stays closed, and saving is refused.
        for url in (LIST, "/skills/chess/instructions.txt", f"/skills/{self.fighter.pk}/edit/",
                    f"/skills/{self.fighter.pk}/delete/"):
            self.assertEqual(client.get(url).status_code, 403, url)
        for url in ("/skills/ai/", "/skills/upload/", "/skills/keep/", f"/skills/{self.fighter.pk}/edit/"):
            self.assertEqual(client.post(url, form()).status_code, 403, url)
        self.assertEqual(client.post(NEW, form()).status_code, 403)
        self.assertEqual(SkillFighter.objects.count(), 1)
        self.assertEqual(client.post(FIGHT, {"fighter": self.fighter.pk, "opponent": "sparring"}).status_code, 404)

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_a_guest_account_cannot_save_even_if_the_page_is_reached_directly(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        with self.assertRaises(fighters.NotAllowed):
            fighters.create_fighter(account, CHESS_FIGHTER)


class RateLimitTests(FightTestCase):
    @override_settings(SKILLS_RATE_LIMITS={"fight": "2/h"})
    def test_fights_are_limited_per_user(self):
        self.assertEqual([self.start()[0].status_code for _ in range(2)], [302, 302])
        response, _ = self.start()
        self.assertContains(response, "You are starting fights too quickly", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 2)
        other = Client()
        other.force_login(self.other)
        other_fighter, _ = fighters.create_fighter(self.other, CHESS_FIGHTER)
        self.assertEqual(self.start(other, fighter=other_fighter.pk)[0].status_code, 302)

    @override_settings(SKILLS_RATE_LIMITS={"fight_guest": "2/h"})
    def test_guests_cannot_dodge_the_limit_with_a_forged_forwarded_header(self):
        """No trusted proxy header is configured, so X-Forwarded-For is ignored and REMOTE_ADDR counts."""
        def guest_fight(forged):
            guest = Client(REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR=forged, HTTP_CF_CONNECTING_IP=forged)
            return self.start(guest, fighter="", **form())[0].status_code
        self.assertEqual([guest_fight("1.1.1.1"), guest_fight("2.2.2.2")], [302, 302])
        self.assertEqual(guest_fight("3.3.3.3"), 429)

    @override_settings(SKILLS_RATE_LIMITS={"fight_guest": "1/h"}, TRUSTED_PROXY_HEADER="CF-Connecting-IP")
    def test_behind_a_configured_proxy_the_real_client_address_is_used_and_a_forged_one_is_not(self):
        def guest_fight(real, forged_xff="9.9.9.9", proxy="10.0.0.9"):
            guest = Client(REMOTE_ADDR=proxy, HTTP_X_FORWARDED_FOR=forged_xff, HTTP_CF_CONNECTING_IP=real)
            return self.start(guest, fighter="", **form())[0].status_code
        # Two people behind the same proxy each get their own limit.
        self.assertEqual([guest_fight("1.1.1.1"), guest_fight("2.2.2.2")], [302, 302])
        self.assertEqual(guest_fight("1.1.1.1", forged_xff="8.8.8.8"), 429)
        # A header that is not an address is ignored: they all share the proxy's address instead.
        self.assertEqual(guest_fight("not-an-ip"), 302)
        self.assertEqual(guest_fight("also not an ip"), 429)

    @override_settings(SKILLS_RATE_LIMITS={"fight_guest": "2/h"})
    def test_guest_fights_are_limited_per_ip_address(self):
        def guest_fight(ip):
            return self.start(Client(REMOTE_ADDR=ip), fighter="", **form())[0].status_code
        self.assertEqual([guest_fight("10.0.0.1") for _ in range(2)], [302, 302])
        self.assertEqual(guest_fight("10.0.0.1"), 429)
        self.assertEqual(guest_fight("10.0.0.2"), 302)
        # The guest limit does not apply to signed-in users.
        self.assertEqual(self.start()[0].status_code, 302)

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=1)
    def test_only_so_many_fights_can_wait_at_once(self):
        self.assertEqual(self.start()[0].status_code, 302)
        response, _ = self.start()
        self.assertContains(response, "You already have 1 fights waiting", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 1)

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=1)
    def test_a_guest_cannot_queue_more_than_the_limit_either(self):
        guest = Client()
        self.assertEqual(self.start(guest, fighter="", **form())[0].status_code, 302)
        response, _ = self.start(guest, fighter="", **form())
        self.assertContains(response, "fights waiting", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 1)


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
