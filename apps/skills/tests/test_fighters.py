from unittest import mock

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.skills import conf, fighters, registry, service
from apps.skills.locks import check_locked_version, lock_for
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.replay import build_replay_payload
from apps.skills.service import queue_match, run_match_now
from apps.skills.validation import SkillValidationError, loadout_sha256, validate_loadout
from apps.users.erasure import erase_account
from apps.skills.tests import samples


def loadout(name="Queen Hunter", game="chess", weight=5):
    return {"format_version": 1, "game": game, "name": name,
            "skills": [{"rule": next(iter(registry.catalog(game))), "weight": weight}]}


class SkillsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Creating a user is slow (password hashing); do it once per class, not once per test.
        users = get_user_model().objects
        cls.owner = users.create_user("owner", password="pw")
        cls.other = users.create_user("other", password="pw")

    @staticmethod
    def give_name(user, name):
        """Give a test user a gladiator name the way the claim page does: with a queryset UPDATE."""
        type(user).objects.filter(pk=user.pk).update(ai_name=name, gladiator_name_key=name.casefold())
        user.ai_name, user.gladiator_name_key, user._ai_name_snapshot = name, name.casefold(), name


@override_settings(SKILLS_ENABLED_GAMES=["chess"])      # most of these tests need a game that is switched off
class EnabledGamesTests(SkillsTestCase):
    def test_default_is_every_game_that_has_a_replay_page(self):
        from django.conf import settings
        with override_settings():
            del settings.SKILLS_ENABLED_GAMES        # the built-in default, not this class's setting
            self.assertEqual(conf.enabled_games(), ["chess", "breakthrough", "israelis", "israelis_holdem"])
            self.assertEqual([game for game, _ in registry.enabled_game_choices()], conf.enabled_games())

    def test_every_game_on_by_default_has_a_replay_page(self):
        """Turning a game on without a replay page would send people to a 404 after their first fight."""
        from apps.skills import views
        self.assertLessEqual(set(conf.DEFAULT_ENABLED_GAMES), set(views.REPLAY_GAMES))

    @override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough", "not_a_game"])
    def test_setting_controls_the_list_and_ignores_unknown_games(self):
        self.assertEqual(conf.enabled_games(), ["chess", "breakthrough"])
        self.assertTrue(conf.is_game_enabled("breakthrough"))
        self.assertFalse(conf.is_game_enabled("israelis"))

    def test_the_engine_still_knows_all_four_games(self):
        self.assertEqual(len(registry.GAMES), 4)
        self.assertEqual(len(registry.catalog("israelis_holdem")) > 0, True)

    def test_cannot_save_a_fighter_for_a_game_that_is_not_enabled(self):
        with self.assertRaises(fighters.GameNotEnabled):
            fighters.create_fighter(self.owner, loadout(game="breakthrough"))
        self.assertEqual(SkillFighter.objects.count(), 0)

    @override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"])
    def test_enabling_a_game_lets_users_save_for_it(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout(game="breakthrough"))
        self.assertEqual(fighter.game, "breakthrough")

    def test_my_fighters_list_hides_games_that_are_not_enabled(self):
        with override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]):
            fighters.create_fighter(self.owner, loadout(game="breakthrough"))
            fighters.create_fighter(self.owner, loadout())
            self.assertEqual(fighters.list_fighters(self.owner).count(), 2)
        self.assertEqual([f.game for f in fighters.list_fighters(self.owner)], ["chess"])

    def test_start_fight_refuses_a_game_that_is_not_enabled(self):
        pair = [samples.fighters("breakthrough")[0], samples.opponent("breakthrough")]
        with self.assertRaises(fighters.GameNotEnabled):
            service.start_fight(self.owner, "breakthrough", pair)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_start_fight_queues_an_enabled_game(self):
        pair = [samples.fighters("chess")[0], samples.opponent("chess")]
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            match = service.start_fight(self.owner, "chess", pair)
        self.assertEqual(match.game, "chess")

    def test_user_facing_prompt_and_rule_list_refuse_a_game_that_is_not_enabled(self):
        with self.assertRaises(fighters.GameNotEnabled):
            service.ai_prompt_for_users("israelis")
        with self.assertRaises(fighters.GameNotEnabled):
            service.rule_summary_for_users("israelis")
        self.assertIn("chess", service.ai_prompt_for_users("chess"))
        self.assertTrue(service.rule_summary_for_users("chess"))
        # the internal versions still work for tests
        self.assertTrue(registry.rule_summary("israelis"))


