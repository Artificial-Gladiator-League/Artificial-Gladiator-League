"""retire_old_models: reports first, moves user_models/ and never deletes."""
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase


class RetireOldModelsTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.models = self.root / "user_models"
        (self.models / "user_1" / "chess").mkdir(parents=True)
        (self.models / "user_1" / "chess" / "weights.bin").write_bytes(b"x" * 100)
        self.backup = self.root / "backup"

    def run_command(self, *flags):
        out = StringIO()
        call_command("retire_old_models", f"--user-models-dir={self.models}", f"--backup-dir={self.backup}",
                     *flags, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        text = self.run_command("--dry-run")
        self.assertIn("Would move", text)
        self.assertIn("already gone", text)      # the tables are dropped by the migrations
        self.assertTrue((self.models / "user_1" / "chess" / "weights.bin").exists())
        self.assertFalse(self.backup.exists())

    def test_the_real_run_moves_the_folder_and_keeps_its_files(self):
        text = self.run_command()
        self.assertIn("Nothing was deleted", text)
        self.assertFalse(self.models.exists())
        moved = list(self.backup.glob("user_models_*/user_1/chess/weights.bin"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_bytes(), b"x" * 100)

    def test_a_missing_folder_is_fine(self):
        self.run_command()
        self.assertIn("nothing to move", self.run_command())
