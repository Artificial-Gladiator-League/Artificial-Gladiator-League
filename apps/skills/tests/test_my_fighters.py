"""My fighters on the profile page: who sees it, version history, restore, delete, and old replays."""
from django.test import Client, override_settings

from apps.skills import fighters
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.tests.test_arena import ArenaTestCase, CHALLENGES
from apps.skills.tests.test_fighters import loadout
from apps.skills.tests.test_fights import page_url, status_url
from apps.skills.tests.test_views import form, visible_text

PROFILE = "/users/profile/"
PROFILE_TAB = f"{PROFILE}?tab=fighters"
NEXT = "?next=profile"
TAKE_SENTENCE = "Take valuable pieces."


def versions_of(fighter):
    return list(SkillFighterVersion.objects.filter(fighter=fighter).order_by("number")
                .values_list("number", "loadout", "sha256", "created_at"))


class ProfileFightersTests(ArenaTestCase):
    def setUp(self):
        super().setUp()
        self.give_name(self.owner, "Gladiator Owl")     # a real account without a name is sent to choose one first
        self.give_name(self.other, "Gladiator Fox")
    def test_only_the_owner_sees_the_section(self):
        mine_page = self.owner_client.get(PROFILE)
        self.assertContains(mine_page, 'id="tab-fighters"')
        self.assertContains(mine_page, 'data-tab="fighters"')
        self.assertContains(mine_page, "Queen Hunter")
        self.assertNotContains(mine_page, "Rook Roller")

        for viewer in (self.other_client, Client()):
            seen = viewer.get(f"/users/profile/@owner/", follow=True)
            self.assertNotContains(seen, 'id="tab-fighters"')
            self.assertNotContains(seen, "Queen Hunter")
        self.assertNotContains(self.other_client.get(PROFILE), "Queen Hunter")
        self.assertEqual(Client().get(PROFILE).status_code, 302)

    def test_fighters_are_grouped_by_game_with_their_status_and_record(self):
        with override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]):
            bt, _ = fighters.create_fighter(self.owner, loadout(name="Wall Builder", game="breakthrough"))
            page = self.owner_client.get(PROFILE)
            groups = page.context["skill_groups"]
            self.assertEqual([g["game"] for g in groups], ["chess", "breakthrough"])
            self.assertEqual([r["fighter"] for r in groups[0]["rows"]], [self.mine])
            self.assertEqual([r["fighter"] for r in groups[1]["rows"]], [bt])
            self.assertContains(page, "Not published")
            self.assertContains(page, "No challenges")
            self.assertContains(page, "Skills private")
            self.assertContains(page, "0 wins, 0 losses, 0 draws")

            self.open_up(self.mine, share=True)
            page = self.owner_client.get(PROFILE)
            self.assertContains(page, "Published")
            self.assertContains(page, "Accepts challenges")
            self.assertContains(page, "Skills shared")

    def test_a_game_with_no_fighters_still_offers_build_and_upload(self):
        with override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]):
            page = self.owner_client.get(PROFILE)
            self.assertContains(page, "You have no Breakthrough fighters yet")
            self.assertContains(page, "/skills/new/?game=breakthrough")
            self.assertContains(page, "/skills/new/?game=breakthrough&amp;tab=upload")

    def test_no_section_without_an_open_game(self):
        with override_settings(SKILLS_ENABLED_GAMES=[]):
            self.assertNotContains(self.owner_client.get(PROFILE), 'id="tab-fighters"')

    def test_names_are_escaped_in_the_profile_section_and_history(self):
        SkillFighter.objects.filter(pk=self.mine.pk).update(name="<script>alert(1)</script>")
        for url in (PROFILE, f"/skills/{self.mine.pk}/history/", f"/skills/{self.mine.pk}/delete/{NEXT}"):
            body = self.owner_client.get(url).content.decode()
            self.assertNotIn("<script>alert(1)</script>", body, url)
            self.assertIn("&lt;script&gt;alert(1)", body, url)

    def test_actions_from_the_profile_come_back_to_the_profile_tab(self):
        self.give_name(self.owner, "Renamed")      # a saved fighter always takes its owner's gladiator name
        pk = self.mine.pk
        publish = self.owner_client.post(f"/skills/{pk}/sharing/", {"action": "publish", "next": "profile"})
        self.assertRedirects(publish, PROFILE_TAB, fetch_redirect_response=False)
        self.assertTrue(SkillFighter.objects.get(pk=pk).is_published)
        # The same switch from /skills/ still returns to /skills/.
        plain = self.owner_client.post(f"/skills/{pk}/sharing/", {"action": "unpublish"})
        self.assertRedirects(plain, f"/skills/#fighter-{pk}", fetch_redirect_response=False)

        edit = self.owner_client.post(f"/skills/{pk}/edit/{NEXT}", form(name="Renamed"))
        self.assertRedirects(edit, PROFILE_TAB, fetch_redirect_response=False)
        self.assertEqual(SkillFighter.objects.get(pk=pk).name, "Renamed")
        self.assertRedirects(self.owner_client.post(f"/skills/{pk}/edit/", form(name="Renamed")), "/skills/",
                             fetch_redirect_response=False)

        # Only the profile tab is a valid way back, so ?next= cannot send anyone elsewhere.
        evil = self.owner_client.post(f"/skills/{pk}/sharing/", {"action": "publish", "next": "https://evil.example/"})
        self.assertEqual(evil["Location"], f"/skills/#fighter-{pk}")

    def test_the_profile_buttons_point_at_the_existing_skills_pages(self):
        page = self.owner_client.get(PROFILE).content.decode()
        pk = self.mine.pk
        for url in (f"/skills/{pk}/edit/{NEXT}", f"/skills/{pk}/delete/{NEXT}", f"/skills/{pk}/history/{NEXT}",
                    f"/skills/{pk}/sharing/", "/skills/fight/"):
            self.assertIn(f'"{url}"', page)
        self.assertIn('name="next" value="profile"', page)

    def test_the_old_my_fighters_page_still_works_and_links_to_the_history(self):
        page = self.owner_client.get("/skills/")
        self.assertContains(page, "Queen Hunter")
        self.assertContains(page, f'/skills/{self.mine.pk}/history/')
        self.assertContains(page, f"/skills/{self.mine.pk}/edit/")
        self.assertNotContains(page, 'name="next"')


