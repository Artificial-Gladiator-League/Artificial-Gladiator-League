"""Quick Challenge: a link match for two browser sessions. No accounts, no records, never rated."""
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import QuerySet
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.games.models import Game
from apps.skills import conf, quick, registry, service, views
from apps.skills.models import (QuickChallenge, SkillFighter, SkillFighterVersion, SkillMatch, SkillQualification,
                                SkillQualifiedFight)
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_holdem_leaks import payload_leaks
from apps.users import guest_middleware
from apps.users.instant import _create_instant_guest

State = QuickChallenge.State
GAMES = [game for game, _ in quick.playable_games()]


def form(game, name="", rules=None, weight=5, **extra):
    """A builder form post: ``rules`` are the rule names that are ticked."""
    rules = list(registry.catalog(game))[:2] if rules is None else rules
    post = {"name": name, "skill": list(rules), **extra}
    post.update({f"w__{rule}": str(weight) for rule in rules})
    return post


def token_of(response):
    return response["Location"].rstrip("/").rsplit("/", 1)[-1]


class QuickCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.creator, self.friend = Client(), Client()

    def url(self, name, token=None):
        return reverse(f"skills:{name}", args=[token] if token else [])

    def start(self, client=None, game="chess"):
        response = (client or self.creator).post(self.url("quick_start"), {"game": game})
        self.assertEqual(response.status_code, 302, response.content[:300])
        return token_of(response)

    def row(self, token):
        return QuickChallenge.objects.get(token=token)

    def accept(self, token, client=None):
        return (client or self.friend).post(self.url("quick_accept", token))

    def build(self, token, post, client):
        return client.post(self.url("quick_build", token), post)

    def status(self, token, client):
        return client.get(self.url("quick_status", token))

    def make_match(self, game="chess", creator_post=None, friend_post=None, run=True):
        """Both players go through every step. Returns the token."""
        token = self.start(game=game)
        self.assertEqual(self.build(token, creator_post or form(game, "Anna"), self.creator).status_code, 302)
        self.assertEqual(self.accept(token).status_code, 302)
        with self.captureOnCommitCallbacks(execute=run):
            self.assertEqual(self.build(token, friend_post or form(game, "Ben"), self.friend).status_code, 302)
        return token

    def expire(self, token, **fields):
        QuickChallenge.objects.filter(token=token).update(**fields)

    def past(self, seconds):
        return timezone.now() - timedelta(seconds=seconds)


class GamesTests(QuickCase):
    def test_every_game_offered_is_enabled_and_has_a_replay(self):
        self.assertTrue(GAMES)
        for game in GAMES:
            self.assertIn(game, conf.enabled_games())
            self.assertIn(game, views.REPLAY_GAMES)

    @override_settings(SKILLS_ENABLED_GAMES=["chess", "israelis"])
    def test_only_enabled_games_are_listed_and_started(self):
        page = self.creator.get(self.url("quick_home")).content.decode()
        self.assertIn('value="chess"', page)
        self.assertIn('value="israelis"', page)
        self.assertNotIn('value="breakthrough"', page)
        self.assertEqual(self.creator.post(self.url("quick_start"), {"game": "breakthrough"}).status_code, 400)
        self.assertFalse(QuickChallenge.objects.exists())

    def test_a_game_without_a_replay_page_is_not_offered(self):
        with mock.patch.object(views, "REPLAY_GAMES", ("chess",)):
            self.assertEqual([game for game, _ in quick.playable_games()], ["chess"])
            self.assertEqual(self.creator.post(self.url("quick_start"), {"game": "israelis"}).status_code, 400)

    def test_each_game_has_a_valid_default_fighter_from_its_own_cards(self):
        for game in GAMES:
            with self.subTest(game=game):
                loadout = quick.default_loadout(game, "Challenger")
                self.assertEqual(loadout["game"], game)
                self.assertTrue(conf.MIN_SKILLS <= len(loadout["skills"]) <= conf.MAX_SKILLS)
                self.assertLessEqual({s["rule"] for s in loadout["skills"]}, set(registry.catalog(game)))
                service.fighter_snapshot(loadout)

    def test_a_game_switched_off_in_the_middle_ends_the_challenge(self):
        token = self.start()
        with override_settings(SKILLS_ENABLED_GAMES=["breakthrough"]):
            self.assertEqual(self.creator.get(self.url("quick_challenge", token)).status_code, 410)
            self.assertEqual(self.build(token, form("chess"), self.creator).status_code, 302)
            self.assertEqual(self.accept(token).status_code, 410)
        self.assertEqual(self.row(token).state, State.EXPIRED)


