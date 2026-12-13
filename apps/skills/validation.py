"""Strict validation of fighter files. A fighter is data only: nothing in it is ever executed.

Every problem is reported in plain English with a way to fix it. ``validate_loadout`` returns the
normalized loadout (defaults filled in, numbers tidied) whose canonical JSON is what gets hashed.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import unicodedata

from apps.skills import conf, registry

TOP_FIELDS = ("format_version", "game", "name", "skills")
NAME_PUNCTUATION = set("-'._!?")
# Letters, digits and spaces only (plus the punctuation above): no emoji, no invisible or
# direction-changing characters, no tabs or non-breaking spaces.
ALLOWED_NAME_CATEGORIES = ("L", "N")


class SkillValidationError(Exception):
    def __init__(self, messages):
        self.messages = [messages] if isinstance(messages, str) else list(messages)
        super().__init__(" ".join(self.messages))


class GameNotEnabled(SkillValidationError):
    """The game exists in the engine but is not in SKILLS_ENABLED_GAMES."""


def _quote(value) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else f'"{value}"'
    return text if len(text) <= 40 else text[:37] + '..."'


def _suggest(word: str, options) -> str:
    close = difflib.get_close_matches(str(word), list(options), n=1, cutoff=0.6)
    return f" Did you mean '{close[0]}'?" if close else ""


# ── Reading text ────────────────────────────────────────────────────────────
def _reject_constant(name):
    raise ValueError(f"{name} is not a number")


def _no_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise KeyError(key)
        seen[key] = value
    return seen


def parse_loadout_text(text, *, validate: bool = True) -> dict:
    """Read a pasted answer or the text of an uploaded file. Raises SkillValidationError."""
    if isinstance(text, (bytes, bytearray)):
        if len(text) > conf.max_file_bytes():
            raise SkillValidationError(
                f"That is too large ({len(text) // 1024 + 1} KB). A fighter is under "
                f"{conf.max_file_bytes() // 1024} KB. Make sure you picked the fighter file.")
        try:
            text = bytes(text).decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SkillValidationError(
                "That file is not plain text. Save the fighter as a plain text file that ends in .json.") from None
    if not isinstance(text, str):
        raise SkillValidationError("Paste the fighter text, or choose a fighter file (a small text file that ends in .json).")
    if len(text.encode("utf-8")) > conf.max_file_bytes():
        raise SkillValidationError(
            f"That text is too large. A fighter is under {conf.max_file_bytes() // 1024} KB. "
            "Paste only the fighter.")
    text = text.strip().lstrip("\ufeff")
    if not text:
        raise SkillValidationError("Nothing was pasted. Paste the fighter your AI assistant wrote.")
    if "\x00" in text:
        raise SkillValidationError("The text contains unreadable characters. Copy it again as plain text.")
    if text.startswith("```") or text.endswith("```"):
        raise SkillValidationError(
            "The text has code fence lines (```). Remove them and paste only the part from { to }.")
    if not text.startswith("{") or not text.endswith("}"):
        raise SkillValidationError(
            "The text has extra words around the fighter. Paste only the part that starts with { "
            "and ends with }. If your assistant added an explanation, leave that out.")
    try:
        data = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except KeyError as exc:
        raise SkillValidationError(
            f"The field {exc} appears twice. Keep only one of them.") from None
    except json.JSONDecodeError as exc:
        hint = ""
        if any(ch in text for ch in "\u201c\u201d\u2018\u2019"):
            hint = " Your text has curly quotes. Use straight quotes (\") instead."
        raise SkillValidationError(
            f"The text is not valid. Problem near line {exc.lineno}, column {exc.colno}: {exc.msg}. "
            f"Check for a missing comma, quote or bracket.{hint}") from None
    except (RecursionError, ValueError, OverflowError):
        raise SkillValidationError(
            "The text could not be read. Check that it is a plain fighter with no unusual numbers "
            "such as NaN or Infinity.") from None
    return validate_loadout(data) if validate else data


# ── Names ───────────────────────────────────────────────────────────────────
def validate_name(name) -> str:
    if not isinstance(name, str):
        raise SkillValidationError('The name must be text, for example "Night Owl".')
    text = unicodedata.normalize("NFC", name)
    if unicodedata.normalize("NFKC", text) != text:
        raise SkillValidationError(
            "The name has unusual characters (for example ligatures or full-width letters). "
            "Type it with ordinary letters.")
    text = " ".join(text.split(" ")).strip(" ")
    marks_in_a_row = 0
    for ch in text:
        category = unicodedata.category(ch)
        if category[0] in ("M",):
            marks_in_a_row += 1
            if marks_in_a_row > 2:
                raise SkillValidationError("The name has too many accent marks in a row. Remove some.")
            continue
        marks_in_a_row = 0
        if ch == " " or ch in NAME_PUNCTUATION or category[0] in ALLOWED_NAME_CATEGORIES:
            continue
        raise SkillValidationError(
            "The name has a character that is not allowed (an emoji, tab, invisible or other special "
            "character). Use letters, numbers, spaces and - ' . _ ! ? only.")
    while "  " in text:
        text = text.replace("  ", " ")
    if not conf.NAME_MIN <= len(text) <= conf.NAME_MAX:
        raise SkillValidationError(
            f"The name must be {conf.NAME_MIN} to {conf.NAME_MAX} characters. Yours is {len(text)}.")
    if not any(unicodedata.category(c)[0] in ("L", "N") for c in text):
        raise SkillValidationError("The name needs at least one letter or number.")
    return text


# ── Numbers ─────────────────────────────────────────────────────────────────
def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite(value) -> bool:
    # math.isfinite raises OverflowError on integers too big for a float
    return isinstance(value, int) or math.isfinite(value)


def _is_whole(value) -> bool:
    return _is_number(value) and (isinstance(value, int) or (math.isfinite(value) and value == int(value)))


def _tidy_number(value: float):
    value = round(float(value), 2)
    return int(value) if value == int(value) else value


# ── The loadout ─────────────────────────────────────────────────────────────
def validate_loadout(data, *, game: str | None = None) -> dict:
    errors: list[str] = []
    if not isinstance(data, dict):
        raise SkillValidationError('A fighter must be an object that starts with { and ends with }.')

    for key in data:
        if key not in TOP_FIELDS:
            errors.append(f"Unknown field '{key}'. Allowed fields: {', '.join(TOP_FIELDS)}."
                          + _suggest(key, TOP_FIELDS))

    version = data.get("format_version")
    if "format_version" not in data:
        errors.append(f'Add "format_version": {conf.FORMAT_VERSION} to the fighter.')
    elif isinstance(version, bool) or version != conf.FORMAT_VERSION:
        errors.append(f'"format_version" must be {conf.FORMAT_VERSION}. You wrote {_quote(version)}.')

    chosen = data.get("game")
    offered = conf.enabled_games() or list(registry.GAMES)     # never suggest a game that is switched off
    if "game" not in data:
        errors.append(f'Add a "game". Choose one of: {", ".join(offered)}.')
        chosen = None
    elif chosen not in registry.GAMES:
        errors.append(f"Unknown game {_quote(chosen)}. Choose one of: {', '.join(offered)}."
                      + (_suggest(chosen, offered) if isinstance(chosen, str) else ""))
        chosen = None
    if chosen and game and chosen != game:
        errors.append(f'This fighter is for {registry.GAME_LABELS[chosen]}, but you are building a '
                      f'{registry.GAME_LABELS[game]} fighter. Change "game" to "{game}".')

    name = None
    if "name" not in data:
        errors.append('Add a "name" for the fighter, for example "Night Owl".')
    else:
        try:
            name = validate_name(data["name"])
        except SkillValidationError as exc:
            errors.extend(exc.messages)

    skills_out = []
    skills = data.get("skills")
    if "skills" not in data:
        errors.append('Add a "skills" list with 1 to 5 skills.')
    elif not isinstance(skills, list):
        errors.append('"skills" must be a list, for example [ {"rule": "...", "weight": 5} ].')
    elif not conf.MIN_SKILLS <= len(skills) <= conf.MAX_SKILLS:
        errors.append(f"Use between {conf.MIN_SKILLS} and {conf.MAX_SKILLS} skills. You have {len(skills)}."
                      + (" Add a skill." if len(skills) < conf.MIN_SKILLS else " Remove some skills."))
    elif chosen:
        cards = registry.catalog(chosen)
        seen: dict[str, int] = {}
        for index, skill in enumerate(skills, start=1):
            item = _validate_skill(index, skill, cards, seen, errors)
            if item:
                skills_out.append(item)

    if errors:
        raise SkillValidationError(errors)
    return {"format_version": conf.FORMAT_VERSION, "game": chosen, "name": name, "skills": skills_out}


def _validate_skill(index, skill, cards, seen, errors):
    label = f"Skill {index}"
    if not isinstance(skill, dict):
        errors.append(f'{label} must be an object like {{"rule": "...", "weight": 5}}.')
        return None
    rule = skill.get("rule")
    if "rule" not in skill:
        errors.append(f'{label} needs a "rule". Choose one of: {", ".join(cards)}.')
        return None
    if not isinstance(rule, str) or rule not in cards:
        errors.append(f"{label} uses an unknown rule {_quote(rule)}. Known rules: {', '.join(cards)}."
                      + (_suggest(rule, cards) if isinstance(rule, str) else ""))
        return None
    card = cards[rule]
    label = f"Skill {index} ({rule})"
    ok = True
    if rule in seen:
        errors.append(f"The rule '{rule}' appears twice (skills {seen[rule]} and {index}). "
                      "Use each rule once and change its strength instead.")
        ok = False
    seen.setdefault(rule, index)

    options = {o.key: o for o in registry.all_options(card)}
    allowed = ["rule", "weight", *options]
    for key in skill:
        if key not in allowed:
            errors.append(f"{label} has an unknown field '{key}'. Allowed fields: {', '.join(allowed)}."
                          + _suggest(key, allowed))
            ok = False

    weight = skill.get("weight")
    if "weight" not in skill:
        errors.append(f'{label} needs a "weight" (strength) from {conf.MIN_WEIGHT} to {conf.MAX_WEIGHT}. Try 5.')
        ok = False
    elif not _is_number(weight) or not _is_finite(weight) or not conf.MIN_WEIGHT <= weight <= conf.MAX_WEIGHT:
        errors.append(f"Strength (weight) of {label} must be a number between {conf.MIN_WEIGHT} and "
                      f"{conf.MAX_WEIGHT}. You wrote {_quote(weight)}. Try 5.")
        ok = False

    values = {}
    for key, option in options.items():
        if key not in skill:
            if option.default is not None:
                values[key] = option.default
            continue
        value = skill[key]
        if option.kind == "bool":
            if not isinstance(value, bool):
                errors.append(f'{label}: "{key}" must be true or false. You wrote {_quote(value)}.')
                ok = False
                continue
        else:
            if value is None and option.default is None:
                continue
            if not _is_whole(value) or not option.minimum <= value <= option.maximum:
                errors.append(f'{label}: "{key}" must be a whole number from {option.minimum} to '
                              f"{option.maximum}. You wrote {_quote(value)}.")
                ok = False
                continue
            value = int(value)
        values[key] = value
    if ok and values.get("from_turn") and values.get("until_turn") and values["from_turn"] > values["until_turn"]:
        errors.append(f'{label}: "from_turn" ({values["from_turn"]}) is after "until_turn" '
                      f'({values["until_turn"]}). Swap them.')
        ok = False
    if not ok:
        return None
    return {"rule": rule, "weight": _tidy_number(weight), **values}


# ── Canonical form and hash ─────────────────────────────────────────────────
def canonical_json(loadout: dict) -> str:
    """The normalized loadout as one fixed string: the same fighter always gives the same text."""
    return json.dumps(loadout, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def loadout_sha256(loadout: dict) -> str:
    return hashlib.sha256(canonical_json(loadout).encode("ascii")).hexdigest()
