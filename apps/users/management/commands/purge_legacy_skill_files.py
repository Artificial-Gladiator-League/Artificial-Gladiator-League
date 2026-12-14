"""Delete the files of the removed SKILL.md / zip feature (media/skill_files).

Run with --dry-run first. Back up the database and the media folder before running it for real.
The table itself is dropped by users migration 0050.
"""
import shutil
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = "Delete the legacy skill-file uploads from disk. Use --dry-run to only report."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report what would be deleted and change nothing.")

    def handle(self, *args, **options):
        dry = options["dry_run"]
        root = Path(settings.MEDIA_ROOT) / "skill_files"
        files = [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else []
        size = sum(p.stat().st_size for p in files)

        rows = None
        if "users_userskillfile" in connection.introspection.table_names():
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM users_userskillfile")
                rows = cursor.fetchone()[0]

        self.stdout.write(f"{root}: {len(files)} file(s), {size} bytes. Database rows: "
                          f"{rows if rows is not None else 'table already removed'}.")
        if dry:
            self.stdout.write("Dry run: nothing deleted.")
            return
        if root.is_dir():
            shutil.rmtree(root)
        self.stdout.write(self.style.SUCCESS(f"Deleted {len(files)} file(s)."))
