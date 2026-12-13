"""Version locks: a competition pins an entry to one version id and hash at registration.

Same idea as the Hugging Face SHA audit (pin what was registered, compare before play, treat a
mismatch as a problem and record it), but separate code. The rule here: if anything is off, the
match is skipped and flagged, and no other version is ever used in its place.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from apps.skills.models import SkillFighterVersion
from apps.skills.validation import SkillValidationError, loadout_sha256, validate_loadout

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LockCheck:
    ok: bool
    version: SkillFighterVersion | None = None
    loadout: dict | None = None
    reason: str = ""

    @property
    def skip_and_flag(self) -> bool:
        return not self.ok


def lock_for(version: SkillFighterVersion) -> dict:
    """What a competition stores at registration."""
    return {"version_id": version.pk, "sha256": version.sha256}


def _fail(version_id, expected_sha256, reason, version=None) -> LockCheck:
    log.warning("SKILL_LOCK | Version: %s | Expected: %s... | Result: SKIP -> %s",
                version_id, str(expected_sha256 or "<none>")[:12], reason)
    return LockCheck(ok=False, version=version, reason=reason)


def check_locked_version(version_id, expected_sha256: str) -> LockCheck:
    """Load only the locked version and check its hash. Call this before every match.

    The hash is worked out again from the stored skills and must equal both the hash stored at
    registration and the hash saved on the version.
    """
    try:
        version = SkillFighterVersion.objects.get(pk=version_id)
    except (SkillFighterVersion.DoesNotExist, ValueError, TypeError):
        return _fail(version_id, expected_sha256, "The locked version no longer exists.")

    try:
        loadout = validate_loadout(version.loadout)
    except SkillValidationError:
        return _fail(version_id, expected_sha256, "The locked version is not a valid fighter.", version)

    actual = loadout_sha256(loadout)
    if not expected_sha256 or actual != expected_sha256 or version.sha256 != expected_sha256:
        return _fail(version_id, expected_sha256, "The locked version's hash does not match.", version)
    return LockCheck(ok=True, version=version, loadout=loadout)