class VersionTests(SkillsTestCase):
    def test_creating_a_fighter_saves_version_one_with_a_server_hash(self):
        fighter, version = fighters.create_fighter(self.owner, loadout())
        self.assertEqual((fighter.owner, fighter.game, fighter.name), (self.owner, "chess", "Queen Hunter"))
        self.assertEqual(version.number, 1)
        self.assertEqual(version.sha256, loadout_sha256(version.loadout))
        self.assertEqual(len(version.sha256), 64)
        self.assertFalse(fighter.share_skills)
        self.assertFalse(fighter.is_published)
        self.assertEqual((fighter.wins, fighter.losses, fighter.draws), (0, 0, 0))

    def test_the_stored_json_is_normalized(self):
        data = loadout()
        data["skills"][0]["weight"] = 5.0
        _, version = fighters.create_fighter(self.owner, data)
        self.assertEqual(version.loadout["skills"][0]["weight"], 5)
        self.assertEqual(version.sha256, loadout_sha256(validate_loadout(loadout())))

    def test_invalid_data_saves_nothing(self):
        with self.assertRaises(SkillValidationError):
            fighters.create_fighter(self.owner, {"game": "chess"})
        self.assertEqual(SkillFighter.objects.count(), 0)

    def test_guests_cannot_save(self):
        with self.assertRaises(fighters.NotAllowed):
            fighters.create_fighter(AnonymousUser(), loadout())
        with self.assertRaises(fighters.NotAllowed):
            fighters.create_fighter(None, loadout())

    def test_each_edit_makes_a_new_version_and_old_ones_stay_the_same(self):
        fighter, v1 = fighters.create_fighter(self.owner, loadout("First", weight=3))
        v2 = fighters.save_version(fighter, loadout("Second", weight=7), editor=self.owner)
        v3 = fighters.save_version(fighter, loadout("Third", weight=-2), editor=self.owner)
        self.assertEqual([v.number for v in fighter.versions.all()], [1, 2, 3])
        self.assertEqual(fighter.name, "Third")
        again = SkillFighterVersion.objects.get(pk=v1.pk)
        self.assertEqual((again.loadout, again.sha256), (v1.loadout, v1.sha256))
        self.assertEqual(again.loadout["name"], "First")
        self.assertNotEqual(v2.sha256, v3.sha256)

    def test_a_saved_version_cannot_be_changed(self):
        _, version = fighters.create_fighter(self.owner, loadout())
        version.loadout = loadout("Changed")
        with self.assertRaises(ValueError):
            version.save()
        self.assertEqual(SkillFighterVersion.objects.get(pk=version.pk).loadout["name"], "Queen Hunter")

    def test_an_edit_must_stay_in_the_fighters_game(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout())
        with override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]):
            with self.assertRaises(SkillValidationError):
                fighters.save_version(fighter, loadout(game="breakthrough"), editor=self.owner)
        self.assertEqual(fighter.versions.count(), 1)

    def test_another_user_cannot_save_a_version(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout())
        with self.assertRaises(fighters.NotAllowed):
            fighters.save_version(fighter, loadout("Hijacked"), editor=self.other)
        self.assertEqual(fighter.versions.count(), 1)


class ReplayAfterErasureTests(SkillsTestCase):
    def test_old_replays_still_work_after_the_fighter_is_gone(self):
        fighter, version = fighters.create_fighter(self.owner, samples.fighters("chess")[0])
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                match = queue_match(self.owner, "chess", [version.loadout, samples.opponent("chess")])
        run_match_now(match.pk)
        before = build_replay_payload(SkillMatch.objects.get(pk=match.pk))
        self.assertEqual(before["status"], SkillMatch.Status.FINISHED)
        self.assertTrue(before["moves"])

        fighters.save_version(fighter, loadout("Edited"), editor=self.owner)
        QuerySet.delete(SkillFighter.objects.filter(pk=fighter.pk))      # the row is gone, as after an account erasure

        after = build_replay_payload(SkillMatch.objects.get(pk=match.pk))
        self.assertEqual(after, before)
        self.assertEqual(after["fighters"][0]["sha256"], version.sha256)


