"""Queueing and running skill matches. Matches always run in a worker, never in a web request.

How it behaves
--------------
* With Redis (production): ``queue_match`` saves a row and sends the match id to the Celery worker.
  If no worker is running the row waits; after SKILLS_QUEUE_EXPIRY_SECONDS it is marked failed and
  stops counting against the user's queue limit.
* If the broker cannot be reached the match is marked failed straight away with a plain message.
* Without Redis in local DEBUG mode, settings switch Celery to eager mode: ``.delay`` then runs the
  match inside the calling process. That is for development only.
"""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.skills import conf, qualify, registry
from apps.skills.engine import MatchTimeout, play_match
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.validation import GameNotEnabled, SkillValidationError, loadout_sha256, validate_loadout

log = logging.getLogger(__name__)

Status = SkillMatch.Status
ACTIVE = (Status.QUEUED, Status.RUNNING)


class TooManyQueued(Exception):
    pass


# ── The only entry points views and user-facing pages may use ────────────────────────────────────
# Each one refuses a game that is not in SKILLS_ENABLED_GAMES. ``queue_match``, ``registry.ai_prompt``
# and ``registry.rule_summary`` stay open to the engine and the tests, but no view calls them directly.
def require_enabled(game) -> str:
    if not conf.is_game_enabled(game):
        raise GameNotEnabled("This game is not open yet. Choose a game from the list.")
    return game


def start_fight(owner, game: str, loadouts: list[dict], **kwargs) -> SkillMatch:
    """Queue a fight for a user. Raises GameNotEnabled, TooManyQueued or SkillValidationError."""
    return queue_match(owner, require_enabled(game), loadouts, **kwargs)


def gladiator_name_of(user) -> str:
    """The user's permanent gladiator name; "" for a guest, a visitor or an account that has none yet."""
    if user is None or not getattr(user, "is_authenticated", False) or getattr(user, "is_guest", False):
        return ""
    return getattr(user, "ai_name", "") or ""


def ai_prompt_for_users(game: str, user=None) -> str:
    """The "Copy instructions" text. A signed-in player with a gladiator name gets a prompt that uses that name."""
    return registry.ai_prompt(require_enabled(game), fighter_name=gladiator_name_of(user) or None)


class GladiatorNameMissing(SkillValidationError):
    """The account has no gladiator name yet, so it cannot save a fighter."""

    def __init__(self):
        super().__init__("Choose your gladiator name before you save a fighter.")


def enforce_gladiator_name(loadout, user, *, adopt: bool = False):
    """Return a copy of ``loadout`` whose "name" is the owner's gladiator name.

    * A missing (or blank) name is filled in.
    * A name that is the same is kept.
    * A different name is refused with a friendly message, unless ``adopt`` is True. ``adopt`` is for a fighter
      that is not the person's own writing (one restored from an old version) and for an uploaded skill file,
      which is stored under the gladiator name whatever name the file has.

    Raises ``GladiatorNameMissing`` for an account that has not chosen a name yet (it cannot save a fighter).
    Call this on the raw loadout BEFORE ``validate_loadout``, so a missing name does not fail validation first.
    """
    name = gladiator_name_of(user)
    if not name:
        raise GladiatorNameMissing()
    if not isinstance(loadout, dict):
        return loadout
    given = loadout.get("name")
    if isinstance(given, str) and given.strip() and given.strip() != name and not adopt:
        raise SkillValidationError(
            f'The name in this file is "{given.strip()}" but your gladiator is "{name}". '
            f'Change it to "{name}" or delete the name line.')
    if given is not None and not isinstance(given, str):
        return loadout          # not text: the normal validation reports it
    return {**loadout, "name": name}


def rule_summary_for_users(game: str) -> list[dict]:
    return registry.rule_summary(require_enabled(game))


def fighter_snapshot(loadout: dict, kind: str = "fighter", fighter_id: int | None = None, *,
                     version_id: int | None = None, version_number: int | None = None,
                     owner_id: int | None = None) -> dict:
    loadout = validate_loadout(loadout)
    snap = {"name": loadout["name"], "kind": kind, "loadout": loadout, "sha256": loadout_sha256(loadout)}
    if fighter_id is not None:
        snap["fighter_id"] = fighter_id
    if version_id is not None:
        snap.update(version_id=version_id, version_number=version_number)
    if owner_id is not None:
        snap["owner_id"] = owner_id
    return snap


