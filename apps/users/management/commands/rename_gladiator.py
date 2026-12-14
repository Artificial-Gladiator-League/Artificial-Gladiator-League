"""Change a gladiator name. This is the ONLY way a name that is already set can change.

    python manage.py rename_gladiator <user_id> "<new name>" --reason "why"

The new name must pass the same checks as a registration (fighter-name rules, not reserved, not taken).
Every change writes a GladiatorNameChange row: who ran it, when, the old name, the new name and the reason.
Fighters that were saved before the change keep their old names; new versions use the new one.
"""
import getpass

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Rename a user's permanent gladiator name (needs a reason; writes an audit log row)."

    def add_arguments(self, parser):
        parser.add_argument("user_id", type=int)
        parser.add_argument("new_name")
        parser.add_argument("--reason", required=True, help="Why the name is being changed (saved in the audit log).")

    def handle(self, *args, user_id, new_name, reason, **options):
        from apps.users.gladiator import rename_gladiator

        user = get_user_model().objects.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"No user with id {user_id}.")
        old = user.ai_name or "(none)"
        try:
            log = rename_gladiator(user, new_name, reason=reason, changed_by=getpass.getuser())
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        self.stdout.write(self.style.SUCCESS(
            f'User {user.pk} ({user.username}): "{old}" -> "{log.new_name}" (audit row {log.pk}).'))
