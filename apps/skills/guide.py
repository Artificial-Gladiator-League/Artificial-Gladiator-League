"""What the "How to build a fighter with skills" page shows.

Everything a reader could check (limits, rule names, error messages, the games that are open) is read from the
real code here, so the guide cannot drift from the validator.
"""
from __future__ import annotations

import json

from apps.skills import conf, registry
from apps.skills.validation import SkillValidationError, parse_loadout_text

EXAMPLE_FILES = {"chess": "skills/examples/queen-hunter-chess.json"}

QUEEN_HUNTER = {
    "format_version": conf.FORMAT_VERSION,
    "game": "chess",
    "name": "Queen Hunter",
    "skills": [
        {"rule": "threaten_queen", "weight": 8},
        {"rule": "capture_value", "weight": 5, "safe_only": True},
        {"rule": "safe_move", "weight": 3},
        {"rule": "give_check", "weight": -2},
    ],
}
EXAMPLES = {"chess": QUEEN_HUNTER}


def example_text(loadout: dict) -> str:
    """The text of an example file, exactly as it is saved in static/skills/examples/."""
    return json.dumps(loadout, indent=2) + "\n"


def examples_for_enabled_games() -> list[dict]:
    return [{"game": game, "label": registry.GAME_LABELS[game], "file": EXAMPLE_FILES[game],
             "name": EXAMPLE_FILES[game].rsplit("/", 1)[1], "text": example_text(EXAMPLES[game])}
            for game in conf.enabled_games() if game in EXAMPLES]


def limits() -> dict:
    turn = registry.TURN_OPTIONS[0]
    return {
        "size": f"{conf.max_file_bytes() // 1024} KB" if conf.max_file_bytes() >= 1024 else f"{conf.max_file_bytes()} bytes",
        "min_skills": conf.MIN_SKILLS, "max_skills": conf.MAX_SKILLS,
        "min_weight": conf.MIN_WEIGHT, "max_weight": conf.MAX_WEIGHT,
        "name_min": conf.NAME_MIN, "name_max": conf.NAME_MAX,
        "turn_min": turn.minimum, "turn_max": turn.maximum,
        "format_version": conf.FORMAT_VERSION,
    }


def games_sentence() -> str:
    names = [label for _game, label in registry.enabled_game_choices()]
    if not names:
        return ""
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"Skills work in {joined}."


def _describe(option) -> str:
    if option.kind == "bool":
        return f"{option.sentence} (true or false, starts as {str(option.default).lower()})"
    return f"{option.sentence} (a whole number from {option.minimum} to {option.maximum})"


def rule_lists() -> list[dict]:
    """The rule names a file may use, for every game that is open."""
    out = []
    for game, label in registry.enabled_game_choices():
        rules = [{"name": card.name, "sentence": card.sentence, "options": [(o.key, _describe(o)) for o in card.options]}
                 for card in registry.catalog(game).values()]
        out.append({"game": game, "label": label, "rules": rules})
    return out


# ── Error messages ──────────────────────────────────────────────────────────
def _text(**changes) -> str:
    data = dict(QUEEN_HUNTER, skills=[dict(s) for s in QUEEN_HUNTER["skills"]])
    data.update(changes)
    return json.dumps(data, indent=2)


def _without(key) -> str:
    data = json.loads(_text())
    del data[key]
    return json.dumps(data, indent=2)


def _skills(*skills) -> str:
    return _text(skills=list(skills))


# (a broken file, what to do about it). The message itself is whatever the real reader says about the file.
_BROKEN_FILES = [
    (lambda: "Here is your fighter:\n" + _text(),
     "Something is written before or after the fighter. Delete it so the file starts with { and ends with }."),
    (lambda: "```\n" + _text() + "\n```",
     "Your assistant wrapped the fighter in code fence lines. Delete the lines that contain three backticks."),
    (lambda: '{"format_version": 1 "game": "chess"}',
     "A comma, quote or bracket is missing or extra near the place it names. Compare with the example."),
    (lambda: _without("format_version"),
     'Add the "format_version" line exactly as it is in the example.'),
    (lambda: _text(game="chesss"),
     'The "game" is spelled wrongly or is not open yet. Use one of the games it lists.'),
    (lambda: _text(name="Q"),
     "Change the name to fit the length limit and use only the characters it allows."),
    (lambda: _text(skills=[]),
     "A fighter needs at least one skill. Add one. If there are too many, remove some."),
    (lambda: _skills({"rule": "capture_valu", "weight": 5}),
     "A rule name is spelled wrongly or does not exist for this game. Use the suggestion or a name from the rule list."),
    (lambda: _skills({"rule": "safe_move", "weight": 25}),
     "The strength is outside the allowed range. Pick a number inside it."),
    (lambda: _skills({"rule": "safe_move"}),
     'Every skill needs a "weight". Add one, for example 5.'),
    (lambda: _skills({"rule": "safe_move", "weight": 3}, {"rule": "safe_move", "weight": 5}),
     "Each rule can be used once. Keep one and give it the strength you want."),
    (lambda: _skills({"rule": "capture_value", "weight": 5, "safe_only": "yes"}),
     "An option has the wrong kind of value. Use what the message asks for, such as true or false."),
    (lambda: _skills({"rule": "safe_move", "wieght": 3}),
     "A word in a skill is spelled wrongly. Fix it, or delete the line if you do not need it."),
    (lambda: " " * (conf.max_file_bytes() + 1) + "{}",
     "The file is too big to be a fighter. Check that you chose the right file."),
]


def error_rows() -> list[dict]:
    rows = []
    for make, fix in _BROKEN_FILES:
        text = make()
        try:
            parse_loadout_text(text.encode("utf-8") if text.startswith(" ") else text)
        except SkillValidationError as exc:
            rows.append({"message": exc.messages[0], "fix": fix})
    return rows
