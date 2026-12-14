"""Qualification: counted fights per fighter and set of skills. No competition uses it yet."""
import logging
from datetime import timedelta
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.utils import timezone

from apps.skills import conf, fighters, presets, qualify, service
from apps.skills.engine import play_match
from apps.skills.locks import lock_for
from apps.skills.models import (SkillFighter, SkillFighterVersion, SkillMatch, SkillQualification,
                                SkillQualificationReset, SkillQualifiedFight)
from apps.skills.service import run_match_now
from apps.skills.tests.test_arena import THEIRS, ArenaTestCase
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import CHESS_FIGHTER, visible_text
from apps.skills.validation import validate_loadout

Status = SkillMatch.Status
TRADE = {"rule": "trade_when_ahead", "weight": 3}      # a rule with an option that has a default (margin 2)


def make(name="Key Test", *skills):
    return {"format_version": 1, "game": "chess", "name": name,
            "skills": list(skills) or [{"rule": "capture_value", "weight": 5}]}


class SkillsKeyTests(SkillsTestCase):
    def test_a_name_only_change_is_not_a_change(self):
        self.assertEqual(qualify.skills_key(make("Night Owl")), qualify.skills_key(make("Day Owl")))

    def test_numbers_are_normalized(self):
        five = make("Aa", {"rule": "capture_value", "weight": 5})
        five_point_zero = make("Aa", {"rule": "capture_value", "weight": 5.0})
        self.assertEqual(qualify.skills_key(five), qualify.skills_key(five_point_zero))
        self.assertNotEqual(qualify.skills_key(five), qualify.skills_key(make("Aa", {"rule": "capture_value", "weight": 6})))

    def test_an_option_left_out_equals_its_default(self):
        omitted, explicit = make("Aa", TRADE), make("Aa", {**TRADE, "margin": 2})
        self.assertEqual(qualify.skills_key(omitted), qualify.skills_key(explicit))
        self.assertNotEqual(qualify.skills_key(omitted), qualify.skills_key(make("Aa", {**TRADE, "margin": 3})))

    def test_skill_order_is_not_a_change_because_the_bot_plays_the_same_moves(self):
        first = [{"rule": "capture_value", "weight": 4}, {"rule": "control_center", "weight": 6}]
        one, other = make("Aa", *first), make("Aa", *reversed(first))
        self.assertEqual(qualify.skills_key(one), qualify.skills_key(other))
        rival = validate_loadout(CHESS_FIGHTER)
        for seed in ("a", "b", "c"):
            moves = [play_match("chess", [validate_loadout(side), rival], seed=seed).moves for side in (one, other)]
            self.assertEqual(moves[0], moves[1])

    def test_different_skills_or_game_are_different(self):
        base = make("Aa", {"rule": "capture_value", "weight": 5})
        self.assertNotEqual(qualify.skills_key(base), qualify.skills_key(make("Aa", {"rule": "control_center", "weight": 5})))
        self.assertNotEqual(qualify.skills_key(base), qualify.skills_key(make("Aa", {"rule": "capture_value", "weight": 5},
                                                                           {"rule": "give_check", "weight": 1})))


@override_settings(SKILLS_RATE_LIMITS={"challenge": "500/h", "challenge_target": "500/h"},
                   SKILLS_RECORD_PAIR_DAILY_LIMIT=100)
