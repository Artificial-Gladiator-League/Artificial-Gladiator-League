"""SYLBOL: a COBOL-style English script that compiles into the same fighter every other tab produces.

A script is plain text, one statement per line (see ``apps/skills/skills.md`` for the language). The compiler is
pure Python and deterministic: it reads the text with fixed rules, never executes anything, and returns the
canonical loadout ``{"format_version", "game", "name", "skills": [...]}`` that ``validation.validate_loadout``
accepts. ``loadout_to_cobol`` goes the other way, so a saved fighter can be shown or edited as a script.

Every English phrase is tied to one rule card of one game in ``registry.catalog(game)``. A phrase is only valid
for the game it belongs to; a phrase from another game gets its own, clearer message.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from apps.skills import conf, registry
from apps.skills.validation import SkillValidationError, validate_loadout

MAX_ERRORS = 20

PRIORITIES = {"LOW": 2.0, "MEDIUM": 5.0, "HIGH": 8.0, "MAX": 10.0, "AVOID": -6.0}
PRIORITY_BY_WEIGHT = {weight: word for word, weight in PRIORITIES.items()}

# phase heading -> (from_turn, until_turn)
PHASES = {
    "OPENING": (1, 10),
    "MIDDLEGAME": (11, 25),
    "ENDGAME": (26, None),
    "ALL-TURNS": (None, None),
}
_PHASE_ALIASES = {"ALL TURNS": "ALL-TURNS", "ALL_TURNS": "ALL-TURNS", "ALLTURNS": "ALL-TURNS",
                  "MIDDLE GAME": "MIDDLEGAME", "MIDDLE-GAME": "MIDDLEGAME", "END GAME": "ENDGAME",
                  "END-GAME": "ENDGAME"}
_PHASE_BY_RANGE = {span: name for name, span in PHASES.items()}

# Words after the phrase that set an option. "safe" is safe_only, "margin" is "BY n", "keep" is "KEEPING n GUARDS".
SAFE, MARGIN, KEEP = "safe", "margin", "keep"
_OPTION_KEYS = {SAFE: "safe_only", MARGIN: "margin", KEEP: "keep"}


@dataclass(frozen=True)
class Phrase:
    rule: str
    text: str                       # the English phrase, upper case
    options: tuple[str, ...] = ()   # which of SAFE, MARGIN, KEEP may follow it


def _p(rule, text, *options):
    return Phrase(rule, text, options)


PHRASES: dict[str, tuple[Phrase, ...]] = {
    "chess": (
        _p("capture_value", "TAKE VALUABLE PIECES", SAFE),
        _p("safe_move", "MOVE TO SAFE SQUARES"),
        _p("give_check", "GIVE CHECK"),
        _p("control_center", "CONTROL THE CENTER"),
        _p("castle", "CASTLE"),
        _p("push_pawn", "PUSH PAWNS"),
        _p("limit_opponent_moves", "LIMIT OPPONENT MOVES"),
        _p("threaten_queen", "THREATEN ENEMY QUEEN"),
        _p("push_passed_pawn", "PUSH PASSED PAWNS"),
        _p("protect_pieces", "PROTECT PIECES"),
        _p("trade_when_ahead", "TRADE WHEN AHEAD", MARGIN),
        _p("develop_pieces", "DEVELOP KNIGHTS AND BISHOPS"),
        _p("promote_pawn", "PROMOTE PAWNS"),
    ),
    "breakthrough": (
        _p("advance", "MARCH FORWARD"),
        _p("capture", "CAPTURE ENEMY PIECES", SAFE),
        _p("stay_protected", "STAY NEXT TO FRIENDS"),
        _p("block_opponent", "BLOCK ENEMY PIECES"),
        _p("hold_home_row", "HOLD THE HOME ROW", KEEP),
        _p("rush_runner", "PUSH MOST ADVANCED PIECE"),
        _p("keep_wall", "KEEP PIECES SIDE BY SIDE"),
    ),
}
_ISRAELIS = (
    _p("hit_opponent", "HIT LONE CHECKERS"),
    _p("avoid_blots", "AVOID LEAVING LONE CHECKERS"),
    _p("make_points", "MAKE SAFE POINTS"),
    _p("run_back_checkers", "BRING BACK CHECKERS FORWARD"),
    _p("bear_off", "BEAR OFF CHECKERS"),
    _p("block_opponent", "BUILD A WALL OF POINTS"),
    _p("play_big_tiles_first", "PLAY BIG TILES FIRST"),
    _p("save_doubles", "SAVE DOUBLES"),
    _p("double_with_purpose", "SPEND DOUBLES WITH PURPOSE"),
    _p("risk_when_behind", "TAKE RISKS WHEN BEHIND"),
)
PHRASES["israelis"] = _ISRAELIS
PHRASES["israelis_holdem"] = _ISRAELIS + (_p("spend_weak_tiles_first", "SPEND WEAK TILES FIRST"),)


def phrases_for(game: str) -> tuple[Phrase, ...]:
    """Every phrase of a game. A rule card without a hand-written phrase still works: its name in capitals."""
    known = PHRASES.get(game, ())
    named = {phrase.rule for phrase in known}
    extra = tuple(Phrase(rule, rule.replace("_", " ").upper()) for rule in registry.catalog(game) if rule not in named)
    return tuple(phrase for phrase in known if phrase.rule in registry.catalog(game)) + extra


def _phrase_for_rule(game: str, rule: str) -> Phrase | None:
    return next((phrase for phrase in phrases_for(game) if phrase.rule == rule), None)


# ── Small helpers ───────────────────────────────────────────────────────────────────────────────────
def _squash(text: str) -> str:
    return " ".join(text.split())


def _num(value: float):
    return int(value) if value == int(value) else value


def _label(game: str) -> str:
    return registry.GAME_LABELS.get(game, game)


def _suggest(text: str, options) -> str:
    close = difflib.get_close_matches(text, list(options), n=1, cutoff=0.6)
    return f' Did you mean "{close[0]}"?' if close else ""


def _read_game(word: str) -> str | None:
    key = re.sub(r"[\s\-]+", "_", word.strip().lower().replace("'", ""))
    return key if key in registry.GAMES else None


def _game_word(game: str) -> str:
    return game.upper()


class _Errors:
    def __init__(self):
        self.items: list[str] = []

    def add(self, number: int, message: str) -> None:
        if len(self.items) < MAX_ERRORS:
            self.items.append(f"Line {number}: {message}")


# ── Reading a statement ─────────────────────────────────────────────────────────────────────────────
_WITH = r"^(?P<body>.+?)\s+WITH\s+(?:(?P<word>[A-Z]+)\s+PRIORITY|WEIGHT\s+(?P<number>\S+))$"
_NUMBER = r"^[+-]?\d+(?:\.\d+)?$"


def _read_priority(match, errors: _Errors, number: int):
    """The weight of a statement, or None after reporting what is wrong."""
    word, text = match.group("word"), match.group("number")
    if word is not None:
        if word in PRIORITIES:
            return PRIORITIES[word]
        errors.add(number, f'"{word} PRIORITY" is not a priority. Use LOW, MEDIUM, HIGH, MAX or AVOID, '
                           "or WITH WEIGHT followed by a number." + _suggest(word, PRIORITIES))
        return None
    if not re.match(_NUMBER, text):
        errors.add(number, f'"{text}" is not a number. Write WITH WEIGHT followed by a number such as 6 or -3.5.')
        return None
    weight = float(text)
    if not conf.MIN_WEIGHT <= weight <= conf.MAX_WEIGHT:
        errors.add(number, f"A weight must be from {conf.MIN_WEIGHT} to {conf.MAX_WEIGHT}. You wrote {text}.")
        return None
    return weight


def _match_phrase(game: str, body: str):
    """The longest phrase of ``game`` that starts ``body``, with the words left over."""
    best = None
    for phrase in phrases_for(game):
        if body == phrase.text or body.startswith(phrase.text + " "):
            if best is None or len(phrase.text) > len(best.text):
                best = phrase
    return best, (body[len(best.text):].strip() if best else "")


def _read_options(game: str, phrase: Phrase, rest: str, errors: _Errors, number: int):
    """The option values written after a phrase. Returns a dict, or None after reporting a problem."""
    card = registry.catalog(game)[phrase.rule]
    limits = {o.key: o for o in registry.all_options(card)}
    values: dict = {}
    words = rest.split()
    allowed = {SAFE: "SAFELY or UNSAFELY", MARGIN: "BY followed by a number", KEEP: "KEEPING followed by a number and GUARDS"}
    ok = True

    def whole(word, key):
        option = limits.get(key)
        if not word.isdigit() or not option or not option.minimum <= int(word) <= option.maximum:
            errors.add(number, f'"{phrase.text}" needs a whole number from {option.minimum} to {option.maximum} '
                               f'here. You wrote "{word}".')
            return None
        return int(word)

    index = 0
    while index < len(words):
        word = words[index]
        if word in ("SAFELY", "UNSAFELY") and SAFE in phrase.options:
            key = _OPTION_KEYS[SAFE]
            if key in values:
                errors.add(number, "SAFELY or UNSAFELY is written twice. Keep only one.")
                ok = False
            values[key] = word == "SAFELY"
            index += 1
        elif word == "BY" and MARGIN in phrase.options:
            value = whole(words[index + 1] if index + 1 < len(words) else "", _OPTION_KEYS[MARGIN])
            ok = ok and value is not None
            values[_OPTION_KEYS[MARGIN]] = value
            index += 2
        elif word == "KEEPING" and KEEP in phrase.options:
            value = whole(words[index + 1] if index + 1 < len(words) else "", _OPTION_KEYS[KEEP])
            ok = ok and value is not None
            values[_OPTION_KEYS[KEEP]] = value
            index += 2
            if index < len(words) and words[index] in ("GUARDS", "GUARD"):
                index += 1
        else:
            hint = (f"After {phrase.text} you can add {' or '.join(allowed[o] for o in phrase.options)}."
                    if phrase.options else f"{phrase.text} takes no extra words.")
            errors.add(number, f'I do not understand "{" ".join(words[index:])}". {hint}')
            return None
    return values if ok else None


# ── Reading a heading ───────────────────────────────────────────────────────────────────────────────
_RANGE = r"^(?:FROM TURN (?P<a>\d+))?\s*(?:UNTIL TURN (?P<b>\d+))?$"


def _read_heading(line: str, errors: _Errors, number: int):
    """(from_turn, until_turn) for a phase heading, or None after reporting a problem."""
    if not line.endswith(":"):
        errors.add(number, 'End a phase heading with a colon, for example "IN OPENING:".')
        return None
    text = line[:-1].strip()
    if text.startswith("IN "):
        name = text[3:].strip()
        name = _PHASE_ALIASES.get(name, name)
        if name in PHASES:
            return PHASES[name]
        errors.add(number, f'"{name}" is not a phase. Use IN OPENING, IN MIDDLEGAME, IN ENDGAME, IN ALL-TURNS, '
                           "or FROM TURN n UNTIL TURN m." + _suggest(name, PHASES))
        return None
    match = re.match(_RANGE, text)
    if not match or not (match.group("a") or match.group("b")):
        errors.add(number, f'I do not understand the heading "{text}". Write FROM TURN n UNTIL TURN m:, '
                           "FROM TURN n: or UNTIL TURN m:.")
        return None
    low = int(match.group("a")) if match.group("a") else None
    high = int(match.group("b")) if match.group("b") else None
    for value in (low, high):
        if value is not None and not 1 <= value <= conf.MAX_TURN:
            errors.add(number, f"A turn must be from 1 to {conf.MAX_TURN}. You wrote {value}.")
            return None
    if low and high and low > high:
        errors.add(number, f"The first turn ({low}) is after the last turn ({high}). Swap them.")
        return None
    return low, high


# ── The compiler ────────────────────────────────────────────────────────────────────────────────────
_NAME_LINE = r'^FIGHTER-NAME\s*\.\s*"(?P<name>.*)"\s*\.?\s*$'
_DIVISIONS = ("IDENTIFICATION DIVISION", "STRATEGY DIVISION")


def parse_cobol_script(text: str, *, game: str | None = None, validate: bool = True) -> dict:
    """Compile a SYLBOL script into a loadout. Raises SkillValidationError with line-numbered messages.

    ``game`` is the game the person is building for: a script for another game is refused. With
    ``validate=False`` the name may be left out (the caller fills in the gladiator name) and the loadout is not
    passed through ``validate_loadout``; the caller must do that itself.
    """
    if not isinstance(text, str):
        raise SkillValidationError("Write the fighter as text.")
    if len(text.encode("utf-8")) > conf.max_file_bytes():
        raise SkillValidationError(
            f"That script is too large. A fighter is under {conf.max_file_bytes() // 1024} KB. Write only the fighter.")
    if "\x00" in text:
        raise SkillValidationError("The script contains unreadable characters. Copy it again as plain text.")
    if game is not None and game not in registry.GAMES:
        raise SkillValidationError(f"Unknown game {game!r}.")

    errors = _Errors()
    name = None
    script_game = None
    section = "start"                 # start -> identification -> strategy
    strategy_line = 0
    span = None                       # the current phase block, or None before the first heading
    span_broken = False
    skills: list[dict] = []
    used: dict[str, int] = {}
    seen_any = False

    for number, raw in enumerate(text.lstrip("\ufeff").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("*") or stripped.startswith("```"):
            continue                  # blank lines, COBOL "*" comment lines and code fences from a chat answer
        seen_any = True
        line = _squash(stripped).upper()
        bare = line.rstrip(".")

        if bare in _DIVISIONS:
            if bare == "IDENTIFICATION DIVISION":
                if section != "start":
                    errors.add(number, "IDENTIFICATION DIVISION comes first and only once.")
                section = "identification"
            else:
                if section == "start":
                    errors.add(number, "Start with IDENTIFICATION DIVISION. (the name and the game).")
                section = "strategy"
                strategy_line = number
                if script_game is None and game is None:
                    errors.add(number, "Say which game this is for. Add GAME-TYPE. followed by CHESS, BREAKTHROUGH, "
                                       "ISRAELIS or ISRAELIS_HOLDEM to the IDENTIFICATION DIVISION.")
            continue

        if section == "start":
            errors.add(number, 'A script starts with "IDENTIFICATION DIVISION."')
            section = "identification"      # report this once, then read on
            continue

        if section == "identification":
            named = re.match(_NAME_LINE, stripped, re.I)
            if named:
                if name is not None:
                    errors.add(number, "FIGHTER-NAME appears twice. Keep only one.")
                name = named.group("name")
            elif line.startswith("GAME-TYPE"):
                word = line[len("GAME-TYPE"):].lstrip(" .").rstrip(".").strip()
                found = _read_game(word)
                if found is None:
                    errors.add(number, f'"{word.title()}" is not a game. Use one of: '
                                       + ", ".join(_game_word(g) for g in registry.GAMES) + "."
                               + _suggest(word.lower(), registry.GAMES))
                elif script_game is not None:
                    errors.add(number, "GAME-TYPE appears twice. Keep only one.")
                else:
                    script_game = found
                    if game is not None and found != game:
                        errors.add(number, f"This script is for {_label(found)}, but you are building a "
                                           f"{_label(game)} fighter. Change GAME-TYPE to {_game_word(game)}.")
            else:
                errors.add(number, 'In the IDENTIFICATION DIVISION write FIGHTER-NAME. "Your name". and '
                                   "GAME-TYPE. CHESS. (or another game). If STRATEGY DIVISION. is next, add that line.")
            continue

        # ── STRATEGY DIVISION ──
        active = script_game or game
        if line.startswith(("IN ", "FROM TURN", "UNTIL TURN")) and (line.endswith(":") or not line.endswith(".")):
            heading = _read_heading(line, errors, number)
            span, span_broken = heading, heading is None
            continue
        if span is None and not span_broken:
            errors.add(number, 'Put every skill under a phase heading such as "IN ALL-TURNS:".')
            span_broken = True
            continue
        if span_broken or active is None:
            continue
        if not line.endswith("."):
            errors.add(number, "End every statement with a period.")
            continue
        _read_statement(line[:-1].rstrip(), active, span, number, skills, used, errors)

    if not seen_any:
        raise SkillValidationError("Nothing was written. Start with IDENTIFICATION DIVISION.")
    if section == "strategy" and not skills and not errors.items:
        errors.add(strategy_line, "The strategy has no skills. Add a statement such as "
                                  "CASTLE WITH HIGH PRIORITY. under a phase heading.")
    if section != "strategy" and not errors.items:
        errors.add(max(1, len(text.splitlines())), "The script has no STRATEGY DIVISION. Add it after the "
                                                   "IDENTIFICATION DIVISION.")
    if name is None and validate and not errors.items:
        errors.add(1, 'Add FIGHTER-NAME. "Your name". to the IDENTIFICATION DIVISION.')
    if errors.items:
        raise SkillValidationError(errors.items)

    loadout = {"format_version": conf.FORMAT_VERSION, "game": script_game or game, "name": name, "skills": skills}
    if name is None:
        del loadout["name"]
    return validate_loadout(loadout, game=game) if validate else loadout


def _read_statement(line, game, span, number, skills, used, errors) -> None:
    matched = re.match(_WITH, line)
    if not matched:
        if "WITH" not in line.split():
            errors.add(number, 'Finish the statement with WITH <LOW|MEDIUM|HIGH|MAX|AVOID> PRIORITY. '
                               "or WITH WEIGHT <number>.")
        else:
            errors.add(number, "After WITH write a priority (LOW, MEDIUM, HIGH, MAX or AVOID) followed by PRIORITY, "
                               "or WEIGHT followed by a number.")
        return
    weight = _read_priority(matched, errors, number)
    body = matched.group("body")
    phrase, rest = _match_phrase(game, body)
    if phrase is None:
        errors.add(number, _unknown_phrase(game, body))
        return
    values = _read_options(game, phrase, rest, errors, number)
    if values is None or weight is None:
        return
    if phrase.rule in used:
        errors.add(number, f"{phrase.text} was already used on line {used[phrase.rule]}. Use each skill once "
                           "and give it one priority.")
        return
    used[phrase.rule] = number
    if len(skills) >= conf.MAX_SKILLS:
        errors.add(number, f"A fighter has at most {conf.MAX_SKILLS} skills. Remove a statement.")
        return
    skill = {"rule": phrase.rule, "weight": _num(weight), **values}
    low, high = span
    if low is not None:
        skill["from_turn"] = low
    if high is not None:
        skill["until_turn"] = high
    skills.append(skill)


def _unknown_phrase(game: str, body: str) -> str:
    texts = [phrase.text for phrase in phrases_for(game)]
    for other in registry.GAMES:
        if other == game:
            continue
        for phrase in phrases_for(other):
            if (body == phrase.text or body.startswith(phrase.text + " ")) and phrase.text not in texts:
                return (f'"{phrase.text}" is a {_label(other)} skill, not a {_label(game)} skill. '
                        f"Choose one of the {_label(game)} skills in the vocabulary list.")
    return (f'"{body}" is not a {_label(game)} skill.' + _suggest(body, texts)
            + " Check the spelling against the vocabulary list.")


# ── Fighter -> script ───────────────────────────────────────────────────────────────────────────────
def _weight_words(weight) -> str:
    named = PRIORITY_BY_WEIGHT.get(float(weight))
    return f"WITH {named} PRIORITY" if named else f"WITH WEIGHT {_num(round(float(weight), 2))}"


def _statement(game: str, skill: dict) -> str:
    phrase = _phrase_for_rule(game, skill["rule"])
    words = [phrase.text if phrase else skill["rule"].replace("_", " ").upper()]
    if phrase:
        if SAFE in phrase.options and "safe_only" in skill:
            words.append("SAFELY" if skill["safe_only"] else "UNSAFELY")
        if MARGIN in phrase.options and skill.get("margin") is not None:
            words.append(f"BY {skill['margin']}")
        if KEEP in phrase.options and skill.get("keep") is not None:
            words.append(f"KEEPING {skill['keep']} GUARDS")
    words.append(_weight_words(skill["weight"]))
    return " ".join(words) + "."


def _heading(span) -> str:
    if span in _PHASE_BY_RANGE:
        return f"IN {_PHASE_BY_RANGE[span]}:"
    low, high = span
    parts = ([f"FROM TURN {low}"] if low else []) + ([f"UNTIL TURN {high}"] if high else [])
    return " ".join(parts) + ":"


def loadout_to_cobol(loadout: dict) -> str:
    """The SYLBOL script of a fighter: the text ``parse_cobol_script`` reads back as the same fighter."""
    game = loadout["game"]
    blocks: dict[tuple, list[str]] = {}
    for skill in loadout["skills"]:
        span = (skill.get("from_turn"), skill.get("until_turn"))
        blocks.setdefault(span, []).append(_statement(game, skill))
    order = [span for span in PHASES.values() if span in blocks]
    order += sorted((s for s in blocks if s not in PHASES.values()), key=lambda s: (s[0] or 0, s[1] or conf.MAX_TURN + 1))
    lines = ["IDENTIFICATION DIVISION.", f'    FIGHTER-NAME. "{loadout.get("name", "")}".',
             f"    GAME-TYPE. {_game_word(game)}.", "", "STRATEGY DIVISION."]
    for span in order:
        lines += ["", _heading(span)] + [f"    {statement}" for statement in blocks[span]]
    return "\n".join(lines) + "\n"


# ── Starter script ──────────────────────────────────────────────────────────────────────────────────
_STARTERS = {
    "chess": [("develop_pieces", 8, 1, 10), ("control_center", 5, 1, 10), ("capture_value", 10, None, None),
              ("protect_pieces", 5, None, None), ("push_passed_pawn", 8, 26, None)],
    "breakthrough": [("advance", 5, None, None), ("stay_protected", 8, None, None),
                     ("capture", 8, None, None), ("keep_wall", 2, None, None)],
    "israelis": [("hit_opponent", 8, None, None), ("avoid_blots", 5, None, None),
                 ("make_points", 5, None, None), ("bear_off", 8, None, None)],
}
_STARTERS["israelis_holdem"] = _STARTERS["israelis"]


def starter_script(game: str, name: str = "") -> str:
    """A small working script for the "COBOL Code" tab, named for the person's gladiator."""
    skills = []
    for rule, weight, low, high in _STARTERS[game]:
        skill = {"rule": rule, "weight": weight}
        if low:
            skill["from_turn"] = low
        if high:
            skill["until_turn"] = high
        skills.append(skill)
    return loadout_to_cobol({"game": game, "name": name or "My Gladiator", "skills": skills})


def vocabulary(game: str) -> list[dict]:
    """The phrases of a game for the reference list: phrase, what it does, and the words that may follow."""
    sentences = {card.name: card for card in registry.catalog(game).values()}
    extras = {SAFE: "SAFELY or UNSAFELY", MARGIN: "BY <n>", KEEP: "KEEPING <n> GUARDS"}
    return [{"phrase": phrase.text, "sentence": sentences[phrase.rule].sentence,
             "options": [extras[o] for o in phrase.options]} for phrase in phrases_for(game)]
