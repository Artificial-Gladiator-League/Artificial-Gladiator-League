"""The rule registry: one catalog of rule cards per game.

A rule card is data (name, plain sentence, options, how its 0-to-1 value is worked out, when it
counts as fired) plus the function that computes the value. The builder screens, the validator and
the "Copy instructions" prompt are all generated from these cards. To add a game, add its adapter
module under ``apps/skills/games`` that calls ``register_game`` with its cards.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from apps.skills import conf

GAME_LABELS = {
    "chess": "Chess",
    "breakthrough": "Breakthrough",
    "israelis": "Israelis",
    "israelis_holdem": "Israelis Hold'em",
}
GAMES = tuple(GAME_LABELS)

# A sample request for the "Make it with your own AI" tab, in the words of each game.
AI_EXAMPLES = {
    "chess": "a careful player that protects its pieces",
    "breakthrough": "a patient player that keeps its pieces side by side",
    "israelis": "a careful player that never leaves a lone checker to be hit",
    "israelis_holdem": "a careful player that never leaves a lone checker to be hit",
}


@dataclass(frozen=True)
class Option:
    key: str
    kind: str                     # "bool" or "int"
    default: object
    sentence: str                 # shown next to the control
    minimum: int | None = None
    maximum: int | None = None


@dataclass(frozen=True)
class RuleCard:
    game: str
    name: str
    sentence: str                 # "Take valuable pieces."
    feature_doc: str              # how the value from 0 to 1 is worked out
    fired_doc: str                # when the rule counts as fired on a move
    options: tuple[Option, ...]
    feature: Callable             # (candidate, options dict) -> float from 0 to 1
    decisions: tuple[str, ...] = ("move",)   # which decisions the rule scores


# Every rule can be limited to a stretch of the fighter's own turns.
TURN_OPTIONS = (
    Option("from_turn", "int", None, "Only from this turn on.", 1, conf.MAX_TURN),
    Option("until_turn", "int", None, "Only until this turn.", 1, conf.MAX_TURN),
)

_CATALOGS: dict[str, dict[str, RuleCard]] = {}
_ADAPTERS: dict[str, Callable] = {}


def register_game(game: str, cards: list[RuleCard], adapter_factory: Callable) -> None:
    if game not in GAME_LABELS:
        raise ValueError(f"Unknown game {game!r}")
    catalog = {}
    for card in cards:
        if card.game != game or card.name in catalog:
            raise ValueError(f"Bad rule card {card.name!r} for {game}")
        catalog[card.name] = card
    _CATALOGS[game] = catalog
    _ADAPTERS[game] = adapter_factory


def _load() -> None:
    if len(_CATALOGS) < len(GAMES):
        from apps.skills import games  # noqa: F401  (importing registers every game)
        games.load_all()


def catalog(game: str) -> dict[str, RuleCard]:
    _load()
    try:
        return _CATALOGS[game]
    except KeyError:
        raise KeyError(f"Unknown game {game!r}") from None


def adapter_for(game: str):
    _load()
    return _ADAPTERS[game]()


def all_options(card: RuleCard) -> tuple[Option, ...]:
    return card.options + TURN_OPTIONS


def enabled_game_choices() -> list[tuple[str, str]]:
    """(game, label) pairs for any screen that lists games. Respects SKILLS_ENABLED_GAMES."""
    return [(game, GAME_LABELS[game]) for game in conf.enabled_games()]


def format_value(value: float) -> str:
    text = f"{value:+.1f}"
    return text[:-2] if text.endswith(".0") else text


def fired_message(turn: int, fighter_name: str, value: float, sentence: str) -> str:
    """The replay line, for example: Turn 14: Queen Hunter +5 (Take valuable pieces)."""
    return f"Turn {turn}: {fighter_name} {format_value(value)} ({sentence.rstrip('.')})"


def rule_summary(game: str) -> list[dict]:
    """Rule cards as plain data for screens and for the AI prompt."""
    out = []
    for card in catalog(game).values():
        out.append({
            "name": card.name,
            "sentence": card.sentence,
            "feature": card.feature_doc,
            "fired": card.fired_doc,
            "options": [
                {"key": o.key, "kind": o.kind, "default": o.default, "sentence": o.sentence,
                 "min": o.minimum, "max": o.maximum}
                for o in all_options(card)
            ],
        })
    return out


TURN_MEANING = {
    "israelis": "A turn is one tile together with all the checker steps it gives.",
    "israelis_holdem": "A turn is one tile together with all the checker steps it gives.",
}
DEFAULT_TURN_MEANING = "A turn is one move."


def ai_prompt(game: str, fighter_name: str | None = None) -> str:
    """Ready-made instructions a person can paste into any AI assistant.

    With ``fighter_name`` (a signed-in player's gladiator name) the prompt shows that exact name and tells the
    assistant to use it. Without it the prompt stays generic, as it is for a guest.
    """
    label = GAME_LABELS[game]
    name_line = ('  "name": ' + json.dumps(fighter_name, ensure_ascii=False) + ","
                 if fighter_name else '  "name": "A short name for the fighter",')
    name_rule = (f'The name must be exactly {json.dumps(fighter_name, ensure_ascii=False)}. Use exactly this name: '
                 "do not change, shorten or translate it."
                 if fighter_name else
                 'The name is {min}-{max} characters: letters, numbers, spaces and - \' . _ ! ? only.'.format(
                     min=conf.NAME_MIN, max=conf.NAME_MAX))
    lines = [
        f"I am building a {label} fighter for a game site. A fighter is a short list of skills. "
        "Please write it for me in exactly the format below. Reply with ONLY that text: no extra words "
        "and no code fences.",
        "",
        "Format (keep every curly bracket, square bracket, quotation mark and comma as shown):",
        "{",
        f'  "format_version": {conf.FORMAT_VERSION},',
        f'  "game": "{game}",',
        name_line,
        '  "skills": [ {"rule": "<rule name>", "weight": <number>}, ... ]',
        "}",
        "",
        f"Rules: use between {conf.MIN_SKILLS} and {conf.MAX_SKILLS} skills. Use each rule at most once. "
        f"Each weight is a number from {conf.MIN_WEIGHT} to {conf.MAX_WEIGHT}: positive means "
        f'"do this more", negative means "avoid this". {name_rule}',
        'Every skill may also have "from_turn" and/or "until_turn" (whole numbers) to limit it to '
        f"some of the fighter's own turns. {TURN_MEANING.get(game, DEFAULT_TURN_MEANING)}",
        "",
        f"The rules you can use for {label}:",
    ]
    for card in catalog(game).values():
        lines.append(f'- "{card.name}": {card.sentence}')
        for opt in card.options:
            if opt.kind == "bool":
                lines.append(f'    option "{opt.key}" (true or false, default {str(opt.default).lower()}): {opt.sentence}')
            else:
                lines.append(f'    option "{opt.key}" (whole number {opt.minimum} to {opt.maximum}, '
                             f"default {opt.default}): {opt.sentence}")
    lines += ["", "Here is the fighter I want:", "<describe your fighter here>"]
    return "\n".join(lines)
