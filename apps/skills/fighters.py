"""Saved fighters and their versions, plus who may edit, delete and see the skills.

* Saving needs an account; guests can only try a fight (that path never touches this module).
* A version is created from validated, normalized JSON with a server-computed SHA-256 and is never
  changed. Every edit saves the next version number.
* Deleting a fighter is soft. Old versions stay, and old matches keep their own fighter snapshots,
  so replays never depend on a fighter that was edited or deleted.
"""
from __future__ import annotations

from django.db import IntegrityError, transaction

from apps.skills import conf, qualify
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillReport
from apps.skills.validation import GameNotEnabled, loadout_sha256, validate_loadout


class NotAllowed(Exception):
    pass


def _is_signed_in(user) -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False))


def _is_owner(user, fighter: SkillFighter) -> bool:
    return _is_signed_in(user) and user.pk == fighter.owner_id


# ── Who may do what ──────────────────────────────────────────────────────────────────────────────
def can_edit(user, fighter: SkillFighter) -> bool:
    return _is_owner(user, fighter) and not fighter.is_deleted


def can_delete(user, fighter: SkillFighter) -> bool:
    return _is_owner(user, fighter) and not fighter.is_deleted


def can_view_skills(user, fighter: SkillFighter) -> bool:
    """Skills are private to the owner unless the fighter is published and the owner shares them."""
    if fighter.is_deleted:
        return False
    if _is_owner(user, fighter):
        return True
    return fighter.is_published and fighter.share_skills


# ── Saving ───────────────────────────────────────────────────────────────────────────────────────
def _check_game_enabled(loadout: dict) -> None:
    if not conf.is_game_enabled(loadout["game"]):
        raise GameNotEnabled("This game is not open yet. Choose a game from the list.")


def _add_version(fighter: SkillFighter, loadout: dict) -> SkillFighterVersion:
    last = fighter.versions.order_by("-number").values_list("number", flat=True).first() or 0
    version = SkillFighterVersion.objects.create(
        fighter=fighter, number=last + 1, loadout=loadout, sha256=loadout_sha256(loadout))
    fighter.name = loadout["name"]
    fighter.save(update_fields=["name", "updated_at"])
    qualify.on_save(fighter, version)       # different content starts the user's counter over for this game
    return version


def create_fighter(owner, data, *, game: str | None = None,
                   source: str = SkillFighter.Source.BUILT) -> tuple[SkillFighter, SkillFighterVersion]:
    """Save ``data`` into the owner's slot for this game and source (see ``save_to_slot``)."""
    return save_to_slot(owner, data, game=game, source=source)


def slot_fighter(owner, game: str, source: str = SkillFighter.Source.BUILT) -> SkillFighter | None:
    """The fighter that holds this user's slot (one per user, game and source), or None."""
    return SkillFighter.objects.filter(slot_key=SkillFighter.make_slot_key(owner.pk, game, source)).first()


def save_to_slot(owner, data, *, game: str | None = None,
                 source: str = SkillFighter.Source.BUILT) -> tuple[SkillFighter, SkillFighterVersion]:
    """Validate, normalize and save ``data`` as the newest version of the owner's fighter for this game.

    Each user has at most one built fighter and one skill file per game, enforced by the unique ``slot_key``
    column. A new save replaces the old content in the slot; the old content stays as an earlier version.
    Raises SkillValidationError or NotAllowed.
    """
    if not _is_signed_in(owner) or getattr(owner, "is_guest", False):
        raise NotAllowed("Create an account to save your fighter.")
    loadout = validate_loadout(data, game=game)
    _check_game_enabled(loadout)
    key = SkillFighter.make_slot_key(owner.pk, loadout["game"], source)
    for attempt in range(2):
        try:
            with transaction.atomic():
                fighter = SkillFighter.objects.select_for_update().filter(slot_key=key).first()
                if fighter is None:
                    fighter = SkillFighter.objects.create(
                        owner=owner, game=loadout["game"], name=loadout["name"], source=source, slot_key=key)
                return fighter, _add_version(fighter, loadout)
        except IntegrityError:
            # Two saves for the same empty slot at the same moment: the second one now finds the first.
            if attempt:
                raise
    raise AssertionError("unreachable")


def save_version(fighter: SkillFighter, data, *, editor) -> SkillFighterVersion:
    """Validate, normalize, hash and save the next version. Older versions are left untouched."""
    if not can_edit(editor, fighter):
        raise NotAllowed("You can only change your own fighters.")
    if fighter.slot_key is None:
        raise NotAllowed("This fighter was replaced. It is only kept as history. Save a new one instead.")
    loadout = validate_loadout(data, game=fighter.game)
    _check_game_enabled(loadout)
    with transaction.atomic():
        # Lock the fighter row so two quick edits cannot take the same version number.
        locked = SkillFighter.objects.select_for_update().get(pk=fighter.pk)
        version = _add_version(locked, loadout)
    fighter.refresh_from_db()
    return version


