"""The counter: one per user and game, rated games and counted skill fights both add one, the skills (not the name)
decide when it starts over."""
import logging
from datetime import timedelta
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.utils import timezone

from apps.skills import conf, fighters, qualify, service
from apps.skills.engine import play_match
from apps.skills.locks import lock_for
from apps.skills.models import (SkillFighter, SkillFighterVersion, SkillMatch, SkillQualification,
                                SkillQualificationReset, SkillQualifiedFight)
from apps.skills.service import run_match_now
from apps.skills.tests.support import THEIRS, PastChallengeTestCase
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import CHESS_FIGHTER, visible_text
from apps.skills.validation import validate_loadout
from apps.skills.tests import samples

Status = SkillMatch.Status
TRADE = {"rule": "trade_when_ahead", "weight": 3}      # a rule with an option that has a default (margin 2)
OTHER_SKILLS = {"rule": "control_center", "weight": 7}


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


@override_settings(SKILLS_RECORD_PAIR_DAILY_LIMIT=100)
class QualifyTestCase(PastChallengeTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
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
        return self.challenge_and_run(mine=mine, target=target)

    def newest(self, fighter):
        return fighter.versions.order_by("-number").first()

    def done(self, fighter):
        """The owner's counter for the fighter's game."""
        return qualify.standing_for(fighter.owner, fighter.game).done

    def row(self, fighter):
        return qualify.counter_for(fighter.owner, fighter.game)


class CountingTests(QualifyTestCase):
    def test_a_finished_challenge_counts_once_for_both_players(self):
        match = self.fight(self.mine, self.theirs)
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        match.refresh_from_db()
        self.assertEqual(qualify.count_match(match), [])           # a second call adds nothing
        self.assertFalse(service.apply_record(match))
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        self.assertEqual(SkillQualifiedFight.objects.count(), 2)

    def test_there_is_one_counter_per_user_and_game(self):
        self.fight(self.mine, self.theirs)
        self.fight(self.mine, self.third_fighter)
        self.assertEqual(SkillQualification.objects.filter(owner=self.owner, game="chess", counter_key__isnull=False).count(), 1)
        self.assertEqual(self.done(self.mine), 2)

    def test_the_opponent_owner_is_stored_with_each_counted_fight(self):
        self.fight(self.mine, self.theirs)
        entry = self.row(self.mine).fight_log.get()
        self.assertEqual((entry.opponent_owner_id, entry.kind), (self.other.pk, "skill"))
        self.assertEqual(self.row(self.theirs).fight_log.get().opponent_owner_id, self.owner.pk)

    def test_a_failed_fight_does_not_count(self):
        self.challenge()
        with mock.patch("apps.skills.service.play_match", side_effect=RuntimeError("boom")):
            self.assertEqual(run_match_now(SkillMatch.objects.latest("pk").pk).status, Status.FAILED)
        self.assertEqual(SkillQualification.objects.count(), 0)

    def test_a_fight_against_the_sparring_bot_does_not_count(self):
        pair = [samples.fighters("chess")[0], samples.opponent("chess")]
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
        second, _ = fighters.save_to_slot(self.owner, {**CHESS_FIGHTER, "name": "Second Fighter"}, game="chess",
                                          source="file")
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


class RatedGameTests(QualifyTestCase):
    """A finished lobby game counts for both players with the version each of them played."""

    def game(self, **extra):
        from apps.games.models import Game
        defaults = dict(white=self.owner, black=self.other, game_type="chess", status=Game.Status.WHITE_WINS,
                        result=Game.Result.WHITE_WIN, winner=self.owner,
                        white_fighter=self.newest(self.mine), black_fighter=self.newest(self.theirs))
        defaults.update(extra)
        return Game.objects.create(**defaults)

    def test_a_rated_game_counts_once_for_each_player(self):
        game = self.game()
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        self.assertEqual(qualify.count_rated_game(game), [])      # the same game is never counted twice
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 1))
        self.assertEqual(self.row(self.mine).fight_log.get().kind, "rated")

    def test_rated_games_and_skill_fights_share_one_counter(self):
        self.game()
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 2)
        self.assertEqual(SkillQualification.objects.filter(owner=self.owner, counter_key__isnull=False).count(), 1)

    def test_tournament_guest_and_unpinned_games_never_count(self):
        self.game(is_tournament_game=True)
        self.game(is_guest_game=True)
        self.game(white_fighter=None, black_fighter=None)
        self.assertEqual(SkillQualification.objects.count(), 0)

    def test_saving_the_other_fighter_starts_over_and_the_content_that_plays_is_then_followed(self):
        """The built fighter has 2 games. Saving the file starts the counter over; the file then plays and it counts."""
        self.game()
        self.game()
        self.assertEqual(self.done(self.mine), 2)
        file, version = fighters.save_to_slot(self.owner, make("Gladiator Owl", OTHER_SKILLS), game="chess", source="file")
        self.assertEqual(self.done(self.mine), 0)                  # a new file is a change of skills
        self.game(white_fighter=version)
        self.assertEqual(self.done(self.mine), 1)                  # it played: the counter followed the new content
        self.assertEqual(self.row(self.mine).source, "file")

    def test_a_file_with_the_same_skills_as_the_built_fighter_counts_together_with_it(self):
        self.game()
        self.game()
        _, version = fighters.save_to_slot(self.owner, {**CHESS_FIGHTER, "name": "Gladiator Owl"}, game="chess",
                                           source="file")
        self.assertEqual(qualify.skills_key(version.loadout), qualify.skills_key(self.newest(self.mine).loadout))
        self.assertEqual(self.done(self.mine), 0)                  # the upload itself started the count over
        self.game(white_fighter=version)
        self.game()
        self.assertEqual(self.done(self.mine), 2)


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
    def test_the_cap_is_per_player_and_the_record_still_updates_for_both(self):
        self.fight(self.theirs, self.third_fighter)
        self.fight(self.theirs, self.fourth_fighter)               # theirs has used up its cap
        match = self.fight(self.mine, self.theirs)
        self.assertEqual((self.done(self.mine), self.done(self.theirs)), (1, 2))
        self.assertTrue(SkillMatch.objects.get(pk=match.pk).record_counted)
        for fighter, games in ((self.mine, 1), (self.theirs, 3)):
            fighter.refresh_from_db()
            self.assertEqual(fighter.games_counted, games)

    @override_settings(SKILLS_QUALIFY_FIGHTS=2)
    def test_enough_counted_games_is_qualified_whoever_the_opponents_were(self):
        self.fight(self.mine, self.theirs)
        self.assertFalse(qualify.is_qualified(self.owner, "chess"))
        self.fight(self.mine, self.theirs)
        self.assertTrue(qualify.is_qualified(self.owner, "chess"))


