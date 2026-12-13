"""Challenges: a signed-in user sends one of their fighters against another user's published fighter.

The server plays both sides in the worker, so the other owner does not need to be online. Each side
of the match stores the exact version id, number and SHA-256 that fought, plus a copy of the
skills, so the match stays correct if either fighter is edited or deleted later.
"""
from __future__ import annotations

import secrets

from django.db import transaction
from django.db.models import Q
from apps.skills import conf, fighters, service
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.validation import loadout_sha256
from apps.users.guests import is_guest, rate_allowed


class ChallengeRefused(Exception):
    """The challenge cannot be made. The message says why in plain words and is safe to show."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def display_name(user) -> str:
    """The owner name shown to other people: the AI name if they set one, else the username."""
    if user is None:
        return "a deleted account"
    return getattr(user, "ai_name", "") or user.get_username()


def _check(user, mine: SkillFighter, target: SkillFighter) -> None:
    if user is None or not user.is_authenticated or is_guest(user):
        raise ChallengeRefused("Create an account to challenge other fighters.", 403)
    if mine.owner_id != user.pk or mine.is_deleted:
        raise ChallengeRefused("Pick one of your own fighters to send.")
    if target.owner_id == user.pk:
        raise ChallengeRefused("You can't challenge your own fighters. Pick someone else's fighter.")
    if target.is_deleted or not target.is_published or target.publish_blocked or not conf.is_game_enabled(target.game):
        raise ChallengeRefused("That fighter is not in the arena any more.")
    if not target.accepts_challenges:
        raise ChallengeRefused("That fighter is not taking challenges right now.")
    if mine.game != target.game:
        raise ChallengeRefused("Both fighters must play the same game.")


def _latest_version(fighter: SkillFighter) -> SkillFighterVersion:
    return fighter.versions.order_by("-number").first()


def challenge(user, mine: SkillFighter, target: SkillFighter) -> SkillMatch:
    """Check the rules and the limits, then queue the match. Raises ChallengeRefused or service.TooManyQueued.

    Limits (all counted per hour unless stated): per user, per challenged fighter, and the number of
    challenges waiting on the whole site. A challenge the rules refuse does not use up a limit.
    """
    _check(user, mine, target)
    service.require_enabled(mine.game)
    if not rate_allowed("skills-challenge", f"user:{user.pk}", conf.rate_limit("challenge")):
        raise ChallengeRefused("You are sending challenges too quickly. Wait a few minutes, then try again.", 429)
    if not rate_allowed("skills-challenge-target", f"fighter:{target.pk}", conf.rate_limit("challenge_target")):
        raise ChallengeRefused(f"{target.name} has had a lot of challenges. Try again a little later.", 429)

    with transaction.atomic():
        sides = []
        for fighter in (mine, target):
            version = _latest_version(fighter)
            snap = service.fighter_snapshot(
                version.loadout, "fighter", fighter.pk,
                version_id=version.pk, version_number=version.number, owner_id=fighter.owner_id)
            if snap["sha256"] != version.sha256 or loadout_sha256(version.loadout) != version.sha256:
                raise ChallengeRefused("Something is wrong with that fighter. Try another one.")
            sides.append(snap)
        # Colours are decided by chance so the challenger is not always White.
        if secrets.randbelow(2):
            sides.reverse()
        return service.enqueue_snapshots(
            user, mine.game, sides, challenged_owner=target.owner)


def my_challenges(user):
    """Challenges this user sent or received, newest first."""
    return SkillMatch.objects.filter(
        Q(owner=user) | Q(challenged_owner=user), challenged_owner__isnull=False,
        game__in=conf.enabled_games()).select_related("owner", "challenged_owner")


def side_of(match: SkillMatch, user) -> int | None:
    """Which side (0 moves first) belongs to this user in a challenge, or None."""
    for index, side in enumerate(match.fighters):
        if side.get("owner_id") is not None and side["owner_id"] == getattr(user, "pk", None):
            return index
    return None
