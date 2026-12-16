"""The counter: how many real games the skills a user plays with have been through, before a tournament takes them.

ONE counter per user and game (``SkillQualification``), shared by the built fighter and the skill file:

* Rated games and counted skill fights both add one. A tournament game never does.
* Every change of the SKILLS of the built fighter or of the skill file (edit, upload, replacing the file, restoring an
  old version) starts it over at 0, whichever of the two the counter follows (``on_skills_changed``). A rename
  or a save with the same skills is not a change.
* The counter also follows the CONTENT of the version that actually plays: the game and the normalized skills,
  never the name (``skills_key``). When a different content plays (``note_play``) it starts over at 0, so switching
  between a built fighter and a file with different skills cannot borrow the other one's games.
* A user needs ``conf.qualify_fights()`` (30) counted games for the same content before a tournament.

Skill fights: a finished challenge between fighters of two different owners that also changed the records (so the
pair limit applies); never guest, sparring-bot, failed or same-owner fights. At most ``qualify_daily_cap()`` skill
fights count per counter in any rolling 24 hours.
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
from apps.skills.models import (SkillFighter, SkillFighterVersion, SkillMatch, SkillQualification,
                                SkillQualificationReset, SkillQualifiedFight)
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


def needed() -> int:
    return conf.qualify_fights()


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

    @property
    def percent(self) -> int:
        return min(100, round(100 * self.done / self.needed)) if self.needed else 100


def _standing(done: int) -> Standing:
    total = needed()
    if done >= total:
        return Standing(True, done, total, "Qualified.", "Qualified")
    return Standing(False, done, total, f"{done} of {total} games counted so far.", f"{done}/{total} rated games")


def counter_for(owner, game: str) -> SkillQualification | None:
    return SkillQualification.objects.filter(counter_key=SkillQualification.make_counter_key(owner.pk, game)).first()


def standing_for(owner, game: str) -> Standing:
    """The user's count for the game (0 if nothing was counted yet)."""
    counter = counter_for(owner, game)
    return _standing(counter.fights if counter else 0)


def standing_of_version(owner, version) -> Standing:
    """The count that applies if ``version`` is the one that plays: the counter only counts for its own content."""
    counter = counter_for(owner, version.loadout["game"])
    if counter is None or counter.skills_key != skills_key(version.loadout):
        return _standing(0)
    return _standing(counter.fights)


def is_qualified(owner, game: str) -> bool:
    return standing_for(owner, game).ok


def is_qualified_for_entry(lock: dict) -> tuple[bool, int, int, str]:
    """For a locked tournament entry (``locks.lock_for``): the locked version must still check out, then the count."""
    check = locks.check_locked_version(lock.get("version_id"), lock.get("sha256"))
    if not check.ok:
        return False, 0, needed(), check.reason
    version = check.version
    return standing_of_version(version.fighter.owner, version).as_tuple()


# ── Changing the counter ─────────────────────────────────────────────────────────────────────────
def _locked_counter(owner_id: int, game: str, key: str, fighter: SkillFighter) -> SkillQualification:
    """The user's live counter, locked for the rest of the transaction (created at 0 if there is none)."""
    counter_key = SkillQualification.make_counter_key(owner_id, game)
    for attempt in range(2):
        counter = SkillQualification.objects.select_for_update().filter(counter_key=counter_key).first()
        if counter is not None:
            return counter
        try:
            with transaction.atomic():
                return SkillQualification.objects.create(
                    owner_id=owner_id, game=game, fighter=fighter, source=fighter.source, skills_key=key,
                    counter_key=counter_key)
        except IntegrityError:
            if attempt:
                raise
    raise AssertionError("unreachable")


def _restart(counter: SkillQualification, key: str, fighter: SkillFighter) -> None:
    """The content changed: the games counted so far are not about this content. Start over at 0."""
    before = counter.fights
    counter.fight_log.filter(voided=False).update(voided=True)
    counter.skills_key, counter.fights = key, 0
    counter.fighter, counter.source = fighter, fighter.source
    counter.save(update_fields=["skills_key", "fights", "fighter", "source", "updated_at"])
    log.info("SKILL_COUNTER_RESTART | Owner: %s | Game: %s | Counted before: %s", counter.owner_id, counter.game, before)