def expire_stale_matches(now=None) -> int:
    """Mark fights that never finished as failed so they stop blocking their owners."""
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=conf.queue_expiry_seconds())
    return SkillMatch.objects.filter(status__in=ACTIVE, created_at__lt=cutoff).update(
        status=Status.FAILED, finished_at=now,
        error="This fight did not run in time. Please start it again.")


def fail_if_stuck(match: SkillMatch) -> SkillMatch:
    """Stop a fight page waiting forever when the worker never ran (or never finished) the match."""
    if match.status in ACTIVE and match.created_at < timezone.now() - timedelta(seconds=conf.stuck_after_seconds()):
        SkillMatch.objects.filter(pk=match.pk, status__in=ACTIVE).update(
            status=Status.FAILED, finished_at=timezone.now(),
            error="This fight did not run in time. Please start it again.")
        match.refresh_from_db()
    return match


def queue_match(owner, game: str, loadouts: list[dict], *, kinds=("fighter", "fighter"), seed=None,
                fighter_ids=(None, None)) -> SkillMatch:
    """Save a fight and send it to the worker. Raises TooManyQueued past the per-user limit.

    """
    snapshots = [fighter_snapshot(lo, kind, fid) for lo, kind, fid in zip(loadouts, kinds, fighter_ids)]
    return enqueue_snapshots(owner, game, snapshots, seed=seed)


def enqueue_snapshots(owner, game: str, snapshots: list[dict], *, seed=None,
                      challenged_owner=None) -> SkillMatch:
    """``queue_match`` for sides that are already snapshots. A challenge also has a site-wide queue limit."""
    for snap in snapshots:
        if snap["loadout"]["game"] != game:
            raise ValueError("Both fighters must be for the same game.")
    expire_stale_matches()
    with transaction.atomic():
        # Lock the user's row so two quick requests cannot both slip under the limit.
        get_user_model().objects.select_for_update().get(pk=owner.pk)
        waiting = SkillMatch.objects.filter(owner=owner, status__in=ACTIVE).count()
        if waiting >= conf.max_queued_per_user():
            raise TooManyQueued(
                f"You already have {waiting} fights waiting. Wait for one to finish, then try again.")
        if challenged_owner is not None:
            busy = SkillMatch.objects.filter(challenged_owner__isnull=False, status__in=ACTIVE).count()
            if busy >= conf.max_queued_challenges():
                raise TooManyQueued("A lot of challenges are waiting right now. Try again in a few minutes.")
        pair = sorted(s["fighter_id"] for s in snapshots if s.get("fighter_id"))
        pair_key = "-".join(map(str, pair)) if challenged_owner is not None and len(pair) == 2 else ""
        match = SkillMatch.objects.create(
            owner=owner, challenged_owner=challenged_owner, game=game, fighters=snapshots, pair_key=pair_key,
            seed=str(seed if seed is not None else secrets.token_hex(8)))
        transaction.on_commit(lambda: dispatch(match.pk))
    return match


def enqueue_open_match(game: str, snapshots: list[dict], *, seed=None) -> SkillMatch:
    """Queue a match for a Quick Challenge: two fighter snapshots and no owners.

    The match has no owner and no challenged owner, so it is never counted in a record or a qualification
    counter (``_finish`` only does that for a challenge). Which fighter moves first is chosen at random here.
    Raises GameNotEnabled, or TooManyQueued when the whole site already has too many quick matches waiting.
    """
    require_enabled(game)
    if len(snapshots) != 2 or any(snap["loadout"]["game"] != game for snap in snapshots):
        raise ValueError("Both fighters must be for the same game.")
    order = list(snapshots)
    if secrets.randbelow(2):
        order.reverse()
    expire_stale_matches()
    with transaction.atomic():
        busy = SkillMatch.objects.filter(owner__isnull=True, challenged_owner__isnull=True,
                                         status__in=ACTIVE).count()
        if busy >= conf.max_queued_quick():
            raise TooManyQueued("A lot of quick challenges are waiting right now. Try again in a minute.")
        match = SkillMatch.objects.create(
            game=game, fighters=order, seed=str(seed if seed is not None else secrets.token_hex(8)))
        transaction.on_commit(lambda: dispatch(match.pk))
    return match


