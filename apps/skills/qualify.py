"""Qualification: how many real fights a set of skills has been through, before a competition may take it.

Same idea as the Hugging Face repo-change cooldown (a changed model must play N rated games before a
tournament), but separate code and counted per set of skills:

* A "set of skills" is the game plus the normalized skills. The name is not part of it, so a name-only
  edit, or a restore that gives the same skills, keeps its count. Skill order does not matter either:
  the bot adds up every skill's score, so a different order plays the same moves.
* A counted fight is a finished challenge between fighters of two different owners, and only while the
  fight also changed the records (so the pair limit applies). Guest fights, sparring-bot fights, failed
  fights and fights between two fighters of one owner never count.
* Each side is counted on its own: a fight can count for one side and not the other.
* Per fighter and set of skills at most ``SKILLS_QUALIFY_DAILY_CAP`` fights count in any rolling 24 hours,
  and they must be against ``SKILLS_QUALIFY_MIN_OPPONENTS`` different owners.

No competition calls ``is_qualified`` yet. Locking a version for a competition is in ``locks.py``.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.skills import conf, locks
from apps.skills.models import (SkillFighter, SkillMatch, SkillQualification, SkillQualificationReset,
                                SkillQualifiedFight)
from apps.skills.validation import SkillValidationError, canonical_json, validate_loadout

log = logging.getLogger(__name__)


def skills_key(loadout: dict) -> str:
    """The same key for the same skills: the name is left out and the skills are put in a fixed order.

    The loadout is normalized again first, so 5 and 5.0 match and an option left out matches its default.
    """
    try:
        clean = validate_loadout(loadout)
    except SkillValidationError:
        clean = loadout
    body = {"format_version": clean.get("format_version"), "game": clean.get("game"),
            "skills": sorted(clean.get("skills") or [], key=lambda s: str(s.get("rule")))}
    return hashlib.sha256(canonical_json(body).encode("ascii")).hexdigest()


# ── Counting ─────────────────────────────────────────────────────────────────────────────────────
def count_match(match: SkillMatch) -> list[int]:
    """Count one finished challenge for each side that is allowed to count. Returns the fighter ids counted.

    Call it from ``service.apply_record``, after the records changed. It is safe to call twice: the unique
    (side, match) row means a second call adds nothing.
    """
    if not (match.record_counted and match.challenged_owner_id and match.status == SkillMatch.Status.FINISHED):
        return []
    sides = match.fighters
    if len(sides) != 2:
        return []
    ids = [s.get("fighter_id") for s in sides]
    owners = [s.get("owner_id") for s in sides]
    if None in ids or None in owners or owners[0] == owners[1]:
        return []
    when = match.finished_at or timezone.now()
    counted = []
    with transaction.atomic():
        # The same lock order as the record limit, so two fights finishing together are counted one by one.
        list(SkillFighter.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        for index, side in enumerate(sides):
            if _count_side(match, ids[index], skills_key(side["loadout"]), owners[1 - index], when):
                counted.append(ids[index])
    return counted


def _count_side(match, fighter_id, key, opponent_owner_id, when) -> bool:
    qualification, _ = SkillQualification.objects.get_or_create(fighter_id=fighter_id, skills_key=key)
    recent = qualification.fight_log.filter(counted_at__gt=when - timedelta(hours=24)).count()
    if recent >= conf.qualify_daily_cap():
        return False
    try:
        with transaction.atomic():
            SkillQualifiedFight.objects.create(
                qualification=qualification, match=match, opponent_owner_id=opponent_owner_id, counted_at=when)
    except IntegrityError:
        return False
    SkillQualification.objects.filter(pk=qualification.pk).update(fights=F("fights") + 1)
    return True


# ── Answers ──────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Standing:
    ok: bool
    done: int
    needed: int
    reason: str
    label: str

    def as_tuple(self) -> tuple[bool, int, int, str]:
        return self.ok, self.done, self.needed, self.reason


def _standing(done: int, opponents: int) -> Standing:
    needed, min_opponents = conf.qualify_fights(), conf.qualify_min_opponents()
    if done < needed:
        return Standing(False, done, needed, f"{done} of {needed} counted fights so far.", f"{done} of {needed} fights")
    if opponents < min_opponents:
        return Standing(False, done, needed,
                        f"The fights were against {opponents} different player{'s' if opponents != 1 else ''}. "
                        f"It needs {min_opponents}.", "Needs more opponents")
    return Standing(True, done, needed, "Qualified.", "Qualified")


def standings(fighter_id: int, versions) -> dict[int, Standing]:
    """The standing of each version (by version id). Versions with the same skills share one answer."""
    keys = {v.pk: skills_key(v.loadout) for v in versions}
    rows = {q.skills_key: q for q in SkillQualification.objects.filter(fighter_id=fighter_id, skills_key__in=set(keys.values()))}
    cache = {}
    for key in set(keys.values()):
        row = rows.get(key)
        if row is None:
            cache[key] = _standing(0, 0)
            continue
        opponents = row.fight_log.filter(voided=False).values("opponent_owner_id").distinct().count()
        cache[key] = _standing(row.fights, opponents)
    return {pk: cache[key] for pk, key in keys.items()}


def is_qualified(version) -> tuple[bool, int, int, str]:
    """(qualified, fights done, fights needed, reason in plain words) for one version.

    A version is judged by the counts of its own skills, however it is locked or restored.
    """
    return standings(version.fighter_id, [version])[version.pk].as_tuple()


def is_qualified_for_entry(lock: dict) -> tuple[bool, int, int, str]:
    """``is_qualified`` for a locked entry (``locks.lock_for``): the locked version must still check out."""
    check = locks.check_locked_version(lock.get("version_id"), lock.get("sha256"))
    if not check.ok:
        return False, 0, conf.qualify_fights(), check.reason
    return is_qualified(check.version)


# ── Staff reset ──────────────────────────────────────────────────────────────────────────────────
def reset(qualification: SkillQualification, *, staff, reason: str) -> SkillQualificationReset:
    """Start one count over. The reason is required; who did it and when is stored and logged."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Give a reason for the reset.")
    with transaction.atomic():
        list(SkillFighter.objects.select_for_update().filter(pk=qualification.fighter_id))
        locked = SkillQualification.objects.select_for_update().get(pk=qualification.pk)
        before = locked.fights
        locked.fight_log.filter(voided=False).update(voided=True)
        locked.fights = 0
        locked.save(update_fields=["fights", "updated_at"])
        entry = SkillQualificationReset.objects.create(
            qualification=locked, staff=staff, staff_name=staff.get_username(), reason=reason[:300],
            fights_before=before)
    log.info("SKILL_QUALIFY_RESET | Fighter: %s | Staff: %s | Fights before: %s | Reason: %s",
             locked.fighter_id, staff.get_username(), before, reason[:300])
    return entry