class QualifyTestCase(ArenaTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            users = get_user_model().objects
            cls.third = users.create_user("third", password="pw")
            cls.fourth = users.create_user("fourth", password="pw")

    def setUp(self):
        super().setUp()
        self.third_fighter, _ = fighters.create_fighter(self.third, {**THEIRS, "name": "Third One"})
        self.fourth_fighter, _ = fighters.create_fighter(self.fourth, {**THEIRS, "name": "Fourth One"})
        self.clients = {}
        for user in (self.owner, self.other, self.third, self.fourth):
            self.clients[user.pk] = Client()
            self.clients[user.pk].force_login(user)

    def fight(self, mine, target):
        target.refresh_from_db()
        if not target.is_published:
            self.open_up(target)
        return self.challenge_and_run(client=self.clients[mine.owner_id], mine=mine, target=target)

    def newest(self, fighter):
        return fighter.versions.order_by("-number").first()

    def done(self, fighter):
        return qualify.is_qualified(self.newest(fighter))[1]

    def row(self, fighter, version=None):
        key = qualify.skills_key((version or self.newest(fighter)).loadout)
        return SkillQualification.objects.filter(fighter=fighter, skills_key=key).first()


class CountingTests(QualifyTestCase):
    def test_a_finished_challenge_counts_once_for_both_fighters(self):
        match = self.fight(self.mine, self.theirs)
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        match.refresh_from_db()
        self.assertEqual(qualify.count_match(match), [])           # a second call adds nothing
        self.assertFalse(service.apply_record(match))
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        self.assertEqual(SkillQualifiedFight.objects.count(), 2)

    def test_the_opponent_owner_is_stored_with_each_counted_fight(self):
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.row(self.mine).fight_log.get().opponent_owner_id, self.other.pk)
        self.assertEqual(self.row(self.theirs).fight_log.get().opponent_owner_id, self.owner.pk)

    def test_a_failed_fight_does_not_count(self):
        self.open_up(self.theirs)
        self.challenge()
        with mock.patch("apps.skills.service.play_match", side_effect=RuntimeError("boom")):
            self.assertEqual(run_match_now(SkillMatch.objects.latest("pk").pk).status, Status.FAILED)
        self.assertEqual(SkillQualification.objects.count(), 0)

    def test_a_fight_against_the_sparring_bot_does_not_count(self):
        pair = [presets.ready_fighters("chess")[0], presets.sparring_bot("chess")]
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            match = service.start_fight(self.owner, "chess", pair)
        self.assertEqual(run_match_now(match.pk).status, Status.FINISHED)
        self.assertEqual(SkillQualification.objects.count(), 0)

    def test_a_fight_with_no_owner_does_not_count(self):
        snaps = [service.fighter_snapshot(self.newest(f).loadout, "fighter", f.pk, owner_id=f.owner_id)
                 for f in (self.mine, self.theirs)]
        guest = SkillMatch.objects.create(game="chess", status=Status.FINISHED, fighters=snaps, seed="x",
                                          record_counted=True, finished_at=timezone.now())
        self.assertEqual(qualify.count_match(guest), [])
        self.assertEqual(SkillQualification.objects.count(), 0)

    def test_a_fight_between_two_fighters_of_one_owner_does_not_count_but_the_record_still_updates(self):
        second, _ = fighters.create_fighter(self.owner, {**CHESS_FIGHTER, "name": "Second Fighter"})
        sides = [service.fighter_snapshot(self.newest(f).loadout, "fighter", f.pk, version_id=self.newest(f).pk,
                                          version_number=1, owner_id=self.owner.pk) for f in (self.mine, second)]
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            match = service.enqueue_snapshots(self.owner, "chess", sides, challenged_owner=self.owner)
        run_match_now(match.pk)
        self.assertTrue(SkillMatch.objects.get(pk=match.pk).record_counted)
        self.assertEqual(SkillQualification.objects.count(), 0)

    @override_settings(SKILLS_RECORD_PAIR_DAILY_LIMIT=1)
    def test_a_fight_past_the_pair_limit_does_not_count(self):
        self.fight(self.mine, self.theirs)
        self.assertFalse(self.fight(self.mine, self.theirs).record_counted)
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))

