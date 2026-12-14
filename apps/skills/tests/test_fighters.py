from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase, override_settings

from apps.skills import conf, fighters, presets, registry, service
from apps.skills.locks import check_locked_version, lock_for
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.replay import build_replay_payload
from apps.skills.service import queue_match, run_match_now
from apps.skills.validation import SkillValidationError, loadout_sha256, validate_loadout


def loadout(name="Queen Hunter", game="chess", weight=5):
    return {"format_version": 1, "game": game, "name": name,
            "skills": [{"rule": next(iter(registry.catalog(game))), "weight": weight}]}


class SkillsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Creating a user is slow (password hashing); do it once per class, not once per test.
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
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
        pair = [presets.ready_fighters("breakthrough")[0], presets.sparring_bot("breakthrough")]
        with self.assertRaises(fighters.GameNotEnabled):
            service.start_fight(self.owner, "breakthrough", pair)
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_start_fight_queues_an_enabled_game(self):
        pair = [presets.ready_fighters("chess")[0], presets.sparring_bot("chess")]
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


class DeleteTests(SkillsTestCase):
    def test_delete_is_soft_and_keeps_every_version(self):
        fighter, v1 = fighters.create_fighter(self.owner, loadout())
        fighters.save_version(fighter, loadout("Newer"), editor=self.owner)
        fighter.is_published = fighter.accepts_challenges = True
        fighter.save()
        fighters.delete_fighter(fighter, user=self.owner)
        fighter.refresh_from_db()
        self.assertTrue(fighter.is_deleted)
        self.assertFalse(fighter.is_published or fighter.accepts_challenges)
        self.assertEqual(fighter.versions.count(), 2)
        self.assertEqual(SkillFighterVersion.objects.get(pk=v1.pk).loadout["name"], "Queen Hunter")
        self.assertEqual(fighters.list_fighters(self.owner).count(), 0)

    def test_others_cannot_delete(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout())
        with self.assertRaises(fighters.NotAllowed):
            fighters.delete_fighter(fighter, user=self.other)
        fighter.refresh_from_db()
        self.assertFalse(fighter.is_deleted)

    def test_old_replays_still_work_after_the_fighter_is_deleted(self):
        fighter, version = fighters.create_fighter(self.owner, presets.ready_fighters("chess")[0])
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                match = queue_match(self.owner, "chess", [version.loadout, presets.sparring_bot("chess")])
        run_match_now(match.pk)
        before = build_replay_payload(SkillMatch.objects.get(pk=match.pk))
        self.assertEqual(before["status"], SkillMatch.Status.FINISHED)
        self.assertTrue(before["moves"])

        fighters.save_version(fighter, loadout("Edited"), editor=self.owner)
        fighters.delete_fighter(fighter, user=self.owner)
        SkillFighter.objects.filter(pk=fighter.pk).delete()

        after = build_replay_payload(SkillMatch.objects.get(pk=match.pk))
        self.assertEqual(after, before)
        self.assertEqual(after["fighters"][0]["sha256"], version.sha256)


class OwnershipTests(SkillsTestCase):
    def setUp(self):
        super().setUp()
        self.fighter, _ = fighters.create_fighter(self.owner, loadout())

    def test_only_the_owner_can_edit_and_delete(self):
        for user in (self.other, AnonymousUser(), None):
            self.assertFalse(fighters.can_edit(user, self.fighter))
            self.assertFalse(fighters.can_delete(user, self.fighter))
        self.assertTrue(fighters.can_edit(self.owner, self.fighter))
        self.assertTrue(fighters.can_delete(self.owner, self.fighter))

    def test_nobody_can_edit_or_delete_a_deleted_fighter(self):
        fighters.delete_fighter(self.fighter, user=self.owner)
        self.assertFalse(fighters.can_edit(self.owner, self.fighter))
        self.assertFalse(fighters.can_delete(self.owner, self.fighter))
        with self.assertRaises(fighters.NotAllowed):
            fighters.save_version(self.fighter, loadout("Back"), editor=self.owner)

    def test_skills_are_private_to_the_owner_by_default(self):
        self.assertTrue(fighters.can_view_skills(self.owner, self.fighter))
        self.assertFalse(fighters.can_view_skills(self.other, self.fighter))
        self.assertFalse(fighters.can_view_skills(AnonymousUser(), self.fighter))

    def test_publishing_alone_does_not_show_skills(self):
        self.fighter.is_published = True
        self.assertFalse(fighters.can_view_skills(self.other, self.fighter))
        self.assertFalse(fighters.can_view_skills(AnonymousUser(), self.fighter))

    def test_skills_show_only_when_published_and_shared(self):
        self.fighter.is_published = self.fighter.share_skills = True
        self.assertTrue(fighters.can_view_skills(self.other, self.fighter))
        self.assertTrue(fighters.can_view_skills(AnonymousUser(), self.fighter))

    def test_sharing_an_unpublished_fighter_shows_nothing(self):
        self.fighter.share_skills = True
        self.assertFalse(fighters.can_view_skills(self.other, self.fighter))

    def test_nobody_sees_the_skills_of_a_deleted_fighter(self):
        self.fighter.is_published = self.fighter.share_skills = True
        self.fighter.is_deleted = True
        self.assertFalse(fighters.can_view_skills(self.owner, self.fighter))
        self.assertFalse(fighters.can_view_skills(self.other, self.fighter))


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

    def test_a_lock_still_works_after_the_fighter_is_deleted(self):
        fighters.delete_fighter(self.fighter, user=self.owner)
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
        # Simulates a database edit behind the app's back (save() refuses to change a version).
        SkillFighterVersion.objects.filter(pk=self.v1.pk).update(loadout=changed)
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