class FullChallengeTests(QuickCase):
    def test_a_challenge_runs_to_a_result_for_every_game(self):
        for game in GAMES:
            with self.subTest(game=game):
                token = self.make_match(game)
                row = self.row(token)
                self.assertEqual(row.state, State.MATCHED)
                for client in (self.creator, self.friend):
                    body = self.status(token, client).json()
                    self.assertEqual(body["state"], "done", body)
                    self.assertEqual(body["replay"]["game"], game)
                    self.assertTrue(body["replay"]["moves"])
                    self.assertIn(body["replay"]["outcome"]["kind"], ("win", "loss", "draw"))
                    if game in ("israelis", "israelis_holdem"):
                        self.assertEqual(len(body["replay"]["frames"]), len(body["replay"]["moves"]) + 1)
                page = self.creator.get(self.url("quick_challenge", token)).content.decode()
                self.assertIn("New challenge", page)
                self.assertNotIn("My Artificial Gladiators", page)
                self.assertNotIn("Change a skill", page)

    def test_a_missing_form_means_the_default_fighters_play(self):
        for game in GAMES:
            with self.subTest(game=game):
                token = self.start(game=game)
                self.expire(token, build_deadline=self.past(60))
                self.assertEqual(self.creator.get(self.url("quick_challenge", token)).status_code, 200)
                self.assertEqual(self.accept(token).status_code, 302)
                self.expire(token, friend_deadline=self.past(60))
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.status(token, self.creator).json()["phase"], "matched")
                self.assertEqual(self.status(token, self.friend).json()["state"], "done")
                self.assertEqual(sorted(f["name"] for f in self.row(token).match.fighters), ["Challenger", "Friend"])

    def test_names_are_the_typed_ones_with_defaults_and_no_clash(self):
        token = self.make_match(creator_post=form("chess", "Anna Lee"), friend_post=form("chess", ""))
        names = {s["role"]: s["name"] for s in self.row(token).match.fighters}
        self.assertEqual(names, {"creator": "Anna Lee", "friend": "Friend"})
        token = self.make_match(creator_post=form("chess", "Sam"), friend_post=form("chess", "sam"))
        self.assertEqual({s["name"] for s in self.row(token).match.fighters}, {"Sam", "sam 2"})

    def test_a_bad_name_or_form_is_sent_back_with_the_time_still_running(self):
        token = self.start()
        for post in (form("chess", "Bad \U0001F600 name"), form("chess", "Anna", rules=[]),
                     form("chess", "Anna", weight=99)):
            response = self.build(token, post, self.creator)
            self.assertEqual(response.status_code, 400)
            self.assertContains(response, "fixing", status_code=400)
        self.assertEqual(self.row(token).state, State.BUILDING)

    def test_the_first_mover_is_random_and_each_player_is_told_their_side(self):
        seen = set()
        for pick in (0, 1):
            with mock.patch("apps.skills.service.secrets.randbelow", return_value=pick):
                token = self.make_match()
            row = self.row(token)
            seen.add(row.creator_side)
            self.assertEqual(row.match.fighters[row.creator_side]["name"], "Anna")
            self.assertEqual(self.status(token, self.creator).json()["replay"]["you"], row.creator_side)
            self.assertEqual(self.status(token, self.friend).json()["replay"]["you"], 1 - row.creator_side)
        self.assertEqual(seen, {0, 1})

    def test_the_status_is_compressed(self):
        token = self.make_match()
        response = self.creator.get(self.url("quick_status", token), HTTP_ACCEPT_ENCODING="gzip")
        self.assertEqual(response["Content-Encoding"], "gzip")

    def test_both_players_get_the_same_replay_clock(self):
        token = self.make_match()
        match = self.row(token).match
        now = match.finished_at + timedelta(seconds=30)
        clock = quick.watch_clock(match, now)
        self.assertEqual(clock["elapsed_ms"], 30000)
        self.assertEqual(clock["limit_ms"], conf.quick_replay_seconds() * 1000)
        self.assertLessEqual(clock["step_ms"] * len(match.moves), clock["limit_ms"])
        late = quick.watch_clock(match, match.finished_at + timedelta(minutes=10))
        self.assertEqual(late["elapsed_ms"], late["limit_ms"])
        body = self.status(token, self.creator).json()
        self.assertEqual(set(body["watch"]), {"elapsed_ms", "limit_ms", "step_ms"})

    def test_a_failed_match_offers_a_new_challenge(self):
        token = self.make_match()
        SkillMatch.objects.update(status=SkillMatch.Status.FAILED)
        self.assertEqual(self.status(token, self.creator).json()["state"], "failed")