class FarmingTests(QualifyTestCase):
    @override_settings(SKILLS_QUALIFY_DAILY_CAP=2)
    def test_only_the_cap_counts_in_24_hours_and_the_window_rolls(self):
        for _ in range(3):
            self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 2)
        SkillQualifiedFight.objects.update(counted_at=timezone.now() - timedelta(hours=23))
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 2)                  # still inside the 24 hours
        SkillQualifiedFight.objects.update(counted_at=timezone.now() - timedelta(hours=25))
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 3)

    @override_settings(SKILLS_QUALIFY_DAILY_CAP=2)
    def test_the_cap_is_per_side_and_the_record_still_updates_for_both(self):
        self.fight(self.theirs, self.third_fighter)
        self.fight(self.theirs, self.fourth_fighter)               # theirs has used up its cap
        match = self.fight(self.mine, self.theirs)
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 2))
        self.assertTrue(SkillMatch.objects.get(pk=match.pk).record_counted)
        for fighter, games in ((self.mine, 1), (self.theirs, 3)):
            fighter.refresh_from_db()
            self.assertEqual(fighter.games_counted, games)

    @override_settings(SKILLS_QUALIFY_FIGHTS=3, SKILLS_QUALIFY_MIN_OPPONENTS=2)
    def test_enough_fights_against_too_few_owners_is_not_qualified(self):
        for _ in range(3):
            self.fight(self.mine, self.theirs)
        ok, done, needed, reason = qualify.is_qualified(self.newest(self.mine))
        self.assertEqual((ok, done, needed), (False, 3, 3))
        self.assertIn("1 different player", reason)
        self.fight(self.mine, self.third_fighter)
        self.assertTrue(qualify.is_qualified(self.newest(self.mine))[0])

    @override_settings(SKILLS_QUALIFY_FIGHTS=2, SKILLS_QUALIFY_MIN_OPPONENTS=2)
    def test_owners_count_not_fighters(self):
        extra, _ = fighters.create_fighter(self.other, {**THEIRS, "name": "Other Two"})
        self.fight(self.mine, self.theirs)
        self.fight(self.mine, extra)                               # a second fighter, the same owner
        self.assertFalse(qualify.is_qualified(self.newest(self.mine))[0])

    @override_settings(SKILLS_QUALIFY_FIGHTS=2, SKILLS_QUALIFY_MIN_OPPONENTS=2)
    def test_the_opponent_check_survives_the_opponents_fighter_being_deleted(self):
        self.fight(self.mine, self.theirs)
        self.fight(self.mine, self.third_fighter)
        self.theirs.delete()
        self.third_fighter.delete()
        self.assertTrue(qualify.is_qualified(self.newest(self.mine))[0])


class VersionTests(QualifyTestCase):
    def test_a_name_only_edit_keeps_the_count(self):
        self.fight(self.mine, self.theirs)
        renamed = fighters.save_version(self.mine, {**CHESS_FIGHTER, "name": "Renamed"}, editor=self.owner)
        self.assertEqual(qualify.is_qualified(renamed)[1], 1)

    def test_new_skills_start_at_zero_and_an_old_version_keeps_its_count_when_restored(self):
        self.fight(self.mine, self.theirs)
        self.fight(self.mine, self.theirs)
        v1 = self.newest(self.mine)
        v2 = fighters.save_version(self.mine, make("Changed", {"rule": "control_center", "weight": 7}), editor=self.owner)
        self.assertEqual(qualify.is_qualified(v2)[1], 0)
        self.fight(self.mine, self.theirs)
        self.assertEqual((qualify.is_qualified(v1)[1], qualify.is_qualified(v2)[1]), (2, 1))
        restored = fighters.restore_version(self.mine, v1, user=self.owner)
        self.assertNotEqual(restored.pk, v1.pk)
        self.assertEqual(qualify.is_qualified(restored)[1], 2)
        self.assertEqual(qualify.is_qualified(v2)[1], 1)

    def test_is_qualified_answers(self):
        version = self.newest(self.mine)
        self.assertEqual(qualify.is_qualified(version), (False, 0, 30, "0 of 30 counted fights so far."))
        with override_settings(SKILLS_QUALIFY_FIGHTS=1, SKILLS_QUALIFY_MIN_OPPONENTS=1):
            self.fight(self.mine, self.theirs)
            self.assertEqual(qualify.is_qualified(version), (True, 1, 1, "Qualified."))

    def test_the_defaults(self):
        self.assertEqual((conf.qualify_fights(), conf.qualify_daily_cap(), conf.qualify_min_opponents()), (30, 5, 3))


