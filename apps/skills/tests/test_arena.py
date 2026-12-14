import html
import json
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.games.models import Game
from apps.skills import challenges, conf, fighters, registry, replay, service
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch, SkillReport
from apps.skills.service import run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_fights import page_url, status_url
from apps.skills.tests.test_views import CHESS_FIGHTER

ARENA = "/skills/arena/"
CHALLENGE = "/skills/challenge/"
CHALLENGES = "/skills/challenges/"
LIST = "/skills/"
Status = SkillMatch.Status

THEIRS = {"format_version": 1, "game": "chess", "name": "Rook Roller",
          "skills": [{"rule": "capture_value", "weight": 4}, {"rule": "control_center", "weight": 6}]}
CENTER_SENTENCE = registry.catalog("chess")["control_center"].sentence
CAPTURE_SENTENCE = registry.catalog("chess")["capture_value"].sentence


def sharing_url(fighter):
    return f"/skills/{fighter.pk}/sharing/"


class ArenaTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.mine, _ = fighters.create_fighter(self.owner, CHESS_FIGHTER)
        self.theirs, _ = fighters.create_fighter(self.other, THEIRS)
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        self.other_client = Client()
        self.other_client.force_login(self.other)

    def open_up(self, fighter=None, *, accepts=True, share=False):
        fighter = fighter or self.theirs
        fighters.set_sharing(fighter, "publish", user=fighter.owner)
        if accepts:
            fighters.set_sharing(fighter, "accept_on", user=fighter.owner)
        if share:
            fighters.set_sharing(fighter, "share_on", user=fighter.owner)
        return fighter

    def challenge(self, client=None, mine=None, target=None):
        """Post a challenge without a worker: the match stays queued until a test runs it."""
        data = {"mine": (mine or self.mine).pk, "target": (target or self.theirs).pk}
        with mock.patch("apps.skills.tasks.run_skill_match.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = (client or self.owner_client).post(CHALLENGE, data)
        return response, delay

    def challenge_and_run(self, **kwargs):
        if not self.theirs.is_published:
            self.open_up(self.theirs)
        response, _ = self.challenge(**kwargs)
        self.assertEqual(response.status_code, 302)
        return run_match_now(SkillMatch.objects.latest("pk").pk)

    def queued_match(self, **kwargs):
        response, _ = self.challenge(**kwargs)
        self.assertEqual(response.status_code, 302)
        return SkillMatch.objects.latest("pk")

    def side(self, match, fighter):
        return next(i for i, s in enumerate(match.fighters) if s["fighter_id"] == fighter.pk)


class PublishTests(ArenaTestCase):
    def test_publishing_lists_the_fighter_with_name_game_owner_and_record_and_unpublishing_removes_it(self):
        self.assertNotContains(Client().get(ARENA), "Rook Roller")
        self.other_client.post(sharing_url(self.theirs), {"action": "publish"})
        self.theirs.refresh_from_db()
        self.assertTrue(self.theirs.is_published)
        page = Client().get(ARENA)
        self.assertContains(page, "Rook Roller")
        self.assertContains(page, "Chess, owned by other")
        self.assertContains(page, "New: no record yet")      # no games yet: the arena shows "New", not 0-0-0
        self.assertNotContains(page, "0 wins, 0 losses, 0 draws")
        self.assertNotContains(page, "Queen Hunter")   # private fighters are not listed

        self.other_client.post(sharing_url(self.theirs), {"action": "unpublish"})
        self.assertNotContains(Client().get(ARENA), "Rook Roller")

    def test_accepting_challenges_starts_off_needs_publishing_and_is_turned_off_by_unpublishing(self):
        self.assertEqual((self.theirs.is_published, self.theirs.accepts_challenges, self.theirs.share_skills),
                         (False, False, False))
        response = self.other_client.post(sharing_url(self.theirs), {"action": "accept_on"}, follow=True)
        self.assertContains(response, "Publish this fighter first")
        self.theirs.refresh_from_db()
        self.assertFalse(self.theirs.accepts_challenges)
        self.open_up(self.theirs)
        self.assertTrue(SkillFighter.objects.get(pk=self.theirs.pk).accepts_challenges)
        self.other_client.post(sharing_url(self.theirs), {"action": "unpublish"})
        self.theirs.refresh_from_db()
        self.assertEqual((self.theirs.is_published, self.theirs.accepts_challenges), (False, False))

    def test_only_the_owner_can_change_the_switches(self):
        self.assertEqual(self.owner_client.post(sharing_url(self.theirs), {"action": "publish"}).status_code, 404)
        self.assertEqual(Client().post(sharing_url(self.theirs), {"action": "publish"}).status_code, 302)
        self.assertFalse(SkillFighter.objects.get(pk=self.theirs.pk).is_published)

    def test_my_fighters_shows_the_switches(self):
        page = self.other_client.get(LIST)
        self.assertContains(page, "Publish to the arena")
        self.open_up(self.theirs)
        page = self.other_client.get(LIST)
        for text in ("Accepts challenges", "Share my skills", "Unpublish"):
            self.assertContains(page, text)

    def test_arena_names_are_escaped(self):
        self.open_up(self.theirs)
        SkillFighter.objects.filter(pk=self.theirs.pk).update(name="<script>alert(1)</script>")
        body = Client().get(ARENA).content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;alert(1)", body)

    def test_deleting_a_published_fighter_removes_it_from_the_arena(self):
        self.open_up(self.theirs)
        fighters.delete_fighter(self.theirs, user=self.other)
        self.assertNotContains(Client().get(ARENA), "Rook Roller")


class ChallengeTests(ArenaTestCase):
    def test_happy_path_the_server_plays_both_sides_and_both_owners_see_the_result_and_replay(self):
        self.open_up(self.theirs)
        response, delay = self.challenge()
        match = SkillMatch.objects.get()
        self.assertRedirects(response, page_url(match), fetch_redirect_response=False)
        delay.assert_called_once_with(match.pk)
        self.assertEqual((match.status, match.owner, match.challenged_owner), (Status.QUEUED, self.owner, self.other))
        self.assertEqual(sorted(s["name"] for s in match.fighters), ["Queen Hunter", "Rook Roller"])

        # Nothing is shown before the worker has played it, and the other owner need not be online.
        self.assertEqual(self.other_client.get(status_url(match)).json(), {"state": "waiting"})
        run_match_now(match.pk)

        for client in (self.owner_client, self.other_client):
            body = client.get(status_url(match)).json()
            self.assertEqual(body["state"], "done")
            self.assertTrue(body["replay"]["moves"])
            self.assertIn(body["replay"]["outcome"]["kind"], ("win", "loss", "draw"))
        mine_view = self.owner_client.get(status_url(match)).json()["replay"]
        theirs_view = self.other_client.get(status_url(match)).json()["replay"]
        self.assertEqual(mine_view["fighters"][mine_view["you"]]["name"], "Queen Hunter")
        self.assertEqual(theirs_view["fighters"][theirs_view["you"]]["name"], "Rook Roller")
        if SkillMatch.objects.get(pk=match.pk).result["winner"] is not None:
            self.assertNotEqual(mine_view["outcome"]["kind"], theirs_view["outcome"]["kind"])

        for client in (self.owner_client, self.other_client):
            listing = client.get(CHALLENGES)
            self.assertContains(listing, "Watch the replay")
            self.assertContains(listing, page_url(match))
            self.assertContains(listing, "Queen Hunter vs Rook Roller" if client is self.owner_client else "Rook Roller vs Queen Hunter")
        self.assertContains(self.owner_client.get(CHALLENGES), "You challenged other.")
        self.assertContains(self.other_client.get(CHALLENGES), "owner challenged you.")
        self.assertEqual(self.client.get(CHALLENGES).status_code, 302)

    def test_nobody_else_can_open_a_challenge(self):
        self.open_up(self.theirs)
        self.challenge()
        match = SkillMatch.objects.get()
        run_match_now(match.pk)
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            stranger = get_user_model().objects.create_user("stranger", password="pw")
        client = Client()
        client.force_login(stranger)
        for url in (page_url(match), status_url(match)):
            self.assertEqual(client.get(url).status_code, 404, url)
            self.assertEqual(Client().get(url).status_code, 404, url)
        self.assertNotContains(client.get(CHALLENGES), "Queen Hunter")

    def test_a_challenge_cannot_be_rematched_from_the_fight_page(self):
        self.open_up(self.theirs)
        self.challenge()
        match = SkillMatch.objects.get()
        self.assertEqual(self.owner_client.post(f"/skills/match/{match.pk}/again/").status_code, 404)
        page = self.owner_client.get(page_url(match))
        self.assertContains(page, "Change a skill")
        self.assertContains(page, "My challenges")
        self.assertNotContains(page, "Rematch")

    def test_you_cannot_challenge_your_own_fighters(self):
        self.open_up(self.theirs)
        mine_too, _ = fighters.create_fighter(self.owner, {**CHESS_FIGHTER, "name": "Second Mine"})
        self.open_up(mine_too)
        response, delay = self.challenge(target=mine_too)
        self.assertContains(response, "You can&#x27;t challenge your own fighters", status_code=400)
        delay.assert_not_called()
        self.assertEqual(SkillMatch.objects.count(), 0)
        with self.assertRaises(challenges.ChallengeRefused):
            challenges.challenge(self.owner, self.mine, mine_too)

    def test_deleted_unpublished_or_closed_fighters_cannot_be_challenged(self):
        self.open_up(self.theirs)
        # not accepting
        fighters.set_sharing(self.theirs, "accept_off", user=self.other)
        response, _ = self.challenge()
        self.assertContains(response, "not taking challenges", status_code=400)
        # unpublished
        fighters.set_sharing(self.theirs, "unpublish", user=self.other)
        response, _ = self.challenge()
        self.assertContains(response, "not in the arena", status_code=400)
        # deleted, even if its flags were somehow left on
        self.open_up(self.theirs)
        fighters.delete_fighter(self.theirs, user=self.other)
        SkillFighter.objects.filter(pk=self.theirs.pk).update(is_published=True, accepts_challenges=True)
        response, _ = self.challenge()
        self.assertContains(response, "not in the arena", status_code=400)
        # your own fighter must be yours
        other_mine = self.theirs
        response, _ = self.challenge(mine=other_mine, target=self.mine)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_staff_unpublished_fighter_is_not_listed_cannot_be_challenged_or_republished(self):
        self.open_up(self.theirs)
        fighters.staff_unpublish(SkillFighter.objects.filter(pk=self.theirs.pk))
        self.assertNotContains(Client().get(ARENA), "Rook Roller")
        response, _ = self.challenge()
        self.assertEqual(response.status_code, 400)
        again = self.other_client.post(sharing_url(self.theirs), {"action": "publish"}, follow=True)
        self.assertContains(again, "Staff turned publishing off")
        self.assertFalse(SkillFighter.objects.get(pk=self.theirs.pk).is_published)
        # staff can allow it again
        SkillFighter.objects.filter(pk=self.theirs.pk).update(publish_blocked=False)
        self.assertEqual(self.other_client.post(sharing_url(self.theirs), {"action": "publish"}).status_code, 302)
        self.assertTrue(SkillFighter.objects.get(pk=self.theirs.pk).is_published)

    def test_a_game_that_is_not_open_cannot_be_challenged(self):
        self.open_up(self.theirs)
        with override_settings(SKILLS_ENABLED_GAMES=["breakthrough"]):
            self.assertNotContains(Client().get(ARENA), "Rook Roller")
            response, _ = self.challenge()
            self.assertEqual(response.status_code, 400)
        self.assertEqual(SkillMatch.objects.count(), 0)


class HiddenSkillsTests(ArenaTestCase):
    def test_arena_shows_skills_only_when_the_owner_shares_them(self):
        self.open_up(self.theirs)
        page = Client().get(ARENA)
        self.assertNotContains(page, CAPTURE_SENTENCE)
        self.assertNotContains(page, CENTER_SENTENCE)
        self.assertContains(page, "keeps this fighter's skills private")
        fighters.set_sharing(self.theirs, "share_on", user=self.other)
        page = Client().get(ARENA)
        self.assertContains(page, CENTER_SENTENCE)
        # Sharing without publishing shows nothing.
        fighters.set_sharing(self.theirs, "unpublish", user=self.other)
        self.assertNotContains(Client().get(ARENA), CENTER_SENTENCE)

    def test_a_replay_does_not_reveal_the_other_fighters_skills_unless_they_are_shared(self):
        match = self.challenge_and_run()
        self.assertEqual(match.status, Status.FINISHED)
        mine_at, theirs_at = self.side(match, self.mine), self.side(match, self.theirs)

        body = self.owner_client.get(status_url(match)).json()
        text = json.dumps(body)
        replay_data = body["replay"]
        self.assertEqual(replay_data["private_sides"], [theirs_at])
        self.assertEqual(replay_data["cards"][theirs_at], [])
        self.assertTrue(replay_data["cards"][mine_at])
        self.assertTrue(any(m["side"] == mine_at for m in replay_data["messages"]))
        self.assertFalse([m for m in replay_data["messages"] if m["side"] == theirs_at and m["rule"] != "win_now"])
        self.assertNotIn(CENTER_SENTENCE.rstrip("."), text)
        self.assertNotIn(match.fighters[theirs_at]["sha256"], text)
        self.assertNotIn("loadout", text)

        # ...and the same for the other owner looking at the challenger.
        other_view = self.other_client.get(status_url(match)).json()["replay"]
        self.assertEqual(other_view["private_sides"], [mine_at])
        self.assertEqual(other_view["cards"][mine_at], [])
        self.assertNotIn(match.fighters[mine_at]["sha256"], json.dumps(other_view))

        # The challenged owner shares: the same old replay now shows those skills (and only theirs).
        fighters.set_sharing(self.theirs, "share_on", user=self.other)
        shared = self.owner_client.get(status_url(match)).json()["replay"]
        self.assertEqual(shared["private_sides"], [])
        self.assertTrue(shared["cards"][theirs_at])
        self.assertTrue(any(m["side"] == theirs_at and m["rule"] != "win_now" for m in shared["messages"]))

        # Turning sharing off, or deleting the fighter, hides them again in old replays.
        fighters.set_sharing(self.theirs, "share_off", user=self.other)
        self.assertEqual(self.owner_client.get(status_url(match)).json()["replay"]["private_sides"], [theirs_at])
        fighters.set_sharing(self.theirs, "share_on", user=self.other)
        fighters.delete_fighter(self.theirs, user=self.other)
        self.assertEqual(self.owner_client.get(status_url(match)).json()["replay"]["private_sides"], [theirs_at])

    def test_the_fight_page_html_never_contains_skills(self):
        match = self.challenge_and_run()
        for client in (self.owner_client, self.other_client):
            html = client.get(page_url(match)).content.decode()
            self.assertNotIn(CENTER_SENTENCE, html)
            self.assertNotIn(match.fighters[0]["sha256"], html)

    def test_nothing_about_a_hidden_fighters_skills_appears_anywhere_in_the_page_or_status_response(self):
        """Scans the raw page (HTML and inline scripts) and the raw status JSON, not just the parsed fields."""
        challenger = {"format_version": 1, "game": "chess", "name": "Pawn Pusher", "skills": [
            {"rule": "push_pawn", "weight": 6, "from_turn": 421, "until_turn": 487},
            {"rule": "develop_pieces", "weight": 3}]}
        defender = {"format_version": 1, "game": "chess", "name": "Center Holder", "skills": [
            {"rule": "control_center", "weight": 7, "from_turn": 137, "until_turn": 311},
            {"rule": "threaten_queen", "weight": -3}, {"rule": "limit_opponent_moves", "weight": 2}]}
        mine, _ = fighters.create_fighter(self.owner, challenger)
        theirs, _ = fighters.create_fighter(self.other, defender)
        self.open_up(theirs)
        response, _ = self.challenge(mine=mine, target=theirs)
        self.assertEqual(response.status_code, 302)
        match = run_match_now(SkillMatch.objects.latest("pk").pk)
        self.assertEqual(match.status, Status.FINISHED)

        def forms_of(raw):
            """The raw text, its HTML-unescaped form and its decoded JSON string values."""
            forms = [raw, html.unescape(raw)]
            if raw.lstrip().startswith("{"):
                forms.append(json.dumps(json.loads(raw), ensure_ascii=False))
            return forms

        def hidden_things(loadout, sha256):
            catalog = registry.catalog("chess")
            things = [("hash", sha256), ("hash start", sha256[:12])]
            for skill in loadout["skills"]:
                things += [("rule name", skill["rule"]), ("rule sentence", catalog[skill["rule"]].sentence.rstrip("."))]
                things += [("option", f"{key}:{skill[key]}") for key in ("from_turn", "until_turn") if key in skill]
            things += [("loadout marker", marker) for marker in ('"loadout"', '"skills"', '"format_version"', '"weight"')]
            return things

        def check(viewer_client, viewer_name, hidden_loadout, hidden_sha, label):
            for url in (page_url(match), status_url(match)):
                raw = viewer_client.get(url).content.decode()
                for text in forms_of(raw):
                    for kind, needle in hidden_things(hidden_loadout, hidden_sha):
                        if kind == "option":
                            key, value = needle.split(":")
                            self.assertIsNone(re.search(rf"(?<![\w.#-]){value}(?![\w.-])", text),
                                              f"{viewer_name} sees {key} {value} in {url} ({label})")
                        else:
                            self.assertNotIn(needle, text, f"{viewer_name} sees the {kind} {needle!r} in {url} ({label})")

        mine_sha, theirs_sha = (match.fighters[self.side(match, f)]["sha256"] for f in (mine, theirs))
        for label in ("published, skills private", "unpublished", "deleted"):
            if label == "unpublished":
                fighters.set_sharing(theirs, "unpublish", user=self.other)
                fighters.set_sharing(mine, "publish", user=self.owner)
            elif label == "deleted":
                fighters.delete_fighter(theirs, user=self.other)
                fighters.delete_fighter(mine, user=self.owner)
            check(self.owner_client, "challenger", defender, theirs_sha, label)
            check(self.other_client, "defender", challenger, mine_sha, label)

        # Guard against a test that cannot fail: the viewer's own skills ARE on their page.
        own = self.owner_client.get(status_url(match)).content.decode()
        self.assertIn("Push pawns forward", own)
        self.assertIn(mine_sha, own)


class RecordsAndVersionsTests(ArenaTestCase):
    def counts(self, fighter):
        fighter.refresh_from_db()
        return fighter.wins, fighter.losses, fighter.draws

    def test_the_record_is_updated_once_even_if_the_page_is_refreshed_or_the_task_runs_twice(self):
        match = self.challenge_and_run()
        winner = match.result["winner"]
        expected = {self.mine.pk: (0, 0, 1), self.theirs.pk: (0, 0, 1)}
        if winner is not None:
            win_id, lose_id = (s["fighter_id"] for s in (match.fighters[winner], match.fighters[1 - winner]))
            expected = {win_id: (1, 0, 0), lose_id: (0, 1, 0)}
        for fighter in (self.mine, self.theirs):
            self.assertEqual(self.counts(fighter), expected[fighter.pk])

        for _ in range(3):
            self.owner_client.get(page_url(match))
            self.other_client.get(status_url(match))
            self.other_client.get(CHALLENGES)
        run_match_now(match.pk)                                     # the task runs again
        SkillMatch.objects.filter(pk=match.pk).update(status=Status.QUEUED)
        run_match_now(match.pk)                                     # worst case: it is played again
        self.assertFalse(service.apply_record(SkillMatch.objects.get(pk=match.pk)))
        for fighter in (self.mine, self.theirs):
            self.assertEqual(self.counts(fighter), expected[fighter.pk])
        self.assertTrue(SkillMatch.objects.get(pk=match.pk).record_applied)

    def test_failed_and_unfinished_challenges_change_no_record(self):
        self.open_up(self.theirs)
        self.challenge()
        match = SkillMatch.objects.get()
        with mock.patch("apps.skills.service.play_match", side_effect=RuntimeError("boom")):
            run_match_now(match.pk)
        self.assertEqual(SkillMatch.objects.get().status, Status.FAILED)
        self.assertEqual((self.counts(self.mine), self.counts(self.theirs)), ((0, 0, 0), (0, 0, 0)))

    @override_settings(SKILLS_RECORD_MIN_GAMES=1)
    def test_the_record_shows_on_the_arena_and_my_fighters(self):
        match = self.challenge_and_run()
        wins = sum(self.counts(f)[0] for f in (self.mine, self.theirs))
        self.assertEqual(wins, 1 if match.result["winner"] is not None else 0)
        record = "{} win".format(self.counts(self.theirs)[0])
        self.assertContains(Client().get(ARENA), record)
        self.assertContains(self.owner_client.get(LIST), "Challenge record:")

    def test_versions_are_recorded_exactly_and_stay_correct_after_edits_and_deletion(self):
        self.open_up(self.theirs)
        first = self.queued_match()
        for side in first.fighters:
            version = SkillFighterVersion.objects.get(pk=side["version_id"])
            self.assertEqual((side["sha256"], version.sha256), (version.sha256, side["sha256"]))
            self.assertEqual((side["version_number"], version.fighter_id), (1, side["fighter_id"]))
            self.assertEqual(version.loadout, side["loadout"])

        # Edit the target: the next challenge records version 2, the first one is not touched.
        edited = fighters.save_version(self.theirs, {**THEIRS, "skills": [{"rule": "capture_value", "weight": 9}]},
                                       editor=self.other)
        second = self.queued_match()
        self.assertNotEqual(first.pk, second.pk)
        theirs_second = second.fighters[self.side(second, self.theirs)]
        self.assertEqual((theirs_second["version_id"], theirs_second["version_number"], theirs_second["sha256"]),
                         (edited.pk, 2, edited.sha256))
        theirs_first = first.fighters[self.side(first, self.theirs)]
        self.assertEqual(theirs_first["version_number"], 1)
        self.assertNotEqual(theirs_first["sha256"], edited.sha256)

        # Delete it: both matches still play, show and keep their exact versions.
        fighters.delete_fighter(self.theirs, user=self.other)
        for match in (first, second):
            snapshot = [(s["version_id"], s["sha256"]) for s in SkillMatch.objects.get(pk=match.pk).fighters]
            done = run_match_now(match.pk)
            self.assertEqual(done.status, Status.FINISHED)
            self.assertEqual([(s["version_id"], s["sha256"]) for s in done.fighters], snapshot)
            self.assertEqual(self.owner_client.get(status_url(match)).json()["state"], "done")
            self.assertEqual(self.other_client.get(status_url(match)).json()["state"], "done")
        self.assertEqual(SkillFighterVersion.objects.filter(fighter=self.theirs).count(), 2)

    def test_challenges_never_touch_ratings_games_or_the_users_own_record(self):
        users = (self.owner, self.other)
        fields = ("elo", "elo_chess", "wins", "losses", "draws", "total_games")
        before = [tuple(getattr(u, f) for f in fields) for u in users]
        self.challenge_and_run()
        for user in users:
            user.refresh_from_db()
        self.assertEqual([tuple(getattr(u, f) for f in fields) for u in users], before)
        self.assertEqual(Game.objects.count(), 0)


class RecordFarmingTests(ArenaTestCase):
    """Two accounts must not be able to raise a record by fighting each other again and again."""

    def counts(self, fighter):
        fighter.refresh_from_db()
        return fighter.wins, fighter.losses, fighter.draws

    def games(self, fighter):
        return sum(self.counts(fighter))

    def test_only_the_first_matches_of_a_pair_each_day_change_the_records(self):
        with override_settings(SKILLS_RECORD_PAIR_DAILY_LIMIT=2):
            ids = [self.challenge_and_run().pk for _ in range(4)]
        matches = [SkillMatch.objects.get(pk=pk) for pk in ids]
        self.assertEqual([m.record_counted for m in matches], [True, True, False, False])
        self.assertTrue(all(m.record_applied and m.status == Status.FINISHED for m in matches))
        for fighter in (self.mine, self.theirs):
            self.assertEqual(self.games(fighter), 2)
        self.assertEqual(self.owner_client.get(page_url(matches[3])).status_code, 200)   # still shown to the owners
        self.assertFalse(service.apply_record(matches[3]))                               # and never counted later
        self.assertEqual(self.games(self.mine), 2)

    def test_the_limit_resets_after_a_day(self):
        with override_settings(SKILLS_RECORD_PAIR_DAILY_LIMIT=1):
            first = self.challenge_and_run()
            self.assertFalse(self.challenge_and_run().record_counted)
            SkillMatch.objects.filter(pk=first.pk).update(finished_at=timezone.now() - timedelta(hours=25))
            self.assertTrue(self.challenge_and_run().record_counted)
        self.assertEqual(self.games(self.mine), 2)

    def test_another_pair_of_fighters_has_its_own_limit(self):
        second, _ = fighters.save_to_slot(self.owner, {**CHESS_FIGHTER, "name": "Second Fighter"}, game="chess",
                                          source="file")
        with override_settings(SKILLS_RECORD_PAIR_DAILY_LIMIT=1):
            self.challenge_and_run()
            self.assertFalse(self.challenge_and_run().record_counted)
            self.assertTrue(self.challenge_and_run(mine=second).record_counted)
        self.assertEqual((self.games(self.mine), self.games(second), self.games(self.theirs)), (1, 1, 2))

    def test_the_default_limit_is_three_a_day(self):
        self.assertEqual(conf.record_pair_daily_limit(), 3)
        counted = [self.challenge_and_run().record_counted for _ in range(4)]
        self.assertEqual(counted, [True, True, True, False])

    def test_the_arena_shows_new_until_a_fighter_has_enough_games(self):
        self.open_up(self.theirs)
        self.assertEqual(conf.record_min_games(), 3)
        self.assertContains(Client().get(ARENA), "New: no record yet")
        for played in (1, 2):
            self.challenge_and_run()
            page = Client().get(ARENA)
            self.assertContains(page, "New: no record yet", msg_prefix=f"after {played} games")
            self.assertNotRegex(page.content.decode(), r"\d+ wins?,")
            self.assertContains(self.other_client.get(LIST), "Challenge record:")       # owners see the real record
        self.challenge_and_run()
        page = Client().get(ARENA)
        self.assertNotContains(page, "New: no record yet")
        wins, losses, draws = self.counts(self.theirs)
        self.assertEqual(wins + losses + draws, 3)
        self.assertContains(page, f"{wins} win")


class LimitsTests(ArenaTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            self.third = get_user_model().objects.create_user("third", password="pw")
        self.third_fighter, _ = fighters.create_fighter(self.third, {**CHESS_FIGHTER, "name": "Third Fighter"})
        self.third_client = Client()
        self.third_client.force_login(self.third)
        self.open_up(self.theirs)

    @override_settings(SKILLS_RATE_LIMITS={"challenge": "1/h"})
    def test_challenges_are_limited_per_user(self):
        second_target, _ = fighters.create_fighter(self.other, {**THEIRS, "name": "Rook Two"})
        self.open_up(second_target)
        self.assertEqual(self.challenge()[0].status_code, 302)
        response, _ = self.challenge(target=second_target)
        self.assertContains(response, "sending challenges too quickly", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 1)
        # Another user has their own allowance.
        self.assertEqual(self.challenge(self.third_client, mine=self.third_fighter)[0].status_code, 302)

    @override_settings(SKILLS_RATE_LIMITS={"challenge_target": "1/h"})
    def test_one_fighter_can_only_be_challenged_so_often(self):
        self.assertEqual(self.challenge()[0].status_code, 302)
        response, _ = self.challenge(self.third_client, mine=self.third_fighter)
        self.assertContains(response, "has had a lot of challenges", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 1)

    @override_settings(SKILLS_MAX_QUEUED_CHALLENGES=1)
    def test_only_so_many_challenges_can_wait_on_the_whole_site(self):
        second_target, _ = fighters.create_fighter(self.other, {**THEIRS, "name": "Rook Two"})
        self.open_up(second_target)
        self.assertEqual(self.challenge()[0].status_code, 302)
        response, _ = self.challenge(self.third_client, mine=self.third_fighter, target=second_target)
        self.assertContains(response, "A lot of challenges are waiting", status_code=429)
        self.assertEqual(SkillMatch.objects.count(), 1)
        # Once the first is played it no longer counts.
        run_match_now(SkillMatch.objects.get().pk)
        self.assertEqual(self.challenge(self.third_client, mine=self.third_fighter, target=second_target)[0].status_code, 302)

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=1)
    def test_the_per_user_queue_limit_also_applies_to_challenges(self):
        self.assertEqual(self.challenge()[0].status_code, 302)
        response, _ = self.challenge(self.owner_client, target=self.theirs)
        self.assertEqual(response.status_code, 429)

    def test_a_refused_challenge_does_not_use_up_the_allowance(self):
        with override_settings(SKILLS_RATE_LIMITS={"challenge": "1/h"}):
            mine_too, _ = fighters.create_fighter(self.owner, {**CHESS_FIGHTER, "name": "Second Mine"})
            self.open_up(mine_too)
            self.assertEqual(self.challenge(target=mine_too)[0].status_code, 400)   # your own fighter
            self.assertEqual(self.challenge()[0].status_code, 302)


class GuestAndReportTests(ArenaTestCase):
    def guest_client(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        client = Client()
        client.force_login(account)
        return account, client

    def test_visitors_can_look_at_the_arena_but_cannot_publish_or_challenge(self):
        self.open_up(self.theirs)
        visitor = Client()
        page = visitor.get(ARENA)
        self.assertContains(page, "Rook Roller")
        self.assertContains(page, "Sign in")
        self.assertNotContains(page, 'action="/skills/challenge/"')
        response, _ = self.challenge(visitor)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login/", response["Location"])
        self.assertEqual(visitor.post(sharing_url(self.mine), {"action": "publish"}).status_code, 302)
        self.assertEqual(visitor.post(f"/skills/{self.theirs.pk}/report/").status_code, 302)
        self.assertEqual(SkillMatch.objects.count(), 0)
        self.assertFalse(SkillFighter.objects.get(pk=self.mine.pk).is_published)

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_guest_accounts_cannot_publish_challenge_or_report(self):
        self.open_up(self.theirs)
        account, client = self.guest_client()
        for url, data in ((CHALLENGE, {"mine": self.mine.pk, "target": self.theirs.pk}),
                          (sharing_url(self.mine), {"action": "publish"}),
                          (f"/skills/{self.theirs.pk}/report/", {"reason": "x"})):
            self.assertEqual(client.post(url, data).status_code, 403, url)
        self.assertEqual(client.get(CHALLENGES).status_code, 403)
        self.assertEqual(SkillMatch.objects.count(), 0)
        self.assertEqual(SkillReport.objects.count(), 0)
        # Defence in depth: the same refusals below the views.
        with self.assertRaises(challenges.ChallengeRefused):
            challenges.challenge(account, self.mine, self.theirs)
        with self.assertRaises(fighters.NotAllowed):
            fighters.set_sharing(self.mine, "publish", user=account)
        with self.assertRaises(fighters.NotAllowed):
            fighters.report_fighter(self.theirs, reporter=account)

    def test_a_signed_in_user_can_report_a_published_name_once(self):
        self.open_up(self.theirs)
        url = f"/skills/{self.theirs.pk}/report/"
        response = self.owner_client.post(url, {"reason": "rude name"}, follow=True)
        self.assertContains(response, "Staff will look at this name")
        self.owner_client.post(url, {"reason": "again"})
        report = SkillReport.objects.get()
        self.assertEqual((report.fighter, report.reporter, report.fighter_name, report.reason),
                         (self.theirs, self.owner, "Rook Roller", "rude name"))
        self.assertEqual(self.other_client.post(url).status_code, 400)           # your own fighter
        self.assertEqual(self.owner_client.post(f"/skills/{self.mine.pk}/report/").status_code, 404)  # not published

    @override_settings(SKILLS_RATE_LIMITS={"report": "1/h"})
    def test_reports_are_rate_limited(self):
        self.open_up(self.theirs)
        url = f"/skills/{self.theirs.pk}/report/"
        self.assertEqual(self.owner_client.post(url).status_code, 302)
        self.assertEqual(self.owner_client.post(url).status_code, 429)

    def test_staff_can_unpublish_from_the_django_admin(self):
        self.open_up(self.theirs)
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            staff = get_user_model().objects.create_superuser("staff", "staff@example.com", "pw")
        client = Client()
        client.force_login(staff)
        self.assertEqual(client.get("/admin/skills/skillfighter/").status_code, 200)
        response = client.post("/admin/skills/skillfighter/", {
            "action": "unpublish_selected", "_selected_action": [self.theirs.pk]}, follow=True)
        self.assertContains(response, "Unpublished 1 fighter(s).")
        self.theirs.refresh_from_db()
        self.assertEqual((self.theirs.is_published, self.theirs.accepts_challenges, self.theirs.publish_blocked),
                         (False, False, True))
        self.assertNotContains(Client().get(ARENA), "Rook Roller")
        # A report can unpublish too.
        SkillFighter.objects.filter(pk=self.theirs.pk).update(is_published=True, publish_blocked=False)
        self.theirs.refresh_from_db()
        fighters.report_fighter(self.theirs, reporter=self.owner)
        report = SkillReport.objects.get()
        client.post("/admin/skills/skillreport/", {"action": "unpublish_reported_fighters",
                                                    "_selected_action": [report.pk]}, follow=True)
        self.theirs.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual((self.theirs.is_published, report.handled), (False, True))
        self.assertEqual(self.other_client.get("/admin/skills/skillfighter/").status_code, 302)


class WinWordingTests(ArenaTestCase):
    def test_the_win_line_names_the_fighter_and_the_turn(self):
        decisions = [{"ev": 73, "side": 0, "turn": 74, "fired": {"rule": "win_now", "value": 0, "text": "Take the win."}}]
        messages = replay.build_messages("chess", ["Queen Hunter", "Bo"], decisions)
        self.assertEqual(messages[0]["text"], "Turn 74: Queen Hunter wins the game.")
        self.assertEqual(replay.build_messages("chess", ["A", "Bo"], [{**decisions[0], "side": 1}])[0]["text"],
                         "Turn 74: Bo wins the game.")

    def test_result_sentences_read_naturally_for_every_ending(self):
        def outcome(reason, winner, you_first=True):
            match = SimpleNamespace(
                challenged_owner_id=None, result={"winner": winner, "reason": reason},
                fighters=[{"name": "Queen Hunter", "kind": "fighter"}, {"name": "Sparring Partner", "kind": "sparring"}])
            return replay.outcome_text(match)
        self.assertEqual(outcome("checkmate", 0), {"kind": "win", "title": "You win",
                                                   "detail": "Queen Hunter won by checkmate."})
        self.assertEqual(outcome("checkmate", 1)["detail"], "Sparring Partner won by checkmate.")
        self.assertEqual(outcome("checkmate", 1)["title"], "You lose")
        self.assertEqual(outcome("move_limit", None), {"kind": "draw", "title": "Draw",
                         "detail": "The game ended in a draw because the move limit was reached."})
        self.assertEqual(outcome("stalemate", None)["detail"], "The game ended in a draw by stalemate.")
        self.assertEqual(outcome("seventyfive_moves", None)["detail"],
                         "The game ended in a draw by the seventy-five-move rule.")
        self.assertEqual(outcome("something_new", 0)["detail"], "Queen Hunter won the game.")
        self.assertEqual(outcome("something_new", None)["detail"], "The game ended in a draw.")
