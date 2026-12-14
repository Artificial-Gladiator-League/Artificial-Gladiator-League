"""Can this user enter a tournament with their fighter? One answer shared by the tournament list, the detail page
and the join button, so the disabled button and the progress text always agree.

The rule is ``apps.users.rating_lock.can_join_tournament``: a permanent account, a fighter for the game, and the
counter (``apps.skills.qualify``) at 30 for the content that will play."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Gate:
    ok: bool
    reason: str = ""
    played: int = 0
    required: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.required - self.played)


def tournament_gate(user, game_type: str, *, version=None, tournament_type: str | None = None) -> Gate:
    """Eligible if the fighter ``version`` (or, without one, any fighter the user has) may enter."""
    from apps.skills import qualify
    from apps.users import rating_lock

    allowed, reason = rating_lock.can_join_tournament(
        user, game_type, version=version, tournament_type=tournament_type)
    if allowed:
        return Gate(True)
    standing = qualify.standing_for(user, game_type)
    return Gate(False, reason, standing.done, standing.needed)
