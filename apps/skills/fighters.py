"""Saved fighters and their versions, plus who may edit them.

* Saving needs an account; guests can only try a fight (that path never touches this module).
* A version is created from validated, normalized JSON with a server-computed SHA-256 and is never
  changed. Every edit saves the next version number.
* Fighters and versions are never deleted (only erasing the whole account removes them). Old matches keep
  their own fighter snapshots, so replays never depend on a fighter that was edited later.
"""
from __future__ import annotations

from django.db import IntegrityError, transaction

from apps.skills import conf, qualify
from apps.skills.models import SkillFighter, SkillFighterVersion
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


# ── Saving ───────────────────────────────────────────────────────────────────────────────────────
def _check_game_enabled(loadout: dict) -> None:
    if not conf.is_game_enabled(loadout["game"]):
        raise GameNotEnabled("This game is not open yet. Choose a game from the list.")


def is_skill_change(owner, game: str, source: str, loadout: dict) -> bool:
    """True if saving ``loadout`` into the owner's slot changes the SKILLS there. A first save into an empty slot is a
    change (a new upload); a rename or a save with the same skills is not."""
    fighter = slot_fighter(owner, game, source)
    latest = fighter.versions.order_by("-number").first() if fighter is not None else None
    return latest is None or qualify.skills_key(latest.loadout) != qualify.skills_key(loadout)


def _add_version(fighter: SkillFighter, loadout: dict) -> SkillFighterVersion:
    """The one place every save goes through (builder, edit, restore, upload, replacing the file)."""
    from apps.tournaments import disqualify

    previous = fighter.versions.order_by("-number").first()
    changed = previous is None or qualify.skills_key(previous.loadout) != qualify.skills_key(loadout)
    last = previous.number if previous else 0
    version = SkillFighterVersion.objects.create(
        fighter=fighter, number=last + 1, loadout=loadout, sha256=loadout_sha256(loadout))
    fighter.name = loadout["name"]
    fighter.save(update_fields=["name", "updated_at"])
    version.effect = disqualify.Effect()
    if changed:
        qualify.on_skills_changed(fighter, version)     # the user's counter for this game starts over at 0
        version.effect = disqualify.apply_skill_change(fighter.owner, fighter.game)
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


def list_fighters(owner, game: str | None = None):
    """The owner's fighters that hold a slot (not replaced, not deleted), limited to the games users may see."""
    rows = SkillFighter.objects.filter(owner=owner, is_deleted=False, slot_key__isnull=False,
                                       game__in=conf.enabled_games())
    return rows.filter(game=game) if game else rows


def earlier_fighters(owner):
    """Fighters that were replaced in their slot and not deleted: kept only as history."""
    return SkillFighter.objects.filter(owner=owner, is_deleted=False, slot_key__isnull=True,
                                       game__in=conf.enabled_games()).order_by("-updated_at")
