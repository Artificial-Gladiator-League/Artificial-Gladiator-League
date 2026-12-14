"""Which fighter plays a live game: the user's built fighter or their skill file.

A user has at most one of each per game (see ``fighters``). When both exist the user chooses before the game
starts; when only one exists it is used; when neither exists the game cannot start. The choice is always made
on the server from the user's own slots, so a fighter that belongs to someone else can never be picked.

The version that plays is the newest one at the moment the game is created. The game keeps that version, so
changing a fighter later never affects a game that is already running.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.urls import reverse

from apps.skills import conf, fighters, registry
from apps.skills.models import SkillFighter, SkillFighterVersion

SOURCES = (SkillFighter.Source.BUILT, SkillFighter.Source.FILE)
SOURCE_LABELS = {SkillFighter.Source.BUILT: "Built fighter", SkillFighter.Source.FILE: "Skill file"}


class ChoiceError(Exception):
    """The player cannot start with a fighter. ``code`` is ``missing``, ``choose`` or ``invalid``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Option:
    source: str
    label: str
    fighter: SkillFighter
    version: SkillFighterVersion


def _label(game: str) -> str:
    return registry.GAME_LABELS.get(game, game)


def options(user, game: str) -> list[Option]:
    """The fighters this user could play ``game`` with, built fighter first."""
    if user is None or not getattr(user, "is_authenticated", False) or not conf.is_game_enabled(game):
        return []
    found = []
    for source in SOURCES:
        fighter = fighters.slot_fighter(user, game, source)
        if fighter is None or fighter.is_deleted:
            continue
        version = fighter.versions.order_by("-number").first()
        if version is not None:
            found.append(Option(source, SOURCE_LABELS[source], fighter, version))
    return found


def version_by_id(pk) -> SkillFighterVersion | None:
    """A saved fighter version by id, or None (used to keep the version picked when a player queued)."""
    return SkillFighterVersion.objects.filter(pk=pk).first() if pk else None


def missing_message(game: str) -> str:
    return (f"You need a fighter to play {_label(game)}. Build one on the Build Fighter page "
            "or upload a skill file in My skill files.")


def pick(user, game: str, requested: str | None = None) -> SkillFighterVersion:
    """The version that will play for ``user`` in ``game``. Raises ChoiceError when there is no valid choice."""
    found = options(user, game)
    if not found:
        raise ChoiceError("missing", missing_message(game))
    requested = (requested or "").strip()
    if requested:
        for option in found:
            if option.source == requested:
                return option.version
        raise ChoiceError("invalid", f"You have no {SOURCE_LABELS.get(requested, 'such fighter').lower()} "
                                     f"for {_label(game)}. Choose one of the fighters you have.")
    if len(found) == 1:
        return found[0].version
    raise ChoiceError("choose", "You have a built fighter and a skill file for this game. "
                                "Choose which one plays before you start.")


def describe(user, game: str) -> dict:
    """What a page needs to show the choice: the options, whether the player must choose, and the setup links."""
    found = options(user, game)
    return {
        "game": game,
        "game_label": _label(game),
        "options": [{"source": o.source, "label": o.label, "name": o.fighter.name,
                     "version": o.version.number} for o in found],
        "needs_choice": len(found) > 1,
        "missing": not found,
        "default": found[0].source if len(found) == 1 else "",
        "builder_url": f"{reverse('skills:new')}?game={game}",
        "upload_url": f"{reverse('users:profile')}?tab=skill-files",
        "message": missing_message(game) if not found else "",
        "need": f"You need a fighter to play {_label(game)}.",
    }


def describe_all(user, games: tuple[str, ...] | list[str]) -> dict[str, dict]:
    """``describe`` for several games, keyed by game (for the lobby, which offers every game)."""
    return {game: describe(user, game) for game in games}
