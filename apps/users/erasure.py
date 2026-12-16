"""Erasing a whole account (GDPR Art. 17).

The account, its fighters, their versions and its skill files are deleted. Every match it played is kept, so
opponents keep their history and replays; the removed player shows as "Deleted user" (see ``apps.users.deleted``).
This is the only place fighter versions are ever deleted.
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import Q

from apps.users.deleted import DELETED_USERNAME


def erase_account(user) -> None:
    from apps.games.models import Game
    from apps.skills.models import SkillMatch

    with transaction.atomic():
        # An open table or a game in progress cannot continue without this player: close it, keep the row.
        Game.objects.filter(Q(white=user) | Q(black=user),
                            status__in=[Game.Status.WAITING, Game.Status.ONGOING]).update(status=Game.Status.ABORTED)

        # A skill fight keeps its result and replay for the other owner, without this player's name or skills.
        for match in SkillMatch.objects.filter(Q(owner=user) | Q(challenged_owner=user)):
            for side in match.fighters:
                if side.get("owner_id") == user.pk:
                    side["name"] = DELETED_USERNAME
                    side["loadout"] = {}
            if match.status in (SkillMatch.Status.QUEUED, SkillMatch.Status.RUNNING):
                match.status = SkillMatch.Status.FAILED
            match.save(update_fields=["fighters", "status"])

        user.delete()