class VersionsArePermanentTests(SkillsTestCase):
    def setUp(self):
        super().setUp()
        self.fighter, self.v1 = fighters.create_fighter(self.owner, loadout("First", weight=3))
        self.v2 = fighters.save_version(self.fighter, loadout("Second", weight=7), editor=self.owner)

    def test_there_is_no_way_to_delete_a_fighter_from_the_site(self):
        self.assertFalse(hasattr(fighters, "delete_fighter"))
        self.assertFalse(hasattr(fighters, "can_delete"))
        self.client.force_login(self.owner)
        for url in (f"/skills/{self.fighter.pk}/delete/", f"/skills/{self.fighter.pk}/delete/?next=profile"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
            self.assertEqual(self.client.post(url).status_code, 404, url)
        self.fighter.refresh_from_db()
        self.assertFalse(self.fighter.is_deleted)
        self.assertEqual(list(SkillFighterVersion.objects.filter(fighter=self.fighter).values_list("number", flat=True)),
                         [1, 2])

    def test_saving_to_a_slot_keeps_the_old_versions(self):
        same, v3 = fighters.save_to_slot(self.owner, loadout("Third", weight=-4))
        self.assertEqual((same.pk, v3.number), (self.fighter.pk, 3))
        self.assertEqual(SkillFighterVersion.objects.filter(fighter=self.fighter).count(), 3)
        self.assertEqual(SkillFighterVersion.objects.get(pk=self.v1.pk).loadout["name"], "First")

    def test_a_version_cannot_be_deleted(self):
        with self.assertRaises(ValueError):
            self.v1.delete()
        with self.assertRaises(ValueError):
            SkillFighterVersion.objects.filter(pk=self.v1.pk).delete()
        with self.assertRaises(ValueError):
            self.fighter.versions.all().delete()
        with self.assertRaises(ValueError):
            SkillFighterVersion.objects.all().delete()
        self.assertEqual(self.fighter.versions.count(), 2)

    def test_the_skills_and_the_number_cannot_be_updated(self):
        with self.assertRaises(ValueError):
            SkillFighterVersion.objects.filter(pk=self.v1.pk).update(loadout=loadout("Changed"))
        with self.assertRaises(ValueError):
            SkillFighterVersion.objects.filter(pk=self.v1.pk).update(number=9)
        self.v1.number = 9
        with self.assertRaises(ValueError):
            self.v1.save()
        again = SkillFighterVersion.objects.get(pk=self.v1.pk)
        self.assertEqual((again.number, again.loadout["name"]), (1, "First"))

    def test_there_is_no_route_that_deletes_a_version(self):
        from apps.skills import urls as skills_urls
        for route in skills_urls.urlpatterns:
            text = f"{route.pattern} {route.name}"
            self.assertFalse("version" in text and "delete" in text, text)
        self.client.force_login(self.owner)
        urls = [reverse("skills:version", args=[self.fighter.pk, 1]), reverse("skills:history", args=[self.fighter.pk]),
                reverse("skills:restore", args=[self.fighter.pk, 1]),
                reverse("skills:versions_json", args=[self.fighter.pk])]
        for url in urls:
            self.assertEqual(self.client.delete(url).status_code, 405, url)
        self.assertEqual(self.client.post(urls[0]).status_code, 405)
        self.assertEqual(self.fighter.versions.count(), 2)

    def test_restoring_adds_a_version_and_keeps_the_rest(self):
        self.give_name(self.owner, "Queen Hunter")
        self.client.force_login(self.owner)
        url = reverse("skills:restore", args=[self.fighter.pk, 1])
        response = self.client.post(url, {"return_to": "profile"})
        self.assertRedirects(response, f"{reverse('users:profile')}?tab=fighters#fighter-{self.fighter.pk}",
                             fetch_redirect_response=False)
        self.assertEqual([v.number for v in self.fighter.versions.all()], [1, 2, 3])
        self.assertEqual(self.fighter.versions.get(number=1).loadout["skills"][0]["weight"], 3)
        self.assertEqual(self.fighter.versions.get(number=3).loadout["skills"][0]["weight"], 3)

    def test_the_admin_cannot_delete_or_change_a_version(self):
        model_admin = admin.site._registry[SkillFighterVersion]
        request = RequestFactory().get("/")
        request.user = get_user_model().objects.create_superuser("root", password="pw")
        self.assertFalse(model_admin.has_delete_permission(request, self.v1))
        self.assertFalse(model_admin.has_change_permission(request, self.v1))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))
        self.assertFalse(admin.site._registry[SkillFighter].has_delete_permission(request, self.fighter))
        self.assertEqual(set(model_admin.readonly_fields), {"fighter", "number", "created_at", "loadout", "sha256"})

    @override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"])
    def test_erasing_an_account_removes_all_its_fighters_and_versions(self):
        leaving = get_user_model().objects.create_user("leaving", password="pw")
        staying = get_user_model().objects.create_user("staying", password="pw")
        built, _ = fighters.save_to_slot(leaving, loadout("Built"))
        fighters.save_version(built, loadout("Built 2", weight=6), editor=leaving)
        fighters.save_version(built, loadout("Built 3", weight=-2), editor=leaving)
        filed, _ = fighters.save_to_slot(leaving, loadout("Filed"), source=SkillFighter.Source.FILE)
        fighters.save_version(filed, loadout("Filed 2", weight=4), editor=leaving)
        bt_fighter, _ = fighters.save_to_slot(leaving, loadout("Climber", game="breakthrough"))
        gone, _ = fighters.save_to_slot(leaving, loadout("Gone", game="breakthrough", weight=2),
                                        source=SkillFighter.Source.FILE)
        fighters.save_version(gone, loadout("Gone 2", game="breakthrough", weight=3), editor=leaving)
        # Fighters that were soft-deleted before the site stopped offering it must still go with the account.
        SkillFighter.objects.filter(pk__in=[gone.pk, bt_fighter.pk]).update(is_deleted=True, slot_key=None)
        fighters.save_to_slot(leaving, loadout("Climber again", game="breakthrough"))     # a new one in the freed slot
        kept, kept_v1 = fighters.save_to_slot(staying, loadout("Stays"))

        ids = list(SkillFighter.objects.filter(owner=leaving).values_list("pk", flat=True))
        self.assertEqual(len(ids), 5)
        self.assertGreaterEqual(SkillFighterVersion.objects.filter(fighter_id__in=ids).count(), 9)

        erase_account(leaving)

        self.assertFalse(SkillFighter.objects.filter(pk__in=ids).exists())
        self.assertFalse(SkillFighterVersion.objects.filter(fighter_id__in=ids).exists())
        self.assertEqual(SkillFighterVersion.objects.filter(pk=kept_v1.pk, fighter=kept).count(), 1)   # others untouched
        with self.assertRaises(ValueError):                                 # the guards are still on
            SkillFighterVersion.objects.all().delete()

    def test_account_deletion_from_the_privacy_page_erases_fighters_and_versions(self):
        user = get_user_model().objects.create_user("gdpr", password="pw")
        fighter, _ = fighters.save_to_slot(user, loadout())
        fighters.save_version(fighter, loadout("Two", weight=2), editor=user)
        self.client.force_login(user)
        self.client.post(reverse("users:gdpr_delete"))
        self.assertFalse(get_user_model().objects.filter(pk=user.pk).exists())
        self.assertFalse(SkillFighter.objects.filter(pk=fighter.pk).exists())
        self.assertFalse(SkillFighterVersion.objects.filter(fighter_id=fighter.pk).exists())

    def test_a_fighter_cannot_be_hard_deleted_either(self):
        with self.assertRaises(ValueError):
            self.fighter.delete()
        with self.assertRaises(ValueError):
            SkillFighter.objects.filter(pk=self.fighter.pk).delete()
        with self.assertRaises(ValueError):
            self.owner.skill_fighters.all().delete()
        self.assertEqual(self.fighter.versions.count(), 2)


