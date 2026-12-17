"""Publishing, the arena, challenges and deleting fighters are gone; old challenge matches still open."""
import re
from types import SimpleNamespace

from django.test import Client
from django.urls import NoReverseMatch, reverse

from apps.skills import fighters, replay
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.tests.support import PastChallengeTestCase
from apps.skills.tests.test_fighters import loadout
from apps.skills.tests.test_fights import page_url, status_url

PROFILE_TAB = "/users/profile/?tab=fighters"


class RemovedRoutesTests(PastChallengeTestCase):
    def test_every_publish_challenge_report_and_delete_url_is_a_404(self):
        pk = self.mine.pk
        urls = ["/skills/arena/", "/skills/challenge/", "/skills/challenges/", f"/skills/{pk}/sharing/",
                f"/skills/{pk}/report/", f"/skills/{pk}/delete/", f"/skills/{pk}/delete/?next=profile"]
        for url in urls:
            self.assertEqual(self.owner_client.get(url).status_code, 404, url)
            self.assertEqual(self.owner_client.post(url, {"action": "publish", "mine": pk, "target": pk}).status_code,
                             404, url)
        self.assertEqual(Client().get("/skills/arena/").status_code, 404)
        self.mine.refresh_from_db()
        self.assertEqual((self.mine.is_deleted, self.mine.is_published, self.mine.versions.count()), (False, False, 1))
        self.assertFalse(SkillMatch.objects.exists())

    def test_the_url_names_are_gone_too(self):
        for name in ("arena", "challenge", "challenges", "sharing", "report", "delete"):
            with self.assertRaises(NoReverseMatch, msg=name):
                reverse(f"skills:{name}", args=[1] if name in ("sharing", "report", "delete") else [])

    def test_the_helpers_behind_them_are_gone(self):
        for name in ("delete_fighter", "can_delete", "set_sharing", "published_fighters", "report_fighter",
                     "staff_unpublish"):
            self.assertFalse(hasattr(fighters, name), name)


class PagesOfferNothingRemovedTests(PastChallengeTestCase):
    def setUp(self):
        super().setUp()
        self.give_name(self.owner, "Gladiator Owl")      # a real account without a name is sent to choose one first

    def test_the_navigation_has_no_arena_link(self):
        for client in (self.owner_client, Client()):
            home = client.get("/").content.decode()
            self.assertNotIn("/skills/arena/", home)
            self.assertNotIn("Challenge Arena", home)

    def test_my_fighters_page_and_the_profile_tabs_have_no_publish_challenge_or_delete(self):
        html = self.owner_client.get("/skills/").content.decode()
        pages = [html[html.index('class="sk-wrap'):].split("<footer")[0]]
        for tab in ("fighters", "skill-files"):
            html = self.owner_client.get(f"/users/profile/?tab={tab}").content.decode()
            start = html.index(f'id="tab-{tab}"')
            panel = html[start:html.index('id="tab-', start + 10)]
            pages.append(re.sub(r"<(script|style).*?</\1>", " ", panel, flags=re.S))
        for html in pages:
            for gone in ("Publish", "Unpublish", "Challenge", "Arena", "Delete", "Remove file", "/delete/", "/sharing/"):
                self.assertNotIn(gone, html)

    def test_the_fight_page_of_an_old_challenge_does_not_link_to_the_arena(self):
        match = self.challenge_and_run()
        page = self.owner_client.get(page_url(match)).content.decode()
        self.assertNotIn("/skills/arena/", page)
        self.assertNotIn("/skills/challenges/", page)
        self.assertIn("Back to My Artificial Gladiators", page)


class VersionHistorySectionTests(PastChallengeTestCase):
    """The calendar and the version history card are one section, below the skills and above the buttons."""

    def test_the_calendar_comes_right_above_its_version_card_in_one_section(self):
        self.give_name(self.owner, "Gladiator Owl")
        html = self.owner_client.get(PROFILE_TAB).content.decode()
        pk = self.mine.pk
        article = html[html.index(f'id="fighter-{pk}"'):]
        article = article[:article.index("</article>")]
        section = re.search(rf'<section class="vh-card[^"]*" id="vh-{pk}-card"(.*?)</section>', article, flags=re.S)
        self.assertIsNotNone(section)
        body = section.group(1)
        self.assertLess(body.index(f'id="vh-{pk}-grid"'), body.index(f'id="vh-{pk}-detail"'))
        self.assertIn(f'id="vh-{pk}-list"', body)
        self.assertIn("Show all versions", body)
        self.assertLess(article.index("Skills in this version"), article.index(f'id="vh-{pk}-card"'))
        self.assertLess(article.index(f'id="vh-{pk}-card"'), article.index(f"/skills/{pk}/edit/"))

    def test_the_json_gives_each_version_a_time_for_the_day_squares(self):
        fighters.save_version(self.mine, loadout(name="Queen Hunter", weight=3), editor=self.owner)
        data = self.owner_client.get(reverse("skills:versions_json", args=[self.mine.pk])).json()
        self.assertEqual([v["number"] for v in data["versions"]], [1, 2])
        for version in data["versions"]:
            self.assertRegex(version["created_at"], r"^\d{4}-\d\d-\d\dT")
            self.assertTrue(version["view_url"])
            self.assertTrue(version["restore_url"])
        first, second = data["versions"]
        self.assertEqual((first["version_number"], first["is_current"], second["is_current"]), (1, False, True))
        self.assertEqual(first["skill_id"], self.mine.versions.get(number=1).pk)
        self.assertEqual(second["url"], reverse("skills:version", args=[self.mine.pk, 2]) + "?next=profile")


class OldChallengeTests(PastChallengeTestCase):
    def test_an_old_replay_never_shows_the_other_fighters_skills_even_if_they_were_shared_before(self):
        SkillFighter.objects.filter(pk=self.theirs.pk).update(is_published=True, share_skills=True)
        match = self.challenge_and_run()
        mine_at, theirs_at = self.side(match, self.mine), self.side(match, self.theirs)
        view = self.owner_client.get(status_url(match)).json()["replay"]
        self.assertEqual(view["private_sides"], [theirs_at])
        self.assertEqual(view["cards"][theirs_at], [])
        self.assertTrue(view["cards"][mine_at])
        other_view = self.other_client.get(status_url(match)).json()["replay"]
        self.assertEqual(other_view["private_sides"], [mine_at])

    def test_both_owners_open_an_old_challenge_and_a_stranger_does_not(self):
        match = self.challenge_and_run()
        for client in (self.owner_client, self.other_client):
            self.assertEqual(client.get(page_url(match)).status_code, 200)
            self.assertEqual(client.get(status_url(match)).json()["state"], "done")
        self.assertEqual(Client().get(page_url(match)).status_code, 404)


class WinWordingTests(PastChallengeTestCase):
    def test_the_win_line_names_the_fighter_and_the_turn(self):
        decisions = [{"ev": 73, "side": 0, "turn": 74, "fired": {"rule": "win_now", "value": 0, "text": "Take the win."}}]
        messages = replay.build_messages("chess", ["Queen Hunter", "Bo"], decisions)
        self.assertEqual(messages[0]["text"], "Turn 74: Queen Hunter wins the game.")
        self.assertEqual(replay.build_messages("chess", ["A", "Bo"], [{**decisions[0], "side": 1}])[0]["text"],
                         "Turn 74: Bo wins the game.")

    def test_result_sentences_read_naturally_for_every_ending(self):
        def outcome(reason, winner):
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
