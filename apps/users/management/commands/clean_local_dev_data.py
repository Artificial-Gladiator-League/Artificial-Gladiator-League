"""One-time cleanup of the LOCAL development database.

Deletes every match and game record, and every account that is not a superuser together with its fighters,
fighter versions and skill files. Superusers keep their account but their ratings and win/loss figures go back to
the defaults. Game types and rules, tournaments themselves and the ``_backups``
folder are kept. This is the only place matches are ever deleted.

It is a dry run unless ``--yes`` is given. It refuses to run when DEBUG is off or a database host is not local,
and it writes a JSON backup of the whole database before it deletes anything.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


def refusal_reason() -> str:
    """Why this must not run here, or an empty string when the database is a local development one."""
    if not settings.DEBUG:
        return "DEBUG is False, so this does not look like a development machine."
    for alias, config in settings.DATABASES.items():
        engine = config.get("ENGINE", "")
        host = str(config.get("HOST") or "").strip().lower()
        if not engine.endswith("sqlite3") and host not in LOCAL_HOSTS:
            return f"The database host for '{alias}' is '{host}', which is not local."
    return ""


class Command(BaseCommand):
    help = ("Delete all matches and all non-superuser accounts (with their versions and model files) from the "
            "LOCAL dev database. Dry run unless --yes is given.")

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true", help="Really delete. Without it nothing changes.")
        parser.add_argument("--backup-dir", default=str(Path(settings.BASE_DIR).parent / "_backups"),
                            help="Where the JSON backup is written before deleting (default: ../_backups).")

    @staticmethod
    def _models():
        return {
            "game": apps.get_model("games", "Game"),
            "tournament_match": apps.get_model("tournaments", "Match"),
            "skill_match": apps.get_model("skills", "SkillMatch"),
            "qualified_fight": apps.get_model("skills", "SkillQualifiedFight"),
            "qualification": apps.get_model("skills", "SkillQualification"),
            "fighter": apps.get_model("skills", "SkillFighter"),
            "version": apps.get_model("skills", "SkillFighterVersion"),
        }

    def _counts(self, m, users):
        doomed = users.filter(is_superuser=False)
        fighters = m["fighter"].objects.filter(owner__in=doomed)
        return [
            ("Games (all types)", m["game"].objects.count()),
            ("Tournament matches", m["tournament_match"].objects.count()),
            ("Skill matches", m["skill_match"].objects.count()),
            ("Counted skill/rated games", m["qualified_fight"].objects.count()),
            ("Accounts to delete (not superusers)", doomed.count()),
            ("  of which guests", doomed.filter(is_guest=True).count()),
            ("Fighters of those accounts", fighters.count()),
            ("  of which skill files", fighters.filter(source="file").count()),
            ("Fighter versions of those accounts", m["version"].objects.filter(fighter__in=fighters).count()),
            ("Superusers kept (rating and W/L reset)", users.filter(is_superuser=True).count()),
        ]

    @staticmethod
    def _reset_superusers(users):
        """Rating and win/loss figures go back to the model defaults; nothing else on the account changes."""
        names = ["elo", "elo_chess", "elo_breakthrough", "elo_israelis", "elo_israelis_holdem",
                 "wins", "losses", "draws", "total_games", "current_streak"]
        defaults = {name: users.model._meta.get_field(name).get_default() for name in names}
        users.filter(is_superuser=True).update(**defaults)

    def handle(self, *args, **opts):
        reason = refusal_reason()
        if reason:
            raise CommandError(f"Refusing to run: {reason}")

        from django.contrib.auth import get_user_model
        users = get_user_model().objects
        m = self._models()

        self.stdout.write(self.style.WARNING("LOCAL dev database cleanup"))
        self.stdout.write(f"Database: {settings.DATABASES['default'].get('NAME')} "
                          f"on {settings.DATABASES['default'].get('HOST') or 'local socket'}")
        for label, count in self._counts(m, users):
            self.stdout.write(f"  {label}: {count}")

        if not opts["yes"]:
            self.stdout.write(self.style.NOTICE("Dry run: nothing was changed. Add --yes to delete."))
            return

        backup = self._backup(Path(opts["backup_dir"]))
        self.stdout.write(f"Backup written: {backup}")

        with transaction.atomic():
            m["qualified_fight"].objects.all().delete()
            m["qualification"].objects.update(fights=0)
            m["game"].objects.all().delete()
            m["tournament_match"].objects.all().delete()
            m["skill_match"].objects.all().delete()
            # The fighters, versions and skill files go with their owners (database cascade).
            users.filter(is_superuser=False).delete()
            self._reset_superusers(users)

        self.stdout.write(self.style.SUCCESS("Done. Matches and non-superuser accounts were deleted; "
                                             "superuser ratings and W/L were reset."))
        for label, count in self._counts(m, users):
            self.stdout.write(f"  {label}: {count}")

    def _backup(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"db_before_cleanup_{datetime.now():%Y%m%d_%H%M%S}.json"
        # Opened here, not with dumpdata --output, so the file is UTF-8 whatever the console's code page is.
        with open(target, "w", encoding="utf-8") as handle:
            call_command("dumpdata", natural_foreign=True, natural_primary=True,
                         exclude=["contenttypes", "auth.permission", "sessions"], stdout=handle, verbosity=0)
        if not target.exists() or target.stat().st_size == 0:
            raise CommandError("The backup is empty, so nothing was deleted.")
        return target