class NoWorkerTests(QuickCase):
    """Redis running but no Celery worker: the match stays queued."""

    def queued_match(self):
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            return self.make_match()

    @override_settings(DEBUG=True)
    def test_in_development_the_status_poll_plays_a_match_the_worker_never_took(self):
        token = self.queued_match()
        self.assertEqual(self.status(token, self.creator).json()["state"], "waiting")
        SkillMatch.objects.update(created_at=self.past(30))
        self.assertEqual(self.status(token, self.creator).json()["state"], "done")
        self.assertEqual(self.status(token, self.friend).json()["state"], "done")

    @override_settings(DEBUG=False)
    def test_in_production_only_the_worker_plays_matches(self):
        token = self.queued_match()
        SkillMatch.objects.update(created_at=self.past(30))
        self.assertEqual(self.status(token, self.creator).json()["state"], "waiting")
        self.assertEqual(SkillMatch.objects.get().status, SkillMatch.Status.QUEUED)


class DeadlineTests(QuickCase):
    def test_a_late_creator_still_gets_a_link_with_the_default_fighter(self):
        token = self.start()
        self.expire(token, build_deadline=self.past(conf.quick_grace_seconds() + 5))
        response = self.build(token, form("chess", "Late Anna"), self.creator)
        self.assertEqual(response.status_code, 302)
        row = self.row(token)
        self.assertEqual((row.state, row.creator_loadout["name"]), (State.OPEN, "Challenger"))
        self.assertGreater(row.open_deadline, timezone.now() + timedelta(seconds=conf.quick_accept_seconds() - 5))

    def test_the_automatic_send_at_zero_uses_a_valid_form_or_else_the_default(self):
        token = self.start()
        self.build(token, form("chess", "Anna", auto="1"), self.creator)
        self.assertEqual(self.row(token).creator_loadout["name"], "Anna")
        token = self.start()
        self.assertEqual(self.build(token, form("chess", "Anna", rules=[], auto="1"), self.creator).status_code, 302)
        self.assertEqual(self.row(token).creator_loadout["name"], "Challenger")

    def test_the_form_within_the_grace_time_still_counts(self):
        token = self.start()
        self.expire(token, build_deadline=self.past(1))
        self.build(token, form("chess", "Anna"), self.creator)
        self.assertEqual(self.row(token).creator_loadout["name"], "Anna")

    def test_the_accept_clock_runs_from_the_moment_the_link_is_shown(self):
        token = self.start()
        self.assertIsNone(self.row(token).open_deadline)
        before = timezone.now()
        self.build(token, form("chess"), self.creator)
        left = (self.row(token).open_deadline - before).total_seconds()
        self.assertAlmostEqual(left, conf.quick_accept_seconds(), delta=5)

    def test_an_unaccepted_link_expires_and_cannot_be_accepted(self):
        token = self.start()
        self.build(token, form("chess"), self.creator)
        self.expire(token, open_deadline=self.past(1))
        response = self.accept(token)
        self.assertEqual(response.status_code, 410)
        self.assertEqual(self.row(token).state, State.EXPIRED)
        self.assertEqual(self.row(token).friend_hash, "")
        self.assertEqual(self.friend.get(self.url("quick_challenge", token)).status_code, 410)

    def test_the_creator_of_an_expired_link_is_offered_a_new_link_and_shiri(self):
        token = self.start(game="israelis")
        self.build(token, form("israelis"), self.creator)
        self.expire(token, open_deadline=self.past(1))
        page = self.creator.get(self.url("quick_challenge", token))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "New link for Israelis")
        self.assertContains(page, "/games/shiri/?game=israelis&amp;start=1")

    def test_the_status_poll_settles_deadlines_too(self):
        token = self.start()
        self.expire(token, build_deadline=self.past(60))
        self.assertEqual(self.status(token, self.creator).json()["phase"], "open")
        self.expire(token, open_deadline=self.past(1))
        self.assertEqual(self.status(token, self.creator).json()["phase"], "expired")

    def test_a_friend_who_does_not_build_in_time_plays_the_default_fighter(self):
        token = self.start()
        self.build(token, form("chess", "Anna"), self.creator)
        self.accept(token)
        self.expire(token, friend_deadline=self.past(1))            # inside the grace time: still building
        self.assertEqual(self.status(token, self.creator).json()["phase"], "accepted")
        self.expire(token, friend_deadline=self.past(conf.quick_grace_seconds() + 1))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.status(token, self.creator).json()["phase"], "matched")
        self.assertEqual(self.row(token).friend_loadout["name"], "Friend")

    def test_the_friends_clock_starts_at_accept_not_at_the_first_look(self):
        token = self.start()
        self.build(token, form("chess"), self.creator)
        self.friend.get(self.url("quick_challenge", token))
        self.assertIsNone(self.row(token).friend_deadline)
        self.accept(token)
        left = (self.row(token).friend_deadline - timezone.now()).total_seconds()
        self.assertAlmostEqual(left, conf.quick_build_seconds(), delta=5)


