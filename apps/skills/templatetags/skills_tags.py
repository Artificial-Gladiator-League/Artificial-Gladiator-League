from django import template

from apps.skills import registry

register = template.Library()


@register.simple_tag
def skills_game_names():
    """Names of the games the no-code skills are switched on for (SKILLS_ENABLED_GAMES)."""
    return [label for _game, label in registry.enabled_game_choices()]