def dispatch(match_id: int) -> None:
    from apps.skills.tasks import run_skill_match
    try:
        run_skill_match.delay(match_id)
    except Exception:
        log.exception("Could not send skill match %s to the worker", match_id)
        SkillMatch.objects.filter(pk=match_id, status=Status.QUEUED).update(
            status=Status.FAILED, finished_at=timezone.now(),
            error="Fights are not available right now. Please try again in a minute.")


def run_match_now(match_id: int) -> SkillMatch | None:
    """Play a queued match and store the result. Safe to call twice: the second call does nothing."""
    with transaction.atomic():
        try:
            match = SkillMatch.objects.select_for_update().get(pk=match_id)
        except SkillMatch.DoesNotExist:
            return None
        if match.status != Status.QUEUED:
            return match
        match.status = Status.RUNNING
        match.started_at = timezone.now()
        match.save(update_fields=["status", "started_at"])

    try:
        for side in match.fighters:
            # Always play exactly the stored fighter: refuse if it does not match its hash.
            if loadout_sha256(side["loadout"]) != side["sha256"]:
                raise ValueError("fighter hash mismatch")
        result = play_match(match.game, [s["loadout"] for s in match.fighters], seed=match.seed)
    except MatchTimeout:
        return _finish(match, Status.TIMED_OUT, error="This fight took too long and was stopped.")
    except Exception:
        log.exception("Skill match %s failed", match_id)
        return _finish(match, Status.FAILED, error="Something went wrong with this fight. Please try again.")

    data = result.to_dict()
    match.moves = data.pop("moves")
    match.decisions = data.pop("decisions")
    match.private_events = result.private_events if match.game == "israelis_holdem" else []
    match.result = {k: data[k] for k in ("winner", "reason", "length", "turns", "max_repeat")}
    return _finish(match, Status.FINISHED)


def _finish(match: SkillMatch, status: str, error: str = "") -> SkillMatch:
    with transaction.atomic():
        match.status = status
        match.error = error
        match.finished_at = timezone.now()
        match.save()
        if status == Status.FINISHED and match.challenged_owner_id:
            apply_record(match)
    return match


def apply_record(match: SkillMatch) -> bool:
    """Add one finished challenge to both fighters' win/loss/draw record, once per match.

    The ``record_applied`` flag is flipped with a conditional UPDATE, so only the call that flips it
    adds the result: a refreshed page, a second worker or a task that runs twice adds nothing more.
    Only the first ``SKILLS_RECORD_PAIR_DAILY_LIMIT`` matches between the same two fighters in 24 hours
    change the records (so two accounts cannot farm wins). A match past the limit is still played and
    shown; it just is not counted. Returns True only if the records changed.
    """
    with transaction.atomic():
        if not SkillMatch.objects.filter(pk=match.pk, record_applied=False).update(record_applied=True):
            return False
        match.record_applied = True
        if match.pair_key and _pair_over_limit(match):
            return False
        SkillMatch.objects.filter(pk=match.pk).update(record_counted=True)
        match.record_counted = True
        winner = (match.result or {}).get("winner")
        for index, side in enumerate(match.fighters):
            fighter_id = side.get("fighter_id")
            if not fighter_id:
                continue
            column = "draws" if winner is None else ("wins" if winner == index else "losses")
            SkillFighter.objects.filter(pk=fighter_id).update(**{column: F(column) + 1})
        _count_for_qualification(match)
        return True


def _count_for_qualification(match: SkillMatch) -> None:
    """Qualification is extra: if it fails, log it and keep the record update."""
    try:
        with transaction.atomic():
            qualify.count_match(match)
    except Exception:
        log.exception("Could not count skill match %s for qualification", match.pk)


def _pair_over_limit(match: SkillMatch) -> bool:
    """Has this pair of fighters already used up today's counted matches? The two fighter rows are locked
    first, so two matches of the same pair finishing together are counted one after the other."""
    ids = [s["fighter_id"] for s in match.fighters if s.get("fighter_id")]
    list(SkillFighter.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    since = (match.finished_at or timezone.now()) - timedelta(hours=24)
    counted = SkillMatch.objects.filter(pair_key=match.pair_key, record_counted=True,
                                        finished_at__gte=since).exclude(pk=match.pk).count()
    return counted >= conf.record_pair_daily_limit()