class AcceptTests(QuickCase):
    def open_link(self, game="chess"):
        token = self.start(game=game)
        self.build(token, form(game, "Anna"), self.creator)
        return token

    def test_opening_the_link_claims_nothing_and_shows_the_game(self):
        token = self.open_link("breakthrough")
        for method in (self.friend.get, self.friend.head):
            response = method(self.url("quick_challenge", token))
            self.assertEqual(response.status_code, 200)
        self.assertContains(self.friend.get(self.url("quick_challenge", token)), "Breakthrough")
        row = self.row(token)
        self.assertEqual((row.state, row.friend_hash, row.friend_deadline), (State.OPEN, "", None))
        self.assertNotIn("sessionid", self.friend.cookies)       # a link preview leaves no session behind
        self.assertEqual(self.friend.get(self.url("quick_challenge", token))["Cache-Control"], "no-store")

    def test_accept_by_get_does_nothing(self):
        token = self.open_link()
        self.assertEqual(self.friend.get(self.url("quick_accept", token)).status_code, 405)
        self.assertEqual(self.row(token).state, State.OPEN)

    def test_accept_needs_the_csrf_token(self):
        token = self.open_link()
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post(self.url("quick_accept", token)).status_code, 403)
        self.assertEqual(self.row(token).state, State.OPEN)

    def test_the_creator_cannot_accept_their_own_link(self):
        token = self.open_link()
        self.assertEqual(self.creator.post(self.url("quick_accept", token)).status_code, 403)
        self.assertEqual((self.row(token).state, self.row(token).friend_hash), (State.OPEN, ""))

    def test_two_people_accepting_at_once_only_one_wins(self):
        token = self.open_link()
        rival = Client()
        stale = self.row(token)                         # both requests start from the same open link
        with mock.patch.object(QuerySet, "select_for_update", autospec=True,
                               side_effect=QuerySet.select_for_update) as locked:
            first = self.accept(token, self.friend)
            second = self.accept(token, rival)
        self.assertTrue(locked.called)
        self.assertEqual((first.status_code, second.status_code), (302, 409))
        row = self.row(token)
        self.assertEqual(stale.state, State.OPEN)
        self.assertEqual(row.state, State.ACCEPTED)
        self.assertEqual(row.friend_hash, quick.player_hash(self.friend_request()))
        self.assertEqual(self.friend.get(self.url("quick_challenge", token)).status_code, 200)
        self.assertEqual(rival.get(self.url("quick_challenge", token)).status_code, 410)

    def friend_request(self):
        request = mock.Mock()
        request.session = self.friend.session
        return request

    def test_pressing_accept_twice_keeps_the_same_friend(self):
        token = self.open_link()
        self.accept(token)
        deadline = self.row(token).friend_deadline
        self.assertEqual(self.accept(token).status_code, 302)
        self.assertEqual(self.row(token).friend_deadline, deadline)

    def test_a_third_visitor_sees_and_changes_nothing(self):
        token = self.make_match()
        third = Client()
        self.assertEqual(third.get(self.url("quick_challenge", token)).status_code, 410)
        self.assertEqual(third.get(self.url("quick_status", token)).status_code, 404)
        self.assertEqual(third.post(self.url("quick_build", token), form("chess", "Eve")).status_code, 404)
        self.assertEqual(third.post(self.url("quick_accept", token)).status_code, 409)
        page = third.get(self.url("quick_challenge", token)).content.decode()
        for name in ("Anna", "Ben"):
            self.assertNotIn(name, page)
        self.assertEqual(self.get_or_404(third, "quick_challenge", "no-such-token"), 404)

    def get_or_404(self, client, name, token):
        return client.get(self.url(name, token)).status_code

    def test_the_other_player_cannot_build_for_you(self):
        token = self.start()
        self.assertEqual(self.build(token, form("chess", "Eve"), self.friend).status_code, 404)
        self.assertEqual(self.row(token).state, State.BUILDING)

    def test_a_second_build_after_the_link_is_open_changes_nothing(self):
        token = self.open_link()
        self.build(token, form("chess", "Other"), self.creator)
        self.assertEqual(self.row(token).creator_loadout["name"], "Anna")


