"""Shared setup for tests that need an old challenge: challenges can no longer be sent, so the match is queued
straight through the service, the way the removed challenge page did."""
from unittest import mock

from django.core.cache import cache
from django.test import Client

from apps.skills import fighters, service
from apps.skills.service import run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import CHESS_FIGHTER

THEIRS = {"format_version": 1, "game": "chess", "name": "Rook Roller",
          "skills": [{"rule": "capture_value", "weight": 4}, {"rule": "control_center", "weight": 6}]}


def queue_challenge(test, mine, target):
    """Queue a challenge between two fighters without a worker: it stays queued until a test runs it."""
    sides = []
    for fighter in (mine, target):
        version = fighter.versions.order_by("-number").first()
        sides.append(service.fighter_snapshot(
            version.loadout, "fighter", fighter.pk,
            version_id=version.pk, version_number=version.number, owner_id=fighter.owner_id))
    with mock.patch("apps.skills.tasks.run_skill_match.delay"):
        with test.captureOnCommitCallbacks(execute=True):
            return service.enqueue_snapshots(mine.owner, mine.game, sides, challenged_owner=target.owner)


class PastChallengeTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.mine, _ = fighters.create_fighter(self.owner, CHESS_FIGHTER)
        self.theirs, _ = fighters.create_fighter(self.other, THEIRS)
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        self.other_client = Client()
        self.other_client.force_login(self.other)

    def challenge(self, mine=None, target=None):
        return queue_challenge(self, mine or self.mine, target or self.theirs)

    def challenge_and_run(self, **kwargs):
        return run_match_now(self.challenge(**kwargs).pk)

    def side(self, match, fighter):
        return next(i for i, s in enumerate(match.fighters) if s["fighter_id"] == fighter.pk)
