from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.games.models import Game
from apps.skills import presets
from apps.skills.models import SkillMatch
from apps.skills.replay import build_replay_payload
from apps.skills.service import (
    TooManyQueued, dispatch, expire_stale_matches, queue_match, run_match_now,
)

Status = SkillMatch.Status


class ServiceTestCase(TestCase):
    def setUp(self):
        # Creating a user normally makes model folders on disk; skills tests must not.
        patcher = mock.patch("apps.users.model_lifecycle.ensure_user_dirs")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user("skiller", password="pw")
        self.other = get_user_model().objects.create_user("other", password="pw")

    def queue(self, owner=None, game="chess", **kw):
        pair = [presets.ready_fighters(game)[0], presets.sparring_bot(game)]
        with mock.patch("apps.skills.tasks.run_skill_match.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                match = queue_match(owner or self.user, game, pair, **kw)
        return match, delay


class QueueTests(ServiceTestCase):
    def test_queueing_saves_a_waiting_match_and_sends_it_to_the_worker(self):
        match, delay = self.queue()
        self.assertEqual(match.status, Status.QUEUED)
        self.assertEqual(match.owner, self.user)
        delay.assert_called_once_with(match.pk)
        self.assertEqual([f["name"] for f in match.fighters], ["Berserker", "Sparring Partner"])
        self.assertEqual(len(match.fighters[0]["sha256"]), 64)

    def test_nothing_is_sent_until_the_row_is_saved(self):
        with mock.patch("apps.skills.tasks.run_skill_match.delay") as delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                queue_match(self.user, "chess", [presets.ready_fighters("chess")[0], presets.sparring_bot("chess")])
            delay.assert_not_called()
            self.assertEqual(len(callbacks), 1)

    def test_fighters_must_be_for_the_game(self):
        with self.assertRaises(ValueError):
            queue_match(self.user, "chess", [presets.ready_fighters("breakthrough")[0], presets.sparring_bot("chess")])

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=2)
    def test_queue_is_limited_per_user_and_frees_up(self):
        first, _ = self.queue()
        self.queue()
        with self.assertRaises(TooManyQueued) as ctx:
            self.queue()
        self.assertIn("Wait for one to finish", str(ctx.exception))
        self.queue(owner=self.other)                       # another user is not affected
        run_match_now(first.pk)
        self.queue()                                       # a finished fight frees a place

    @override_settings(SKILLS_MAX_QUEUED_PER_USER=1, SKILLS_QUEUE_EXPIRY_SECONDS=60)
    def test_a_lost_fight_does_not_block_its_owner_for_ever(self):
        stuck, _ = self.queue()
        SkillMatch.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(seconds=120))
        self.queue()                                       # no TooManyQueued: the old one expired
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Status.FAILED)
        self.assertIn("start it again", stuck.error)
        self.assertEqual(expire_stale_matches(), 0)

    def test_an_unreachable_worker_fails_the_fight_with_a_plain_message(self):
        match, _ = self.queue()
        with mock.patch("apps.skills.tasks.run_skill_match.delay", side_effect=OSError("no broker")):
            dispatch(match.pk)
        match.refresh_from_db()
        self.assertEqual(match.status, Status.FAILED)
        self.assertIn("not available right now", match.error)


class RunTests(ServiceTestCase):
    def test_a_match_is_played_and_stored(self):
        match, _ = self.queue(seed="fixed")
        run_match_now(match.pk)
        match.refresh_from_db()
        self.assertEqual(match.status, Status.FINISHED)
        self.assertTrue(match.moves)
        self.assertEqual(len(match.decisions), match.result["turns"])
        self.assertIn(match.result["winner"], (0, 1, None))
        self.assertIsNotNone(match.finished_at)
        self.assertEqual(match.private_events, [])           # only Hold'em keeps a private log

    def test_same_seed_gives_the_same_stored_match(self):
        a, _ = self.queue(game="breakthrough", seed="same")
        b, _ = self.queue(game="breakthrough", seed="same")
        run_match_now(a.pk)
        run_match_now(b.pk)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.moves, b.moves)

    def test_running_twice_does_nothing_the_second_time(self):
        match, _ = self.queue()
        run_match_now(match.pk)
        moves = SkillMatch.objects.get(pk=match.pk).moves
        with mock.patch("apps.skills.service.play_match") as play:
            run_match_now(match.pk)
            play.assert_not_called()
        self.assertEqual(SkillMatch.objects.get(pk=match.pk).moves, moves)

    def test_skill_matches_never_touch_games_ratings_or_stats(self):
        before = (self.user.elo, self.user.wins, self.user.losses, self.user.total_games)
        for game in ("chess", "breakthrough", "israelis", "israelis_holdem"):
            run_match_now(self.queue(game=game)[0].pk)
        self.user.refresh_from_db()
        self.assertEqual((self.user.elo, self.user.wins, self.user.losses, self.user.total_games), before)
        self.assertEqual(Game.objects.count(), 0)

    def test_a_changed_fighter_is_refused_not_replayed(self):
        match, _ = self.queue()
        match.fighters[0]["loadout"]["skills"][0]["weight"] = 10
        match.save()
        run_match_now(match.pk)
        match.refresh_from_db()
        self.assertEqual(match.status, Status.FAILED)
        self.assertEqual(match.moves, [])

    @override_settings(SKILLS_MATCH_TIMEOUT_SECONDS=0)
    def test_a_slow_match_is_stopped(self):
        match, _ = self.queue()
        run_match_now(match.pk)
        match.refresh_from_db()
        self.assertEqual(match.status, Status.TIMED_OUT)
        self.assertIn("took too long", match.error)

    def test_a_crash_is_reported_in_plain_words_without_details(self):
        match, _ = self.queue()
        with mock.patch("apps.skills.service.play_match", side_effect=RuntimeError("secret detail")):
            run_match_now(match.pk)
        match.refresh_from_db()
        self.assertEqual(match.status, Status.FAILED)
        self.assertNotIn("secret", match.error)

    def test_holdem_keeps_its_full_log_on_the_server_and_the_payload_hides_it(self):
        match, _ = self.queue(game="israelis_holdem")
        run_match_now(match.pk)
        match.refresh_from_db()
        self.assertTrue(any(e.startswith("d:") for e in match.private_events))
        self.assertFalse(any(e.startswith("d:") for e in match.moves))
        payload = build_replay_payload(match, include_frames=True)
        self.assertEqual([f["name"] for f in payload["fighters"]], ["Berserker", "Sparring Partner"])
        self.assertNotIn("d:", str(payload))
        self.assertTrue(all(f["hands"] == {"w": [], "b": []} for f in payload["frames"]))
