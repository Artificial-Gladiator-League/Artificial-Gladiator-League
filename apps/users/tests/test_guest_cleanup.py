"""Guest clean-up: logout and the purge of expired guests (only instant guests are created now)."""
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.games.models import Game
from apps.users.guest_lifecycle import expired_guest_ids, purge_expired_guests

User = get_user_model()
PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


@PLAIN_STATIC
class GuestCleanupBase(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.guest = self.make_guest("guest_life0001")

    def make_guest(self, name, expires=None, **extra):
        return User.objects.create_user(
            name, password=None, is_guest=True, ai_name=name,
            guest_created_at=self.now, guest_last_seen=self.now,
            guest_expires_at=expires or self.now + timezone.timedelta(days=3), **extra,
        )

    def exists(self, user):
        return User.objects.filter(pk=user.pk).exists()


class LogoutTests(GuestCleanupBase):
    def test_games_are_deleted_only_after_both_guests_logged_out(self):
        rival = self.make_guest("guest_life0006")
        done = {"white": self.guest, "black": rival, "status": Game.Status.WHITE_WINS,
                "result": Game.Result.WHITE_WIN, "is_guest_game": True}
        israelis = Game.objects.create(game_type="israelis", **done)
        holdem = Game.objects.create(game_type="israelis_holdem", **done)
        chess_game = Game.objects.create(game_type="chess", **done)
        other = self.make_guest("guest_life0007")
        others = Game.objects.create(game_type="israelis", **{**done, "white": rival, "black": other})
        client = Client()
        client.force_login(self.guest)
        client.post(reverse("users:logout"))
        self.assertEqual(Game.objects.filter(pk__in=[israelis.pk, holdem.pk]).count(), 2)  # rival is still here
        rival_client = Client()
        rival_client.force_login(rival)
        rival_client.post(reverse("users:logout"))
        self.assertFalse(Game.objects.filter(pk__in=[israelis.pk, holdem.pk]).exists())
        self.assertTrue(Game.objects.filter(pk=chess_game.pk).exists())
        self.assertTrue(Game.objects.filter(pk=others.pk).exists())  # its other guest never left

    def test_a_guest_who_signs_in_again_is_not_gone(self):
        self.guest.guest_logged_out_at = timezone.now()
        self.guest.save()
        Client().force_login(self.guest)
        self.guest.refresh_from_db()
        self.assertIsNone(self.guest.guest_logged_out_at)

    def test_logout_keeps_an_ongoing_israelis_game(self):
        rival = self.make_guest("guest_life0008")
        live = Game.objects.create(
            white=self.guest, black=rival, game_type="israelis", status=Game.Status.ONGOING, is_guest_game=True)
        for guest in (self.guest, rival):
            client = Client()
            client.force_login(guest)
            client.post(reverse("users:logout"))
        self.assertTrue(Game.objects.filter(pk=live.pk).exists())


class PurgeTests(GuestCleanupBase):
    def test_only_expired_guests_are_purged(self):
        old = self.make_guest("guest_pg000001", self.now - timezone.timedelta(minutes=1))
        fresh = self.make_guest("guest_pg000002", self.now + timezone.timedelta(days=1))
        regular = User.objects.create_user("regular", password="pw")
        report = purge_expired_guests(self.now)
        self.assertEqual([e["id"] for e in report], [old.pk])
        self.assertFalse(self.exists(old))
        self.assertTrue(self.exists(fresh))
        self.assertTrue(self.exists(regular))

    def test_activity_slides_the_expiry(self):
        guest = self.make_guest("guest_pg000003", self.now + timezone.timedelta(days=1))
        self.assertNotIn(guest.pk, expired_guest_ids(self.now))
        self.assertIn(guest.pk, expired_guest_ids(self.now + timezone.timedelta(days=1, minutes=1)))

    def test_guest_without_expiry_falls_back_to_created_at(self):
        guest = self.make_guest("guest_pg000004")
        User.objects.filter(pk=guest.pk).update(
            guest_expires_at=None, guest_created_at=self.now - timezone.timedelta(days=4))
        self.assertIn(guest.pk, expired_guest_ids(self.now))
        User.objects.filter(pk=guest.pk).update(guest_created_at=self.now - timezone.timedelta(days=1))
        self.assertNotIn(guest.pk, expired_guest_ids(self.now))

    def test_dry_run_deletes_nothing(self):
        old = self.make_guest("guest_pg000005", self.now - timezone.timedelta(hours=1))
        report = purge_expired_guests(self.now, dry_run=True)
        self.assertEqual(report[0]["id"], old.pk)
        self.assertTrue(self.exists(old))

    def test_guest_in_an_ongoing_game_is_skipped_then_forced_after_a_day(self):
        a = self.make_guest("guest_pg000007", self.now - timezone.timedelta(hours=2))
        b = self.make_guest("guest_pg000008", self.now + timezone.timedelta(days=2))
        game = Game.objects.create(white=a, black=b, status=Game.Status.ONGOING, is_guest_game=True)
        report = purge_expired_guests(self.now)
        self.assertEqual(report[0]["action"], "skip (ongoing game)")
        self.assertTrue(self.exists(a))
        User.objects.filter(pk=a.pk).update(guest_expires_at=self.now - timezone.timedelta(days=1, minutes=5))
        report = purge_expired_guests(self.now)
        self.assertEqual(report[0]["action"], "abort games and delete")
        self.assertFalse(self.exists(a))
        self.assertTrue(self.exists(b))
        self.assertFalse(Game.objects.filter(pk=game.pk).exists())  # cascades with the guest's row

    def test_dry_run_does_not_abort_games(self):
        a = self.make_guest("guest_pg000009", self.now - timezone.timedelta(days=3))
        b = self.make_guest("guest_pg000010", self.now + timezone.timedelta(days=2))
        game = Game.objects.create(white=a, black=b, status=Game.Status.ONGOING, is_guest_game=True)
        purge_expired_guests(self.now, dry_run=True)
        self.assertEqual(Game.objects.get(pk=game.pk).status, Game.Status.ONGOING)

    def test_one_failure_does_not_stop_the_rest(self):
        first = self.make_guest("guest_pg000013", self.now - timezone.timedelta(hours=1))
        second = self.make_guest("guest_pg000014", self.now - timezone.timedelta(hours=1))
        real = __import__("apps.users.guest_lifecycle", fromlist=["x"]).delete_guest_account

        def flaky(user_id):
            return False if user_id == first.pk else real(user_id)

        with mock.patch("apps.users.guest_lifecycle.delete_guest_account", side_effect=flaky):
            report = purge_expired_guests(self.now)
        self.assertEqual({e["id"]: e["action"] for e in report}, {first.pk: "failed", second.pk: "delete"})
        self.assertTrue(self.exists(first))
        self.assertFalse(self.exists(second))


class CommandAndScheduleTests(GuestCleanupBase):
    def test_command_dry_run_and_real_run(self):
        old = self.make_guest("guest_pg000020", self.now - timezone.timedelta(hours=1))
        out = StringIO()
        call_command("purge_guests", "--dry-run", stdout=out)
        self.assertIn(old.username, out.getvalue())
        self.assertIn("Would delete 1 of 1", out.getvalue())
        self.assertTrue(self.exists(old))
        out = StringIO()
        call_command("purge_guests", stdout=out)
        self.assertIn("Deleted 1 of 1", out.getvalue())
        self.assertFalse(self.exists(old))

    def test_celery_task_wrapper(self):
        from apps.users.tasks import purge_expired_guests_task

        self.make_guest("guest_pg000021", self.now - timezone.timedelta(hours=1))
        self.assertEqual(purge_expired_guests_task(), 1)

    def test_beat_schedule_purges_hourly_and_has_no_snapshot_task(self):
        from django.conf import settings

        schedule = settings.CELERY_BEAT_SCHEDULE
        self.assertEqual(schedule["purge-expired-guests"]["task"], "apps.users.tasks.purge_expired_guests_task")
        self.assertEqual(schedule["purge-expired-guests"]["schedule"], 3600.0)
        self.assertNotIn("cleanup-idle-guest-snapshots", schedule)

    def test_scheduled_tasks_are_registered_with_celery(self):
        from agladiator.celery import app

        app.loader.import_default_modules()
        for name in {task["task"] for task in settings_schedule().values()}:
            self.assertIn(name, app.tasks)


def settings_schedule():
    from django.conf import settings

    return settings.CELERY_BEAT_SCHEDULE