def restore_version(fighter: SkillFighter, version: SkillFighterVersion, *, user,
                    name: str | None = None) -> SkillFighterVersion:
    """Save a NEW version with the same skills as an old one. The old versions are never touched.

    ``name`` is the owner's gladiator name: the new version takes it, whatever the old version was called.
    """
    if not can_edit(user, fighter):
        raise NotAllowed("You can only change your own fighters.")
    if version.fighter_id != fighter.pk:
        raise NotAllowed("That version belongs to another fighter.")
    newest = fighter.versions.order_by("-number").first()
    loadout = {**version.loadout, "name": name} if name else version.loadout
    if version.number == newest.number or loadout_sha256(validate_loadout(loadout, game=fighter.game)) == newest.sha256:
        raise NotAllowed("The current version already has these skills.")
    return save_version(fighter, loadout, editor=user)


def delete_fighter(fighter: SkillFighter, *, user) -> None:
    """Soft delete. Versions and old matches stay as they are. A deleted fighter cannot be challenged."""
    if not can_delete(user, fighter):
        raise NotAllowed("You can only delete your own fighters.")
    fighter.is_deleted = True
    fighter.slot_key = None          # frees the slot; the versions stay as history
    fighter.is_published = False
    fighter.accepts_challenges = False
    fighter.save(update_fields=["is_deleted", "slot_key", "is_published", "accepts_challenges", "updated_at"])


def list_fighters(owner, game: str | None = None):
    """The owner's fighters that hold a slot (not replaced, not deleted), limited to the games users may see."""
    rows = SkillFighter.objects.filter(owner=owner, is_deleted=False, slot_key__isnull=False,
                                       game__in=conf.enabled_games())
    return rows.filter(game=game) if game else rows


def earlier_fighters(owner):
    """Fighters that were replaced in their slot and not deleted: kept only as history."""
    return SkillFighter.objects.filter(owner=owner, is_deleted=False, slot_key__isnull=True,
                                       game__in=conf.enabled_games()).order_by("-updated_at")


# ── Publishing, challenges and sharing ───────────────────────────────────────────────────────────
SHARING_ACTIONS = ("publish", "unpublish", "accept_on", "accept_off", "share_on", "share_off")


def set_sharing(fighter: SkillFighter, action: str, *, user) -> str:
    """Apply one switch on the owner's fighter and return a plain sentence about what changed.

    Publishing makes the name, game and record public. Accepting challenges needs a published
    fighter, and unpublishing turns it off. Sharing skills is its own choice: skills are shown
    only while the fighter is published and the owner has chosen to share them.
    """
    if not _is_signed_in(user) or getattr(user, "is_guest", False):
        raise NotAllowed("Create an account to publish your fighters.")
    if action not in SHARING_ACTIONS:
        raise NotAllowed("That change is not available.")
    with transaction.atomic():
        locked = SkillFighter.objects.select_for_update().get(pk=fighter.pk)
        if not can_edit(user, locked) or not conf.is_game_enabled(locked.game) or locked.slot_key is None:
            raise NotAllowed("You can only change your own fighters.")
        if action == "publish":
            if locked.publish_blocked:
                raise NotAllowed("Staff turned publishing off for this fighter. Contact us if you think that is a mistake.")
            locked.is_published = True
            note = f"{locked.name} is published. Anyone can now see its name and record."
        elif action == "unpublish":
            locked.is_published = False
            locked.accepts_challenges = False
            note = f"{locked.name} is no longer published."
        elif action == "accept_on":
            if not locked.is_published:
                raise NotAllowed("Publish this fighter first. Only published fighters can take challenges.")
            locked.accepts_challenges = True
            note = f"{locked.name} now accepts challenges."
        elif action == "accept_off":
            locked.accepts_challenges = False
            note = f"{locked.name} no longer accepts challenges."
        elif action == "share_on":
            locked.share_skills = True
            note = f"{locked.name}'s skills are shared while it is published."
        else:
            locked.share_skills = False
            note = f"{locked.name}'s skills are private again."
        locked.save(update_fields=["is_published", "accepts_challenges", "share_skills", "updated_at"])
    fighter.refresh_from_db()
    return note


def staff_unpublish(fighters_qs) -> int:
    """Take fighters off the arena for good (until staff say otherwise). Used by the Django admin."""
    return fighters_qs.update(is_published=False, accepts_challenges=False, publish_blocked=True)


def published_fighters(game: str | None = None):
    """Fighters shown in the arena: published, not deleted, and only for games users may see."""
    rows = SkillFighter.objects.filter(is_published=True, is_deleted=False, publish_blocked=False,
                                       slot_key__isnull=False,
                                       game__in=conf.enabled_games()).select_related("owner")
    return rows.filter(game=game) if game else rows


def report_fighter(fighter: SkillFighter, *, reporter, reason: str = "") -> bool:
    """Record a report about a published fighter's name. Returns False if this person already reported it."""
    if not _is_signed_in(reporter) or getattr(reporter, "is_guest", False):
        raise NotAllowed("Create an account to report a fighter.")
    if not fighter.is_published or fighter.is_deleted:
        raise NotAllowed("That fighter is not published.")
    if fighter.owner_id == reporter.pk:
        raise NotAllowed("You cannot report your own fighter.")
    _, created = SkillReport.objects.get_or_create(
        fighter=fighter, reporter=reporter, defaults={"fighter_name": fighter.name, "reason": reason.strip()[:200]})
    return created
