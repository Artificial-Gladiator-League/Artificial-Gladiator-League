"""Tests for ``apps.tournaments.lifecycle.ensure_tournament_integrity`` and the ``fix_stuck_tournaments`` command."""
from __future__ import annotations

from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.skills.testing import count_games, give_fighter
from apps.tournaments.models import Tournament, TournamentParticipant

User = get_user_model()


def _user(username):
    return User.objects.create_user(username=username, email=f"{username}@e.com", password="x")


def _tournament(**kw):
    defaults = dict(
        name="T", type=Tournament.Type.GAUNTLET, game_type="chess",
        status=Tournament.Status.OPEN, start_time=timezone.now(),
        capacity=4, rounds_total=2, current_round=0,
    )
    defaults.update(kw)
    return Tournament.objects.create(**defaults)


def _add_player(t, u):
    """A participant with a fighter that has played the 30 counted games a tournament needs."""
    version = give_fighter(u, t.game_type)
    count_games(u, version, 30)
    return TournamentParticipant.objects.create(tournament=t, user=u, seed=0, fighter_version=version)


class EnsureTournamentIntegrityTests(TestCase):
    def test_open_with_two_players_past_start_auto_starts(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.OPEN, start_time=timezone.now() - timezone.timedelta(minutes=5))
        for n in range(2):
            _add_player(t, _user(f"o{n}"))

        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            report = ensure_tournament_integrity(t)

        t.refresh_from_db()
        self.assertEqual(t.status, Tournament.Status.ONGOING)
        self.assertEqual(t.current_round, 1)
        self.assertIn("started_tournament", report["actions"])

    def test_ongoing_with_round_zero_generates_round_one(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t, _user(f"z{n}"))

        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            report = ensure_tournament_integrity(t)

        t.refresh_from_db()
        self.assertEqual(t.current_round, 1)
        self.assertIn("generated_round_1", report["actions"])

    def test_a_healthy_tournament_is_left_alone(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.ONGOING, current_round=1)
        for n in range(2):
            _add_player(t, _user(f"h{n}"))
        report = ensure_tournament_integrity(t)
        self.assertEqual(report["actions"], [])
        self.assertEqual(report["errors"], [])

    def test_qa_tournament_is_skipped(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(type=Tournament.Type.QA)
        report = ensure_tournament_integrity(t)
        self.assertIn("skipped_qa", report["actions"])

    def test_tournament_with_zero_participants_is_safe(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.OPEN)
        report = ensure_tournament_integrity(t)
        t.refresh_from_db()
        self.assertEqual(t.status, Tournament.Status.OPEN)
        self.assertNotIn("started_tournament", report["actions"])

    def test_a_failing_step_does_not_crash_the_recovery(self):
        from apps.tournaments.lifecycle import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t, _user(f"f{n}"))

        with mock.patch("apps.tournaments.engine.generate_pairings", side_effect=RuntimeError("kaboom")):
            report = ensure_tournament_integrity(t)

        t.refresh_from_db()
        self.assertEqual(t.current_round, 0)
        self.assertEqual(report["errors"], [])


class EnsureTournamentIntegrityCeleryTaskTests(TestCase):
    def test_celery_task_returns_report(self):
        from apps.tournaments.tasks import ensure_tournament_integrity

        t = _tournament(status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t, _user(f"c{n}"))

        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            report = ensure_tournament_integrity.run(t.pk)

        self.assertEqual(report["tournament_id"], t.pk)
        self.assertIn("generated_round_1", report["actions"])

    def test_celery_task_handles_missing_tournament(self):
        from apps.tournaments.tasks import ensure_tournament_integrity

        report = ensure_tournament_integrity.run(99999)
        self.assertIn("tournament_not_found", report["errors"])


class FixStuckTournamentsCommandTests(TestCase):
    def test_command_sweeps_open_and_ongoing(self):
        t1 = _tournament(name="OnRound0", status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t1, _user(f"a{n}"))
        _tournament(name="OpenOnly", status=Tournament.Status.OPEN)

        out = StringIO()
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            call_command("fix_stuck_tournaments", stdout=out)

        output = out.getvalue()
        self.assertIn("Scanned", output)
        self.assertIn("OnRound0", output)
        self.assertIn("generated_round_1", output)

    def test_command_targeted_tournament(self):
        t = _tournament(status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t, _user(f"t{n}"))

        out = StringIO()
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            call_command("fix_stuck_tournaments", "--tournament", str(t.pk), stdout=out)

        self.assertIn(f"#{t.pk}", out.getvalue())
        t.refresh_from_db()
        self.assertEqual(t.current_round, 1)

    def test_command_dry_run_rolls_back(self):
        t = _tournament(status=Tournament.Status.ONGOING, current_round=0)
        for n in range(2):
            _add_player(t, _user(f"d{n}"))

        out = StringIO()
        with mock.patch("apps.tournaments.engine._start_bot_game_thread"):
            call_command("fix_stuck_tournaments", "--tournament", str(t.pk), "--dry-run", stdout=out)

        self.assertIn("DRY RUN", out.getvalue())
        t.refresh_from_db()
        self.assertEqual(t.current_round, 0)