@override_settings(SKILLS_QUALIFY_FIGHTS=1, SKILLS_QUALIFY_MIN_OPPONENTS=1)
class LockTests(QualifyTestCase):
    def test_a_locked_version_is_judged_by_its_own_counts(self):
        self.fight(self.mine, self.theirs)
        v1 = self.newest(self.mine)
        lock = lock_for(v1)
        fighters.save_version(self.mine, make("Changed", {"rule": "control_center", "weight": 7}), editor=self.owner)
        self.assertEqual(qualify.is_qualified_for_entry(lock), (True, 1, 1, "Qualified."))
        self.assertFalse(qualify.is_qualified(self.newest(self.mine))[0])

    def test_a_lock_that_does_not_check_out_is_never_qualified(self):
        self.fight(self.mine, self.theirs)
        lock = lock_for(self.newest(self.mine))
        SkillFighterVersion.objects.filter(pk=lock["version_id"]).update(sha256="f" * 64)
        with self.assertLogs("apps.skills.locks", level=logging.WARNING):
            ok, done, needed, reason = qualify.is_qualified_for_entry(lock)
        self.assertEqual((ok, done), (False, 0))
        self.assertIn("does not match", reason)


class StaffResetTests(QualifyTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            self.staff = get_user_model().objects.create_superuser("staffer", password="pw")

    def test_a_reset_needs_a_reason_and_is_logged(self):
        self.fight(self.mine, self.theirs)
        row = self.row(self.mine)
        with self.assertRaises(ValueError):
            qualify.reset(row, staff=self.staff, reason="   ")
        with self.assertLogs("apps.skills.qualify", level=logging.INFO) as logs:
            qualify.reset(row, staff=self.staff, reason="Checked by hand")
        self.assertIn("staffer", logs.output[0])
        entry = SkillQualificationReset.objects.get()
        self.assertEqual((entry.staff, entry.staff_name, entry.reason, entry.fights_before),
                         (self.staff, "staffer", "Checked by hand", 1))
        self.assertEqual(self.done(self.mine), 0)
        self.assertEqual(self.done(self.theirs), 1)                # only the chosen count is reset

    @override_settings(SKILLS_QUALIFY_DAILY_CAP=1)
    def test_a_reset_does_not_open_up_the_daily_cap(self):
        self.fight(self.mine, self.theirs)
        qualify.reset(self.row(self.mine), staff=self.staff, reason="Test")
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 0)

    def test_the_admin_form_needs_a_reason_and_the_page_opens(self):
        from django.test import RequestFactory
        self.fight(self.mine, self.theirs)
        admin_class = django_admin.site._registry[SkillQualification]
        request = RequestFactory().get("/admin/")
        request.user = self.staff
        form_class = admin_class.get_form(request)
        self.assertFalse(form_class({"reset": "on", "reason": ""}).is_valid())
        client = Client()
        client.force_login(self.staff)
        row = self.row(self.mine)
        self.assertContains(client.get(f"/admin/skills/skillqualification/{row.pk}/change/"), "Reset this count to zero")
        form = mock.Mock(cleaned_data={"reset": True, "reason": "Staff check"})
        with mock.patch.object(admin_class, "message_user"):
            admin_class.save_model(mock.Mock(user=self.staff), row, form, True)
        self.assertEqual((self.done(self.mine), SkillQualificationReset.objects.get().reason), (0, "Staff check"))


class OwnerPagesTests(QualifyTestCase):
    def test_the_builder_and_edit_pages_say_what_saving_does(self):
        text = "Saving makes a new version. It needs 30 counted fights before it can enter competitions."
        for url in ("/skills/new/", f"/skills/{self.mine.pk}/edit/"):
            self.assertIn(text, " ".join(visible_text(self.clients[self.owner.pk].get(url)).split()), url)

    def test_my_fighters_shows_a_badge_and_history_shows_counts(self):
        client = self.clients[self.owner.pk]
        self.fight(self.mine, self.theirs)
        self.assertIn("1 of 30 fights", visible_text(client.get("/skills/")))
        self.assertIn("Counted fights: 1 of 30", visible_text(client.get(f"/skills/{self.mine.pk}/history/")))
        with override_settings(SKILLS_QUALIFY_FIGHTS=1, SKILLS_QUALIFY_MIN_OPPONENTS=1):
            self.assertIn("Qualified", visible_text(client.get("/skills/")))