class HiddenInformationTests(QuickCase):
    def test_a_player_sees_only_their_own_skills(self):
        # Distinct rules on each side, so a leak of the other side's rules would show up as text.
        mine, theirs = ["hit_opponent", "bear_off"], ["make_points", "avoid_blots"]
        token = self.make_match("israelis", form("israelis", "Anna", rules=mine), form("israelis", "Ben", rules=theirs))
        row = self.row(token)
        sides = {s["role"]: i for i, s in enumerate(row.match.fighters)}
        creator = self.status(token, self.creator).json()["replay"]
        friend = self.status(token, self.friend).json()["replay"]
        for body, own, other, hidden_rules, hidden_hash in (
                (creator, "creator", "friend", theirs, row.match.fighters[sides["friend"]]["sha256"]),
                (friend, "friend", "creator", mine, row.match.fighters[sides["creator"]]["sha256"])):
            self.assertEqual(body["you"], sides[own])
            self.assertEqual(body["private_sides"], [sides[other]])
            self.assertEqual(body["cards"][sides[other]], [])
            self.assertTrue(body["cards"][sides[own]])
            self.assertIsNone(body["fighters"][sides[other]]["sha256"])
            text = json.dumps(body)
            self.assertNotIn(hidden_hash, text)
            for card in body["cards"][sides[own]]:
                self.assertNotIn(card["rule"], hidden_rules)
            for rule in hidden_rules:
                self.assertNotIn(f'"rule": "{rule}"', text)
                self.assertNotIn(registry.catalog("israelis")[rule].sentence, text)
            for message in body["messages"]:
                if message["side"] == sides[other]:
                    self.assertTrue(message["text"].endswith("wins the game."))

    def test_the_match_page_does_not_carry_any_skills_or_replay(self):
        token = self.make_match()
        page = self.creator.get(self.url("quick_challenge", token)).content.decode()
        self.assertNotIn("capture_value", page)
        self.assertNotIn("sha256", page)

    def test_holdem_never_sends_tiles_or_private_events(self):
        token = self.make_match("israelis_holdem")
        for client in (self.creator, self.friend):
            response = self.status(token, client)
            body = response.json()
            self.assertEqual(body["state"], "done")
            self.assertEqual(payload_leaks(body, "quick holdem status"), [])
            self.assertNotIn("private_events", response.content.decode())
        page = self.creator.get(self.url("quick_challenge", token)).content.decode()
        self.assertNotIn("private_events", page)
        self.assertTrue(self.row(token).match.private_events)       # kept on the server only