class VersionHistoryTests(ArenaTestCase):
    def setUp(self):
        super().setUp()
        self.give_name(self.owner, "Queen Hunter")      # a restored version takes the owner's gladiator name
        fighters.save_version(self.mine, loadout(name="Queen Hunter Two", weight=-4), editor=self.owner)
        fighters.save_version(self.mine, loadout(name="Queen Hunter Three", weight=9), editor=self.owner)
        self.url = f"/skills/{self.mine.pk}/history/"

    def test_the_owner_reads_every_version_in_plain_words_and_sees_which_is_current(self):
        page = self.owner_client.get(self.url)
        text = visible_text(page)
        for number in (1, 2, 3):
            self.assertIn(f"Version {number}", text)
        self.assertEqual(page.content.decode().count("sk-badge sk-badge--on"), 1)
        self.assertIn("Current", text)
        self.assertIn(TAKE_SENTENCE, text)
        self.assertIn("Avoid it a fair amount (-4)", text)
        self.assertNotIn("capture_value", text)
        self.assertNotIn("json", text.lower())
        self.assertNotIn("sha", text.lower())
        self.assertContains(page, "Queen Hunter Two")
        self.assertEqual(page.content.decode().count("Restore this version"), 2)  # not on the current one

    def test_any_old_version_can_be_opened_and_read(self):
        page = self.owner_client.get(f"/skills/{self.mine.pk}/versions/2/")
        self.assertEqual(page.status_code, 200)
        text = visible_text(page)
        self.assertIn("Queen Hunter Two", text)
        self.assertIn("Avoid it a fair amount (-4)", text)
        self.assertNotIn("capture_value", text)
        self.assertContains(page, "Restore this version")
        current = self.owner_client.get(f"/skills/{self.mine.pk}/versions/3/")
        self.assertContains(current, "Current")
        self.assertNotContains(current, "Restore this version")
        self.assertEqual(self.owner_client.get(f"/skills/{self.mine.pk}/versions/9/").status_code, 404)

    def test_restoring_saves_a_new_version_and_leaves_the_old_ones_alone(self):
        before = versions_of(self.mine)
        response = self.owner_client.post(f"/skills/{self.mine.pk}/versions/1/restore/{NEXT}")
        self.assertRedirects(response, f"{self.url}{NEXT}", fetch_redirect_response=False)

        after = versions_of(self.mine)
        self.assertEqual(after[:3], before)  # versions 1, 2 and 3 are exactly as they were
        self.assertEqual([v[0] for v in after], [1, 2, 3, 4])
        self.assertEqual((after[3][1], after[3][2]), (before[0][1], before[0][2]))  # same skills, same hash
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.name, "Queen Hunter")
        page = self.owner_client.get(self.url)
        self.assertContains(page, "Saved version 4 of Queen Hunter with the skills of version 1.")
        self.assertEqual(self.owner_client.get(f"/skills/{self.mine.pk}/versions/4/").context["is_current"], True)
        self.assertEqual(self.owner_client.get(f"/skills/{self.mine.pk}/versions/3/").context["is_current"], False)

    def test_restoring_the_current_skills_again_changes_nothing(self):
        self.owner_client.post(f"/skills/{self.mine.pk}/versions/1/restore/")
        self.assertEqual(len(versions_of(self.mine)), 4)
        for number in (4, 1):  # the current version, and the old one that now matches it
            response = self.owner_client.post(f"/skills/{self.mine.pk}/versions/{number}/restore/", follow=True)
            self.assertContains(response, "already has these skills")
        self.assertEqual(len(versions_of(self.mine)), 4)

    def test_restore_is_post_only(self):
        self.assertEqual(self.owner_client.get(f"/skills/{self.mine.pk}/versions/1/restore/").status_code, 405)
        self.assertEqual(len(versions_of(self.mine)), 3)

    def test_nobody_else_can_read_or_restore_and_a_visitor_is_sent_to_sign_in(self):
        before = versions_of(self.mine)
        urls = [self.url, f"/skills/{self.mine.pk}/versions/1/"]
        for client in (self.other_client, Client()):
            for url in urls:
                self.assertIn(client.get(url).status_code, (302, 404), url)
            self.assertIn(client.post(f"/skills/{self.mine.pk}/versions/1/restore/").status_code, (302, 404))
        for url in urls:
            self.assertEqual(self.other_client.get(url).status_code, 404, url)
            self.assertNotIn("Queen Hunter", self.other_client.get(url).content.decode())
        self.assertEqual(self.other_client.post(f"/skills/{self.mine.pk}/versions/1/restore/").status_code, 404)
        self.assertEqual(Client().post(f"/skills/{self.mine.pk}/versions/1/restore/").status_code, 302)
        self.assertEqual(versions_of(self.mine), before)

    def test_a_version_of_another_fighter_cannot_be_restored_through_this_one(self):
        # Version numbers are per fighter: the other owner's fighter has a version 1 too.
        before = versions_of(self.theirs)
        self.assertEqual(self.owner_client.post(f"/skills/{self.theirs.pk}/versions/1/restore/").status_code, 404)
        self.assertEqual(versions_of(self.theirs), before)
        theirs_v1 = SkillFighterVersion.objects.get(fighter=self.theirs, number=1)
        with self.assertRaises(fighters.NotAllowed):
            fighters.restore_version(self.mine, theirs_v1, user=self.owner)

    def test_restoring_goes_through_the_same_checks_as_saving(self):
        with override_settings(SKILLS_RATE_LIMITS={"save": "1/h"}):
            self.assertRedirects(self.owner_client.post(f"/skills/{self.mine.pk}/versions/1/restore/"), self.url,
                                 fetch_redirect_response=False)
            again = self.owner_client.post(f"/skills/{self.mine.pk}/versions/2/restore/", follow=True)
            self.assertContains(again, "saving too quickly")
        self.assertEqual(len(versions_of(self.mine)), 4)

    def test_a_deleted_fighters_history_is_closed(self):
        fighters.delete_fighter(self.mine, user=self.owner)
        for url in (self.url, f"/skills/{self.mine.pk}/versions/1/"):
            self.assertEqual(self.owner_client.get(url).status_code, 404, url)
        self.assertEqual(self.owner_client.post(f"/skills/{self.mine.pk}/versions/1/restore/").status_code, 404)
        self.assertEqual(len(versions_of(self.mine)), 3)