class ContentChangeTests(QualifyTestCase):
    def test_a_name_only_edit_does_not_start_over(self):
        self.fight(self.mine, self.theirs)
        renamed = fighters.save_version(self.mine, {**CHESS_FIGHTER, "name": "Renamed"}, editor=self.owner)
        self.assertEqual(qualify.standing_of_version(self.owner, renamed).done, 1)
        self.assertEqual(self.done(self.mine), 1)

    def test_saving_identical_content_does_not_start_over(self):
        self.fight(self.mine, self.theirs)
        latest = self.newest(self.mine)
        fighters.save_version(self.mine, latest.loadout, editor=self.owner)
        self.assertEqual(self.done(self.mine), 1)

    def test_new_skills_start_over_at_zero_and_the_history_stays(self):
        self.fight(self.mine, self.theirs)
        self.fight(self.mine, self.theirs)
        v1 = self.newest(self.mine)
        v2 = fighters.save_version(self.mine, make("Gladiator Owl", OTHER_SKILLS), editor=self.owner)
        self.assertEqual(self.done(self.mine), 0)
        self.assertEqual((self.mine.versions.count(), qualify.standing_of_version(self.owner, v1).done), (2, 0))
        self.fight(self.mine, self.theirs)
        self.assertEqual((qualify.standing_of_version(self.owner, v2).done, self.done(self.mine)), (1, 1))
        self.assertTrue(SkillQualifiedFight.objects.filter(qualification=self.row(self.mine), voided=True).exists())

    def test_restoring_older_skills_is_a_content_change_too(self):
        self.fight(self.mine, self.theirs)
        v1 = self.newest(self.mine)
        fighters.save_version(self.mine, make("Gladiator Owl", OTHER_SKILLS), editor=self.owner)
        restored = fighters.restore_version(self.mine, v1, user=self.owner)
        self.assertNotEqual(restored.pk, v1.pk)
        self.assertEqual(self.done(self.mine), 0)

    def test_editing_the_other_fighter_also_starts_the_count_over(self):
        self.fight(self.mine, self.theirs)
        fighters.save_to_slot(self.owner, make("Gladiator Owl", OTHER_SKILLS), game="chess", source="file")
        self.assertEqual(self.done(self.mine), 0)
        self.fight(self.mine, self.theirs)
        self.assertEqual(self.done(self.mine), 1)
        fighters.save_to_slot(self.owner, make("Gladiator Owl", {"rule": "give_check", "weight": 2}), game="chess",
                              source="file")
        self.assertEqual(self.done(self.mine), 0)

    def test_a_change_in_one_game_never_touches_another_game(self):
        self.fight(self.mine, self.theirs)
        _, version = fighters.save_to_slot(self.owner, {"format_version": 1, "game": "breakthrough", "name": "Gladiator Owl",
                                                        "skills": [{"rule": next(iter(__import__("apps.skills.registry", fromlist=["x"]).catalog("breakthrough"))), "weight": 3}]},
                                           game="breakthrough")
        self.assertEqual(qualify.standing_for(self.owner, "breakthrough").done, 0)
        self.assertEqual(self.done(self.mine), 1)

    def test_the_defaults(self):
        self.assertEqual((conf.qualify_fights(), conf.qualify_daily_cap()), (30, 5))
        with override_settings(TOURNAMENT_MIN_RATED_GAMES=25):
            self.assertEqual(conf.qualify_fights(), 25)           # one number for the whole site

    def test_a_counter_survives_a_second_slot_being_created_in_a_race(self):
        self.fight(self.mine, self.theirs)
        counter = self.row(self.mine)
        key = SkillQualification.make_counter_key(self.owner.pk, "chess")
        self.assertEqual(counter.counter_key, key)
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            SkillQualification.objects.create(owner=self.owner, game="chess", skills_key="x", counter_key=key)