class NoRatingTests(QuickCase):
    def counts(self):
        models = (SkillFighter, SkillFighterVersion, SkillQualification, SkillQualifiedFight, Game,
                  get_user_model())
        return [model.objects.count() for model in models]

    def test_a_challenge_creates_no_accounts_fighters_games_or_counters(self):
        before = self.counts()
        users = list(get_user_model().objects.values_list("pk", "elo", "elo_chess", "elo_breakthrough", "elo_israelis",
                                                          "elo_israelis_holdem", "wins", "losses", "draws"))
        for game in GAMES:
            self.make_match(game)
        self.assertEqual(self.counts(), before)
        self.assertEqual(list(get_user_model().objects.values_list(
            "pk", "elo", "elo_chess", "elo_breakthrough", "elo_israelis", "elo_israelis_holdem",
            "wins", "losses", "draws")), users)
        self.assertEqual(SkillMatch.objects.count(), len(GAMES))
        for match in SkillMatch.objects.all():
            self.assertEqual(match.status, SkillMatch.Status.FINISHED)
            self.assertEqual((match.owner_id, match.challenged_owner_id), (None, None))
            self.assertEqual((match.record_applied, match.record_counted, match.pair_key), (False, False, ""))

    def test_signed_in_players_get_no_record_or_counter_either(self):
        self.creator.force_login(self.owner)
        self.friend.force_login(self.other)
        before = self.counts()
        self.make_match()
        self.assertEqual(self.counts(), before)
        self.assertFalse(SkillQualifiedFight.objects.exists())
        row = QuickChallenge.objects.get()
        self.assertTrue(all(side.get("owner_id") is None for side in row.match.fighters))


class InstantGuestTests(QuickCase):
    def test_instant_guests_can_play_a_challenge_and_other_skills_pages_stay_closed(self):
        self.creator.force_login(_create_instant_guest())
        self.friend.force_login(_create_instant_guest())
        token = self.make_match()
        self.assertEqual(self.status(token, self.creator).json()["state"], "done")
        self.assertEqual(self.creator.get(self.url("quick_challenge", token)).status_code, 200)
        self.assertEqual(self.creator.get(reverse("skills:new")).status_code, 403)
        self.assertEqual(self.creator.get(reverse("skills:list")).status_code, 403)

    def test_a_signed_in_player_can_play_a_visitor(self):
        self.creator.force_login(self.owner)
        token = self.make_match()
        self.assertEqual(self.status(token, self.friend).json()["state"], "done")

    def test_only_the_new_views_were_added_to_the_instant_guest_list(self):
        quick_views_allowed = {name for name in guest_middleware.INSTANT_ALLOWED_VIEWS if name.startswith("skills:")}
        self.assertEqual(quick_views_allowed, {"skills:guide", "skills:quick_home", "skills:quick_start",
                                               "skills:quick_challenge", "skills:quick_accept",
                                               "skills:quick_build", "skills:quick_status"})
        self.assertEqual(guest_middleware.INSTANT_ALLOWED_VIEWS["skills:quick_start"], frozenset({"POST"}))
        self.assertEqual(guest_middleware.INSTANT_ALLOWED_VIEWS["skills:quick_accept"], frozenset({"POST"}))


