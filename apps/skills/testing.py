"""Test helpers shared by the apps' tests: give a user a saved fighter without going through a page."""
from apps.skills import fighters, registry
from apps.skills.models import SkillFighter


def fighter_loadout(game: str, name: str, weight: int = 5) -> dict:
    rules = list(registry.catalog(game))[:2]
    return {"format_version": 1, "game": game, "name": name,
            "skills": [{"rule": rules[0], "weight": weight}, {"rule": rules[1], "weight": -2}]}


def count_games(user, version, n: int) -> None:
    """Give the user ``n`` counted rated games with this fighter version (as if they had played them)."""
    from apps.skills import qualify
    from apps.skills.models import SkillQualifiedFight

    start = 10_000_000 + (SkillQualifiedFight.objects.filter(kind="rated").count() * 1000)
    for i in range(n):
        qualify.note_play(user, version.loadout, version.fighter, kind="rated", live_game_id=start + i)


def give_fighter(user, game: str = "chess", source: str = SkillFighter.Source.BUILT, name: str | None = None,
                 weight: int = 5):
    """Save a small fighter in the user's slot for this game and source. Returns the version that was saved.

    The user's gladiator name is set first if they have none, because every saved fighter carries it.
    """
    from django.contrib.auth import get_user_model

    if not user.ai_name:
        label = name or f"Gladiator {user.username}"
        get_user_model().objects.filter(pk=user.pk).update(ai_name=label, gladiator_name_key=label.casefold())
        user.ai_name, user.gladiator_name_key, user._ai_name_snapshot = label, label.casefold(), label
    _, version = fighters.save_to_slot(user, fighter_loadout(game, user.ai_name, weight), game=game, source=source)
    return version
