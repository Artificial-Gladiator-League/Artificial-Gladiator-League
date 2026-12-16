"""Past challenge matches. Challenges can no longer be sent (the feature was removed), but the matches already
played keep their result and replay, so this module only reads a match's sides.
"""
from __future__ import annotations

from apps.skills.models import SkillMatch


def side_of(match: SkillMatch, user) -> int | None:
    """Which side (0 moves first) belongs to this user in a challenge, or None."""
    for index, side in enumerate(match.fighters):
        if side.get("owner_id") is not None and side["owner_id"] == getattr(user, "pk", None):
            return index
    return None
