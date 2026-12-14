"""Retire the old model data: report what the migrations will drop, and move ``user_models/`` away.

Run it with ``--dry-run`` first. It never deletes anything: the folder is MOVED to a backup folder, and the
database tables and columns are dropped by the migrations (``users.0051`` and ``tournaments.0044``). Back up the
database before running ``migrate``.

    python manage.py retire_old_models --dry-run
    python manage.py retire_old_models --backup-dir /var/backups/agl
"""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

# (table, column or None, what it holds, optional "flag" for a yes/no column). Counted only while the table or
# column still exists.
REPORT = (
    ("users_usergamemodel", None, "model records (repository ids, pinned versions)"),
    ("users_diagnosticrun", None, "diagnostic runs"),
    ("tournaments_tournamentshacheck", None, "tournament SHA audit rows"),
    ("users_user", "is_official_bot", "official bot accounts (they are deactivated, not deleted)", "flag"),
)
# Columns that hold a stored access token are found by name, so the report shows how many secrets are dropped.
TOKEN_TABLES = ("users_user", "tournaments_tournamentparticipant")


def _columns(table: str) -> set[str]:
    with connection.cursor() as cursor:
        if table not in connection.introspection.table_names(cursor):
            return set()
        return {c.name for c in connection.introspection.get_table_description(cursor, table)}


def count_rows(table: str, column: str | None, flag: bool = False):
    """The number of rows (or non-empty values), or None when the table or column is already gone."""
    columns = _columns(table)
    if not columns or (column and column not in columns):
        return None
    quote = connection.ops.quote_name
    sql = f"SELECT COUNT(*) FROM {quote(table)}"
    if column and flag:
        sql += f" WHERE {quote(column)} = 1"
    elif column:
        sql += f" WHERE {quote(column)} IS NOT NULL AND {quote(column)} <> ''"
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchone()[0]


class Command(BaseCommand):
    help = "Report the old model data the migrations drop, and move user_models/ to a backup folder."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show what would happen; change nothing.")
        parser.add_argument("--user-models-dir", default=str(Path(settings.BASE_DIR) / "user_models"),
                            help="The folder to move (default: <project>/user_models).")
        parser.add_argument("--backup-dir", default=str(Path(settings.BASE_DIR).parent / "_backups"),
                            help="Where the folder is moved to (a new, time-stamped sub-folder is made).")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        self.stdout.write("Rows the migrations will drop:")
        for table, column, label, *kind in REPORT:
            found = count_rows(table, column, bool(kind))
            shown = "already gone" if found is None else str(found)
            self.stdout.write(f"  {label}: {shown}")

        for table in TOKEN_TABLES:
            for column in sorted(c for c in _columns(table) if "token" in c):
                self.stdout.write(f"  {table}.{column} values that hold a stored token: {count_rows(table, column)}")

        source = Path(opts["user_models_dir"])
        if not source.exists():
            self.stdout.write(f"No folder at {source}: nothing to move.")
            return
        size = sum(f.stat().st_size for f in source.rglob("*") if f.is_file())
        target = Path(opts["backup_dir"]) / f"user_models_{datetime.now():%Y%m%d_%H%M%S}"
        self.stdout.write(f"{'Would move' if dry else 'Moving'} {source} ({size / 1_048_576:.1f} MB) to {target}")
        if dry:
            return
        if target.exists():
            raise CommandError(f"{target} already exists.")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        self.stdout.write(self.style.SUCCESS(f"Moved to {target}. Nothing was deleted."))
