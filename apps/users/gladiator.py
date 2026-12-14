"""The gladiator name: one permanent, unique name for every real account.

It is stored in ``CustomUser.ai_name`` (the field that always held the "AI name"), next to
``gladiator_name_key``, the case-insensitive form that carries the unique index. MySQL and MariaDB do not
all support functional unique indexes, so the key is a plain column.

How the name stays permanent (each layer works on its own):
  1. ``CustomUser.save`` refuses to change a name that is already set.
  2. No ModelForm that edits a user contains it.
  3. The Django admin shows it read-only.
  4. No view or URL renames it.
  5. The only writers are ``claim_name`` (first time, atomic) and ``rename_gladiator`` (the management
     command, with an audit row).
"""
from __future__ import annotations

import re
import unicodedata

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

RESERVED_NAMES = ("admin", "administrator", "staff", "moderator", "support", "official", "system")
# Names the site once gave to its own fighters. They still appear in old match history, so nobody may take them.
FORMER_SITE_FIGHTERS = ("Sparring Partner", "Berserker", "Fortress", "Squeezer")
NAME_LOCKED_MESSAGE = "Your gladiator name is permanent and cannot be changed."
NAME_WARNING = "This name is permanent and cannot be changed later."
NAME_TAKEN_MESSAGE = "This gladiator name is already taken. Choose another one."

_IGNORED = re.compile(r"[\s\-_.'!?]+")


def name_key(name) -> str:
    """The case-insensitive identity of a name: NFKC-normalized, spaces collapsed, then casefolded."""
    text = unicodedata.normalize("NFKC", name or "")
    return " ".join(text.split()).casefold()


def _loose(key: str) -> str:
    """Spaces and punctuation removed, so "Ad-min" and "ADMIN!" count as the reserved name "admin"."""
    return _IGNORED.sub("", key)


def reserved_keys() -> set[str]:
    return {_loose(name_key(n)) for n in (*RESERVED_NAMES, *FORMER_SITE_FIGHTERS)}


def is_reserved(name) -> bool:
    return _loose(name_key(name)) in reserved_keys()


def check_name(name, *, user=None) -> str:
    """Check a name chosen as a new gladiator name and return the cleaned version.

    Same rules as a fighter name (``apps.skills.validation.validate_name``), and it may not be reserved or
    already taken (ignoring case). ``user`` is left out of the "taken" check, so a guest keeps the name that
    came with the guest account. Raises ``ValidationError`` with a plain message.
    """
    from django.contrib.auth import get_user_model
    from apps.skills.validation import SkillValidationError, validate_name

    try:
        clean = validate_name(name)
    except SkillValidationError as exc:
        raise ValidationError(exc.messages) from None
    if is_reserved(clean):
        raise ValidationError("That name is reserved. Choose another one.")
    taken = get_user_model().objects.filter(Q(gladiator_name_key=name_key(clean)) | Q(ai_name__iexact=clean))
    if user is not None and user.pk:
        taken = taken.exclude(pk=user.pk)
    if taken.exists():
        raise ValidationError(NAME_TAKEN_MESSAGE)
    return clean


def claim_name(user, name: str) -> str:
    """Set the name once, for a real account that has none. Raises ValidationError if it is not allowed.

    The UPDATE only matches a row that still has no name, so two quick requests cannot both win.
    """
    from django.contrib.auth import get_user_model

    clean = check_name(name, user=user)
    key = name_key(clean)
    try:
        with transaction.atomic():
            claimed = get_user_model().objects.filter(
                Q(ai_name__isnull=True) | Q(ai_name=""), pk=user.pk, is_guest=False, gladiator_name_key__isnull=True,
            ).update(ai_name=clean, gladiator_name_key=key)
    except IntegrityError:
        raise ValidationError(NAME_TAKEN_MESSAGE) from None
    if not claimed:
        raise ValidationError(NAME_LOCKED_MESSAGE)
    user.ai_name, user.gladiator_name_key, user._ai_name_snapshot = clean, key, clean
    return clean


def rename_gladiator(user, new_name: str, *, reason: str, changed_by: str = ""):
    """The only way to change a name that is already set. Needs a reason and writes an audit row.

    Used by the ``rename_gladiator`` management command. There is no screen for it.
    """
    from django.contrib.auth import get_user_model
    from apps.users.models import GladiatorNameChange

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to change a gladiator name.")
    if user.is_guest:
        raise ValidationError("Guest accounts have no gladiator name.")
    clean = check_name(new_name, user=user)
    key = name_key(clean)
    users = get_user_model().objects
    try:
        with transaction.atomic():
            old = users.select_for_update().get(pk=user.pk).ai_name or ""
            users.filter(pk=user.pk).update(ai_name=clean, gladiator_name_key=key)
            log = GladiatorNameChange.objects.create(
                user_id=user.pk, changed_by_label=changed_by[:150], old_name=old, new_name=clean, reason=reason)
    except IntegrityError:
        raise ValidationError(NAME_TAKEN_MESSAGE) from None
    user.ai_name, user.gladiator_name_key, user._ai_name_snapshot = clean, key, clean
    return log
