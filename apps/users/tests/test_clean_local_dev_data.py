"""clean_local_dev_data: a dry run by default, local dev databases only, and a backup before anything is deleted."""
import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.games.models import Game
from apps.skills import fighters
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch, SkillQualifiedFight
from apps.skills.service import run_match_now
from apps.skills.tests.support import THEIRS, queue_challenge
from apps.skills.tests.test_fighters import loadout
from apps.tournaments.models import Match, Tournament
from apps.users.management.commands.clean_local_dev_data import refusal_reason

User = get_user_model()


@override_settings(DEBUG=True)
class CleanLocalDevDataTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("root", "root@example.com", "pw")
        cls.a = User.objects.create_user("alice", password="pw")
        cls.b = User.objects.create_user("bob", password="pw")

    def setUp(self):
        self.game = Game.objects.create(white=self.a, black=self.root, status=Game.Status.DRAW, result="1/2-1/2",
                                        is_guest_game=True)
        self.tournament = Tournament.objects.create(
            name="T", type=Tournament.Type.GAUNTLET, game_type="chess", status=Tournament.Status.OPEN,
            start_time=timezone.now(), capacity=4, rounds_total=2, current_round=0)
        Match.objects.create(tournament=self.tournament, round_num=1, player1=self.a, player2=self.b)
        mine, _ = fighters.create_fighter(self.a, loadout("Alice One"))
        fighters.save_version(mine, loadout("Alice One", weight=8), editor=self.a)
        fighters.save_to_slot(self.a, loadout("Alice File", game="breakthrough"), source=SkillFighter.Source.FILE)
        theirs, _ = fighters.create_fighter(self.b, THEIRS)
        self.root_fighter, _ = fighters.create_fighter(self.root, {**THEIRS, "name": "Root Fighter"})
        self.match = run_match_now(queue_challenge(self, mine, theirs).pk)
        self.backups = tempfile.TemporaryDirectory()
        self.addCleanup(self.backups.cleanup)

    def run_command(self, **options):
        out = StringIO()
        call_command("clean_local_dev_data", stdout=out, backup_dir=self.backups.name, **options)
        return out.getvalue()

    def test_the_default_is_a_dry_run_that_shows_counts_and_changes_nothing(self):
        before = (Game.objects.count(), Match.objects.count(), SkillMatch.objects.count(), User.objects.count(),
                  SkillFighterVersion.objects.count())
        output = self.run_command()
        self.assertIn("Dry run", output)
        self.assertIn("Games (all types): 1", output)
        self.assertIn("Tournament matches: 1", output)
        self.assertIn("Skill matches: 1", output)
        self.assertIn("Accounts to delete (not superusers): 2", output)
        self.assertIn("of which skill files: 1", output)
        self.assertIn("Superusers kept (rating and W/L reset): 1", output)
        self.assertEqual(before, (Game.objects.count(), Match.objects.count(), SkillMatch.objects.count(),
                                  User.objects.count(), SkillFighterVersion.objects.count()))
        self.assertEqual(list(Path(self.backups.name).iterdir()), [])         # no backup for a dry run

    def test_yes_backs_up_first_then_deletes_matches_and_non_superusers_only(self):
        User.objects.filter(pk=self.root.pk).update(elo=1500, elo_chess=1500, wins=4, losses=2, draws=1,
                                                    total_games=7, current_streak=3)
        output = self.run_command(yes=True)

        self.root.refresh_from_db()
        self.assertEqual((self.root.elo, self.root.elo_chess, self.root.wins, self.root.losses, self.root.draws,
                          self.root.total_games, self.root.current_streak), (1200, 1200, 0, 0, 0, 0, 0))
        backups = list(Path(self.backups.name).glob("db_before_cleanup_*.json"))
        self.assertEqual(len(backups), 1)
        saved = json.loads(backups[0].read_text(encoding="utf-8"))
        self.assertIn("games.game", {row["model"] for row in saved})
        self.assertIn("Backup written", output)

        self.assertEqual((Game.objects.count(), Match.objects.count(), SkillMatch.objects.count(),
                          SkillQualifiedFight.objects.count()), (0, 0, 0, 0))
        self.assertEqual(list(User.objects.values_list("username", flat=True)), ["root"])
        self.assertEqual(SkillFighter.objects.filter(owner__username__in=["alice", "bob"]).count(), 0)
        self.assertFalse(SkillFighterVersion.objects.filter(fighter__owner__username__in=["alice", "bob"]).exists())
        self.assertTrue(SkillFighter.objects.filter(pk=self.root_fighter.pk).exists())     # the superuser keeps theirs
        self.assertTrue(Tournament.objects.filter(pk=self.tournament.pk).exists())         # tournaments themselves stay

    @override_settings(DEBUG=False)
    def test_it_refuses_when_debug_is_off(self):
        with self.assertRaisesMessage(CommandError, "DEBUG is False"):
            self.run_command(yes=True)
        self.assertEqual(Game.objects.count(), 1)
        self.assertEqual(list(Path(self.backups.name).iterdir()), [])

    def test_it_refuses_when_the_database_host_is_not_local(self):
        with mock.patch.dict(settings.DATABASES["default"], {"HOST": "db.example.com"}):
            self.assertIn("not local", refusal_reason())
            with self.assertRaises(CommandError):
                self.run_command(yes=True)
        self.assertEqual(Game.objects.count(), 1)
        self.assertEqual(User.objects.count(), 3)

    def test_local_hosts_are_accepted(self):
        for host in ("", "localhost", "127.0.0.1", "::1"):
            with mock.patch.dict(settings.DATABASES["default"], {"HOST": host}):
                self.assertEqual(refusal_reason(), "", host)

    def test_nothing_is_deleted_when_the_backup_fails(self):
        with mock.patch("apps.users.management.commands.clean_local_dev_data.call_command", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_command(yes=True)
        self.assertEqual(Game.objects.count(), 1)
        self.assertEqual(User.objects.count(), 3)