def on_skills_changed(fighter: SkillFighter, version: SkillFighterVersion) -> None:
    """The skills of the built fighter OR the skill file changed: start the game's counter over at 0.

    It does not matter which of the two fighters the counter follows, and it does not matter if the counter had
    not reached 30. A rename or a save with the same skills is not a change (``fighters.is_skill_change``).
    """
    key = skills_key(version.loadout)
    with transaction.atomic():
        counter = SkillQualification.objects.select_for_update().filter(
            counter_key=SkillQualification.make_counter_key(fighter.owner_id, fighter.game)).first()
        if counter is None:
            return
        if counter.source == fighter.source:
            _restart(counter, key, fighter)
            return
        before = counter.fights
        counter.fight_log.filter(voided=False).update(voided=True)
        counter.fights = 0
        counter.save(update_fields=["fights", "updated_at"])
        log.info("SKILL_COUNTER_RESTART | Owner: %s | Game: %s | Counted before: %s | Changed: %s",
                 counter.owner_id, counter.game, before, fighter.source)


def note_play(owner, loadout: dict, fighter: SkillFighter, *, kind: str, live_game_id: int | None = None,
              match: SkillMatch | None = None, opponent_owner_id: int | None = None, when=None) -> bool:
    """Count one game for ``owner`` with the content that played. True if it counted.

    A game is never counted twice (unique per match / live game). If the content is not the one the counter
    follows, the counter starts over first. Skill fights respect the daily cap.
    """
    game, key, when = loadout["game"], skills_key(loadout), when or timezone.now()
    with transaction.atomic():
        counter = _locked_counter(owner.pk if hasattr(owner, "pk") else owner, game, key, fighter)
        if counter.skills_key != key:
            _restart(counter, key, fighter)
        elif counter.source != fighter.source or counter.fighter_id != fighter.pk:
            counter.fighter, counter.source = fighter, fighter.source
            counter.save(update_fields=["fighter", "source", "updated_at"])
        if kind == SkillQualifiedFight.Kind.SKILL:
            recent = counter.fight_log.filter(kind=kind, counted_at__gt=when - timedelta(hours=24)).count()
            if recent >= conf.qualify_daily_cap():
                return False
        try:
            with transaction.atomic():
                SkillQualifiedFight.objects.create(
                    qualification=counter, kind=kind, match=match, live_game_id=live_game_id,
                    opponent_owner_id=opponent_owner_id, counted_at=when)
        except IntegrityError:
            return False
        SkillQualification.objects.filter(pk=counter.pk).update(fights=F("fights") + 1)
        return True


def count_rated_game(game) -> list[int]:
    """Count a finished lobby game for both players with the fighter version each played. Returns the user ids counted.

    A tournament game, a guest game, a game with no result and a game without a pinned fighter never count."""
    if game.is_tournament_game or game.is_guest_game or game.is_instant_game:
        return []
    counted = []
    for user, other, version in ((game.white, game.black, game.white_fighter), (game.black, game.white, game.black_fighter)):
        if user is None or version is None:
            continue
        if note_play(user, version.loadout, version.fighter, kind=SkillQualifiedFight.Kind.RATED,
                     live_game_id=game.pk, opponent_owner_id=getattr(other, "pk", None)):
            counted.append(user.pk)
    return counted


def count_match(match: SkillMatch) -> list[int]:
    """Count one finished challenge for each side that is allowed to count. Returns the fighter ids counted.

    Call it from ``service.apply_record``, after the records changed. Safe to call twice: a second call adds nothing.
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
        fighters = {f.pk: f for f in SkillFighter.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
        for index, side in enumerate(sides):
            fighter = fighters.get(ids[index])
            if fighter is None:
                continue
            if note_play(owners[index], side["loadout"], fighter, kind=SkillQualifiedFight.Kind.SKILL, match=match,
                         opponent_owner_id=owners[1 - index], when=when):
                counted.append(ids[index])
    return counted


# ── Staff reset ──────────────────────────────────────────────────────────────────────────────────
def reset(qualification: SkillQualification, *, staff, reason: str) -> SkillQualificationReset:
    """Start one count over. The reason is required; who did it and when is stored and logged."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Give a reason for the reset.")
    with transaction.atomic():
        locked = SkillQualification.objects.select_for_update().get(pk=qualification.pk)
        before = locked.fights
        locked.fight_log.filter(voided=False).update(voided=True)
        locked.fights = 0
        locked.save(update_fields=["fights", "updated_at"])
        entry = SkillQualificationReset.objects.create(
            qualification=locked, staff=staff, staff_name=staff.get_username(), reason=reason[:300],
            fights_before=before)
    log.info("SKILL_QUALIFY_RESET | Owner: %s | Game: %s | Staff: %s | Fights before: %s | Reason: %s",
             locked.owner_id, locked.game, staff.get_username(), before, reason[:300])
    return entry