class OwnershipOnEveryActionTests(ArenaTestCase):
    def test_another_user_gets_a_404_and_changes_nothing_on_every_action(self):
        pk = self.mine.pk
        before_fighter = SkillFighter.objects.filter(pk=pk).values().get()
        before_versions = versions_of(self.mine)
        actions = [
            ("post", f"/skills/{pk}/sharing/{NEXT}", {"action": "publish", "next": "profile"}),
            ("get", f"/skills/{pk}/edit/{NEXT}", None),
            ("post", f"/skills/{pk}/edit/{NEXT}", form(name="Hijacked")),
            ("get", f"/skills/{pk}/delete/{NEXT}", None),
            ("post", f"/skills/{pk}/delete/{NEXT}", {}),
            ("get", f"/skills/{pk}/history/{NEXT}", None),
            ("get", f"/skills/{pk}/versions/1/{NEXT}", None),
            ("post", f"/skills/{pk}/versions/1/restore/{NEXT}", {}),
            ("post", "/skills/fight/", {"fighter": pk, "opponent": "sparring"}),
        ]
        for method, url, data in actions:
            response = getattr(self.other_client, method)(url, data) if data is not None else getattr(self.other_client, method)(url)
            self.assertEqual(response.status_code, 404, f"{method} {url}")
        self.assertEqual(SkillFighter.objects.filter(pk=pk).values().get(), before_fighter)
        self.assertEqual(versions_of(self.mine), before_versions)
        self.assertFalse(SkillMatch.objects.exists())