class VersionsJsonTests(SkillsTestCase):
    def setUp(self):
        super().setUp()
        self.fighter, _ = fighters.create_fighter(self.owner, loadout("First", weight=3))
        fighters.save_version(self.fighter, loadout("Second", weight=7), editor=self.owner)
        fighters.save_version(self.fighter, loadout("Third", weight=3), editor=self.owner)    # skills of version 1 again
        self.url = reverse("skills:versions_json", args=[self.fighter.pk])

    def test_the_owner_gets_every_version_oldest_first(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        data = response.json()
        self.assertEqual(data["current"], 3)
        self.assertEqual([v["number"] for v in data["versions"]], [1, 2, 3])
        first, _, third = data["versions"]
        self.assertEqual((first["source"], third["source"], third["restored_from"]), ("builder", "restore", 1))
        self.assertTrue(first["created_at"])
        self.assertTrue(first["skills"][0]["text"])
        self.assertEqual(first["restore_url"], reverse("skills:restore", args=[self.fighter.pk, 1]))

    def test_there_is_no_cap_on_the_number_of_versions(self):
        template = self.fighter.versions.get(number=1)
        SkillFighterVersion.objects.bulk_create(
            [SkillFighterVersion(fighter=self.fighter, number=n, loadout=template.loadout, sha256=template.sha256)
             for n in range(4, 131)])
        self.client.force_login(self.owner)
        self.assertEqual(len(self.client.get(self.url).json()["versions"]), 130)
        page = self.client.get(reverse("skills:history", args=[self.fighter.pk]) + "?page=2")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["page"].paginator.count, 130)

    def test_a_skill_file_fighter_reports_file_as_its_source(self):
        file_fighter, _ = fighters.save_to_slot(self.owner, loadout("Filed"), source=SkillFighter.Source.FILE)
        self.client.force_login(self.owner)
        data = self.client.get(reverse("skills:versions_json", args=[file_fighter.pk])).json()
        self.assertEqual(data["versions"][0]["source"], "file")

    def test_only_the_owner_can_read_it(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)          # a visitor is sent to log in
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url).status_code, 200)