class LimitTests(QuickCase):
    @override_settings(SKILLS_RATE_LIMITS={"quick_create": "2/h"})
    def test_link_creation_is_limited_per_ip(self):
        for _ in range(2):
            self.start()
        self.assertEqual(self.creator.post(self.url("quick_start"), {"game": "chess"}).status_code, 429)
        # another person on the same address is counted together, a different address is not
        self.assertEqual(Client().post(self.url("quick_start"), {"game": "chess"}).status_code, 429)
        self.assertEqual(Client(REMOTE_ADDR="10.9.9.9").post(self.url("quick_start"), {"game": "chess"}).status_code, 302)

    @override_settings(SKILLS_RATE_LIMITS={"quick_accept": "1/h"})
    def test_accept_is_limited_per_ip(self):
        links = []
        for client in (self.creator, Client(REMOTE_ADDR="10.1.1.1")):
            token = self.start(client=client)
            self.build(token, form("chess"), client)
            links.append(token)
        first, second = links
        self.assertEqual(self.accept(first).status_code, 302)
        self.assertEqual(self.accept(second, Client()).status_code, 429)

    @override_settings(SKILLS_MAX_QUEUED_QUICK=1)
    def test_too_many_waiting_matches_make_the_friend_try_again(self):
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):         # no worker: matches stay queued
            self.make_match()
            other = Client()
            token = self.start(client=other)
            self.build(token, form("chess"), other)
            friend = Client()
            self.accept(token, friend)
            with self.captureOnCommitCallbacks(execute=True):
                response = self.build(token, form("chess", "Ben"), friend)
            self.assertEqual(response.status_code, 400)
            self.assertContains(response, "waiting right now", status_code=400)
            self.assertEqual(self.row(token).state, State.ACCEPTED)
        SkillMatch.objects.update(status=SkillMatch.Status.FINISHED)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.build(token, form("chess", "Ben"), friend).status_code, 302)
        self.assertEqual(self.row(token).state, State.MATCHED)

    def test_old_links_and_their_matches_are_removed(self):
        token = self.make_match()
        QuickChallenge.objects.update(created_at=self.past(3 * 86400))
        self.start(client=Client())
        self.assertFalse(QuickChallenge.objects.filter(token=token).exists())
        self.assertFalse(SkillMatch.objects.exists())


class ShiriOfferTests(QuickCase):
    def test_shiri_is_offered_only_where_the_visitor_can_reach_it(self):
        registered, instant, visitor = self.owner, _create_instant_guest(), type("Anon", (), {"is_authenticated": False})()
        for game in GAMES:
            with self.subTest(game=game):
                self.assertIn(f"game={game}", quick.shiri_url(registered, game))
                israelis = game in ("israelis", "israelis_holdem")
                for user in (instant, visitor):
                    url = quick.shiri_url(user, game)
                    self.assertEqual(url is not None, israelis)
                    if israelis:
                        self.assertIn("start=1", url)

    def test_the_expired_page_for_a_chess_visitor_has_no_shiri_link(self):
        token = self.start(game="chess")
        self.build(token, form("chess"), self.creator)
        self.expire(token, open_deadline=self.past(1))
        page = self.creator.get(self.url("quick_challenge", token))
        self.assertContains(page, "New link for Chess")
        self.assertNotContains(page, "Play ShiRi at")
        self.creator.force_login(self.owner)
        self.assertContains(self.creator.get(self.url("quick_challenge", token)), "Play ShiRi at Chess")


class OldPagesTests(QuickCase):
    def test_a_quick_match_cannot_be_opened_through_the_old_match_pages(self):
        token = self.make_match()
        match = self.row(token).match
        self.creator.force_login(self.owner)
        self.assertEqual(self.creator.get(reverse("skills:match", args=[match.pk])).status_code, 404)
        self.assertEqual(self.creator.get(reverse("skills:match_status", args=[match.pk])).status_code, 404)

    def test_the_home_page_has_the_button(self):
        self.assertContains(self.creator.get("/"), reverse("skills:quick_home"))