class DeleteFromTheProfileTests(ArenaTestCase):
    def setUp(self):
        super().setUp()
        self.give_name(self.owner, "Gladiator Owl")     # a real account without a name is sent to choose one first

    def test_delete_asks_first_and_then_the_fighter_leaves_the_list(self):
        pk = self.mine.pk
        confirm = self.owner_client.get(f"/skills/{pk}/delete/{NEXT}")
        self.assertContains(confirm, "Delete Queen Hunter?")
        self.assertContains(confirm, f'action="/skills/{pk}/delete/{NEXT}"')
        self.assertContains(confirm, f'href="{PROFILE_TAB}"')  # "Keep it" returns to the profile
        self.assertFalse(SkillFighter.objects.get(pk=pk).is_deleted)  # opening the page deletes nothing

        done = self.owner_client.post(f"/skills/{pk}/delete/{NEXT}")
        self.assertRedirects(done, PROFILE_TAB, fetch_redirect_response=False)
        self.assertTrue(SkillFighter.objects.get(pk=pk).is_deleted)
        page = self.owner_client.get(PROFILE_TAB)
        self.assertNotIn("Queen Hunter", [r["fighter"].name for g in page.context["skill_groups"] for r in g["rows"]])
        self.assertContains(page, "Deleted fighters are not listed here")
        self.assertNotContains(self.owner_client.get("/skills/"), 'id="fighter-%d"' % pk)

    def test_old_replays_and_challenge_results_still_open_after_either_fighter_is_deleted(self):
        match = self.challenge_and_run()
        self.assertEqual(match.status, SkillMatch.Status.FINISHED)

        self.owner_client.post(f"/skills/{self.mine.pk}/delete/{NEXT}")
        fighters.delete_fighter(self.theirs, user=self.other)
        self.assertTrue(SkillFighter.objects.get(pk=self.mine.pk).is_deleted)

        for client in (self.owner_client, self.other_client):
            self.assertEqual(client.get(page_url(match)).status_code, 200)
            body = client.get(status_url(match)).json()
            self.assertEqual(body["state"], "done")
            self.assertTrue(body["replay"]["moves"])
            names = [f["name"] for f in body["replay"]["fighters"]]
            self.assertEqual(sorted(names), ["Queen Hunter", "Rook Roller"])
            listing = client.get(CHALLENGES)
            self.assertContains(listing, "Watch the replay")
            self.assertContains(listing, page_url(match))
        self.assertContains(self.owner_client.get(CHALLENGES), "You deleted Queen Hunter")
        self.assertContains(self.owner_client.get(CHALLENGES), "Rook Roller was deleted by its owner")
        self.assertContains(self.other_client.get(CHALLENGES), "You deleted Rook Roller")
        # A deleted fighter cannot be fought or edited any more, but its record of the match is kept.
        self.assertEqual(self.owner_client.get(f"/skills/{self.mine.pk}/edit/").status_code, 404)
        self.assertEqual(self.owner_client.post("/skills/fight/", {"fighter": self.mine.pk, "opponent": "sparring"}).status_code, 404)

    def test_a_deleted_fighter_cannot_be_challenged(self):
        self.open_up(self.theirs)
        fighters.delete_fighter(self.theirs, user=self.other)
        response, _ = self.challenge()
        self.assertNotEqual(response.status_code, 302)
        self.assertFalse(SkillMatch.objects.exists())