class OwnershipTests(SkillsTestCase):
    def setUp(self):
        super().setUp()
        self.fighter, _ = fighters.create_fighter(self.owner, loadout())

    def test_only_the_owner_can_edit(self):
        for user in (self.other, AnonymousUser(), None):
            self.assertFalse(fighters.can_edit(user, self.fighter))
        self.assertTrue(fighters.can_edit(self.owner, self.fighter))

    def test_nobody_can_edit_a_fighter_that_was_deleted_before(self):
        SkillFighter.objects.filter(pk=self.fighter.pk).update(is_deleted=True)
        self.fighter.refresh_from_db()
        self.assertFalse(fighters.can_edit(self.owner, self.fighter))
        with self.assertRaises(fighters.NotAllowed):
            fighters.save_version(self.fighter, loadout("Back"), editor=self.owner)


class LockTests(SkillsTestCase):
    def setUp(self):
        super().setUp()
        self.fighter, self.v1 = fighters.create_fighter(self.owner, loadout("Locked", weight=4))
        self.lock = lock_for(self.v1)

    def check(self):
        return check_locked_version(self.lock["version_id"], self.lock["sha256"])

    def test_a_matching_lock_loads_that_version(self):
        result = self.check()
        self.assertTrue(result.ok)
        self.assertFalse(result.skip_and_flag)
        self.assertEqual(result.version.pk, self.v1.pk)
        self.assertEqual(result.loadout, self.v1.loadout)

    def test_new_versions_do_not_change_what_a_lock_loads(self):
        v2 = fighters.save_version(self.fighter, loadout("Locked", weight=9), editor=self.owner)
        result = self.check()
        self.assertTrue(result.ok)
        self.assertEqual(result.version.pk, self.v1.pk)
        self.assertNotEqual(result.version.pk, v2.pk)
        self.assertEqual(result.loadout["skills"][0]["weight"], 4)

    def test_a_lock_still_works_after_the_fighter_was_soft_deleted(self):
        SkillFighter.objects.filter(pk=self.fighter.pk).update(is_deleted=True)
        self.assertTrue(self.check().ok)

    def test_a_wrong_registered_hash_skips_and_flags(self):
        with self.assertLogs("apps.skills.locks", level="WARNING") as logs:
            result = check_locked_version(self.v1.pk, "0" * 64)
        self.assertTrue(result.skip_and_flag)
        self.assertIsNone(result.loadout)
        self.assertIn("SKILL_LOCK", logs.output[0])

    def test_a_missing_hash_skips(self):
        self.assertFalse(check_locked_version(self.v1.pk, "").ok)

    def test_tampered_stored_skills_skip_and_never_fall_back_to_another_version(self):
        fighters.save_version(self.fighter, loadout("Locked", weight=9), editor=self.owner)
        changed = loadout("Locked", weight=10)
        # Simulates a database edit behind the app's back (the model and its queryset both refuse to change a version).
        QuerySet.update(SkillFighterVersion.objects.filter(pk=self.v1.pk), loadout=changed)
        with self.assertLogs("apps.skills.locks", level="WARNING"):
            result = self.check()
        self.assertFalse(result.ok)
        self.assertIsNone(result.loadout)

    def test_a_changed_stored_hash_skips(self):
        SkillFighterVersion.objects.filter(pk=self.v1.pk).update(sha256="f" * 64)
        with self.assertLogs("apps.skills.locks", level="WARNING"):
            self.assertFalse(self.check().ok)

    def test_a_missing_version_skips_and_flags(self):
        with self.assertLogs("apps.skills.locks", level="WARNING"):
            self.assertFalse(check_locked_version(999999, self.lock["sha256"]).ok)
        with self.assertLogs("apps.skills.locks", level="WARNING"):
            self.assertFalse(check_locked_version(None, self.lock["sha256"]).ok)
