"""Can this user enter a tournament with their fighter? One answer shared by the tournament list, the detail page
and the join button, so the disabled button and the progress text always agree."""
from __future__ import annotations

from dataclasses import dataclass

from apps.skills import choice


@dataclass
class Gate:
    ok: bool
    reason: str = ""
    played: int = 0
    required: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.required - self.played)


def tournament_gate(user, game_type: str) -> Gate:
    """A permanent account with a fighter for the game."""
    if getattr(user, "is_guest", False):
        return Gate(False, "Create a permanent account to compete")
    if not choice.options(user, game_type):
        return Gate(False, choice.missing_message(game_type))
    return Gate(True)