@override_settings(SKILLS_QUALIFY_FIGHTS=1)
class LockTests(QualifyTestCase):
    def test_a_locked_version_is_judged_by_the_content_the_counter_follows(self):
        self.fight(self.mine, self.theirs)
        v1 = self.newest(self.mine)
        lock = lock_for(v1)
        self.assertEqual(qualify.is_qualified_for_entry(lock), (True, 1, 1, "Qualified."))
        fighters.save_version(self.mine, make("Changed", OTHER_SKILLS), editor=self.owner)
        ok, done, needed, _ = qualify.is_qualified_for_entry(lock)
        self.assertEqual((ok, done, needed), (False, 0, 1))        # the content changed, the count started over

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
        text = "Changing the skills starts the games counted for tournaments over from 0, and you need 30 again."
        for url in ("/skills/new/", f"/skills/{self.mine.pk}/edit/"):
            self.assertIn(text, " ".join(visible_text(self.clients[self.owner.pk].get(url)).split()), url)

    def test_my_fighters_shows_a_badge_and_history_shows_counts(self):
        client = self.clients[self.owner.pk]
        self.fight(self.mine, self.theirs)
        self.assertIn("1/30 rated games", visible_text(client.get("/skills/")))
        self.assertIn("Counted games: 1 of 30", visible_text(client.get(f"/skills/{self.mine.pk}/history/")))
        with override_settings(SKILLS_QUALIFY_FIGHTS=1):
            self.assertIn("Qualified", visible_text(client.get("/skills/")))

    def test_the_profile_shows_progress_and_the_version_history(self):
        self.give_name(self.owner, "Gladiator Owl")
        client = self.clients[self.owner.pk]
        self.fight(self.mine, self.theirs)
        fighters.save_version(self.mine, make("Gladiator Owl", OTHER_SKILLS), editor=self.owner)
        page = visible_text(client.get("/users/profile/?tab=fighters"))
        self.assertNotIn("Games counted for tournaments", page)
        self.assertIn("0/30 rated games", page)
        self.assertIn("Version history", page)
        self.assertNotIn("Every save is kept", page)
        versions = client.get(f"/skills/{self.mine.pk}/versions.json").json()["versions"]
        self.assertEqual([len(v["skills_id"]) for v in versions], [12, 12])
        self.assertIn("Skills changed", page)
