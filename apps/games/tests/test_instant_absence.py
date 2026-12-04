"""An instant game ends ABSENT_SECONDS after a player left it (another page, or the site)."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.games import instant_runtime as rt
from apps.games.models import Game

User = get_user_model()


class AbsentPlayerTests(TestCase):
    def setUp(self):
        mk = lambda name: User.objects.create_user(
            name, password=None, is_guest=True, is_instant_guest=True,
            guest_expires_at=timezone.now() + timezone.timedelta(days=3))
        self.a, self.b = mk("guest_ab_a"), mk("guest_ab_b")
        self.game = Game.objects.create(
            white=self.a, black=self.b, game_type="israelis", status=Game.Status.ONGOING,
            is_guest_game=True, is_instant_game=True)
        rt._connected.clear()
        rt._absent.clear()
        self.addCleanup(rt._connected.clear)
        self.addCleanup(rt._absent.clear)
        for patch in (mock.patch.object(rt, "_group_send"), mock.patch("apps.games.instant_lobby.broadcast_removed")):
            patch.start()
            self.addCleanup(patch.stop)
        rt.enter(self.game.pk, self.a.pk)
        rt.enter(self.game.pk, self.b.pk)

    def _leave(self, user, seconds_ago):
        rt.leave(self.game.pk, user.pk)
        rt._absent[self.game.pk][user.pk] -= seconds_ago

    def test_player_who_stays_away_forfeits(self):
        self._leave(self.a, rt.ABSENT_SECONDS + 1)
        self.assertTrue(rt.end_if_absent(self.game.pk))
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.winner_id, self.game.result_reason),
                         (Game.Status.BLACK_WINS, self.b.pk, "opponent_left"))

    def test_countdown_still_running_or_player_back_keeps_the_game(self):
        self._leave(self.a, rt.ABSENT_SECONDS - 5)
        self.assertGreater(rt.absent_seconds_left(self.game.pk, self.a.pk), 0)
        self.assertFalse(rt.end_if_absent(self.game.pk))
        rt.enter(self.game.pk, self.a.pk)
        self.assertIsNone(rt.absent_seconds_left(self.game.pk, self.a.pk))
        self.assertFalse(rt.end_if_absent(self.game.pk))
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.Status.ONGOING)

    def test_both_gone_aborts_the_game_without_a_result(self):
        self._leave(self.a, rt.ABSENT_SECONDS + 1)
        self._leave(self.b, rt.ABSENT_SECONDS + 1)
        self.assertTrue(rt.end_if_absent(self.game.pk))
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.result), (Game.Status.ABORTED, Game.Result.NONE))

    def test_regular_human_table_forfeits_for_the_player_who_stays_away(self):
        Game.objects.filter(pk=self.game.pk).update(is_guest_game=False, is_instant_game=False)
        self._leave(self.a, rt.ABSENT_SECONDS + 1)
        self.assertTrue(rt.end_if_absent(self.game.pk))
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.result_reason), (Game.Status.BLACK_WINS, "opponent_left"))

    def test_regular_ai_table_is_never_ended_by_absence(self):
        Game.objects.filter(pk=self.game.pk).update(
            is_guest_game=False, is_instant_game=False, game_type="chess")
        self._leave(self.a, rt.ABSENT_SECONDS + 1)
        self.assertFalse(rt.end_if_absent(self.game.pk))
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.Status.ONGOING)
