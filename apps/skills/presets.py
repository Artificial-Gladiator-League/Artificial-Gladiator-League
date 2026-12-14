"""The beginner sparring bot and the ready-made fighters, written as ordinary loadouts.

They go through the same validation as a user's fighter. ShiRi stays the harder challenge.
"""
from __future__ import annotations

from apps.skills import conf
from apps.skills.validation import validate_loadout


def _s(rule, weight, **options):
    return {"rule": rule, "weight": weight, **options}


_SPARRING = {
    "chess": ("Sparring Partner", [
        _s("capture_value", 3, safe_only=True), _s("develop_pieces", 2, until_turn=10),
        _s("push_pawn", 1), _s("give_check", 1)]),
    "breakthrough": ("Sparring Partner", [
        _s("keep_wall", 5), _s("advance", 5), _s("capture", 3)]),
    "israelis": ("Sparring Partner", [
        _s("bear_off", 6), _s("hit_opponent", 4), _s("avoid_blots", 3), _s("make_points", 2)]),
    "israelis_holdem": ("Sparring Partner", [
        _s("bear_off", 6), _s("hit_opponent", 4), _s("avoid_blots", 3), _s("make_points", 2)]),
}

_READY = {
    "chess": [
        ("Berserker", [_s("capture_value", 7, safe_only=False), _s("give_check", 4),
                       _s("push_pawn", 3), _s("promote_pawn", 4)]),
        ("Fortress", [_s("capture_value", 6), _s("develop_pieces", 3, until_turn=10),
                      _s("castle", 6, until_turn=14), _s("give_check", 2), _s("push_pawn", 4)]),
        ("Squeezer", [_s("limit_opponent_moves", 5), _s("capture_value", 4), _s("give_check", 2),
                      _s("push_passed_pawn", 3), _s("trade_when_ahead", 5)]),
    ],
    "breakthrough": [
        ("Berserker", [_s("rush_runner", 6), _s("stay_protected", 2), _s("capture", 2)]),
        ("Fortress", [_s("hold_home_row", 5), _s("stay_protected", 5), _s("block_opponent", 3),
                      _s("capture", 2, safe_only=True)]),
        ("Squeezer", [_s("block_opponent", 6), _s("keep_wall", 5), _s("stay_protected", 3),
                      _s("advance", 2)]),
    ],
    "israelis": [
        ("Berserker", [_s("hit_opponent", 7), _s("play_big_tiles_first", 3),
                       _s("bear_off", 3), _s("make_points", 2)]),
        ("Fortress", [_s("avoid_blots", 6), _s("make_points", 5), _s("hit_opponent", 4),
                      _s("bear_off", 4)]),
        ("Squeezer", [_s("block_opponent", 7), _s("make_points", 5), _s("hit_opponent", 3),
                      _s("double_with_purpose", 4)]),
    ],
    "israelis_holdem": [
        ("Berserker", [_s("hit_opponent", 7), _s("risk_when_behind", 3), _s("bear_off", 3),
                       _s("make_points", 2)]),
        ("Fortress", [_s("avoid_blots", 6), _s("make_points", 5), _s("hit_opponent", 4),
                      _s("bear_off", 4), _s("spend_weak_tiles_first", 2)]),
        ("Squeezer", [_s("block_opponent", 7), _s("make_points", 4), _s("double_with_purpose", 5),
                      _s("hit_opponent", 3)]),
    ],
}


def _build(game: str, name: str, skills: list) -> dict:
    return validate_loadout({"format_version": conf.FORMAT_VERSION, "game": game, "name": name,
                             "skills": skills})


def sparring_bot(game: str) -> dict:
    name, skills = _SPARRING[game]
    return _build(game, name, skills)


def ready_fighters(game: str) -> list[dict]:
    return [_build(game, name, skills) for name, skills in _READY[game]]


SPARRING_KEY = "sparring"


def preset_names() -> set[str]:
    """Every name the site gives to its own fighters. Nobody may take one as a gladiator name."""
    return {name for name, _ in _SPARRING.values()} | {name for group in _READY.values() for name, _ in group}


def opponent_choices(game: str) -> list[tuple[str, str]]:
    """What a user can fight, as (key, label): the sparring bot first, then the ready fighters."""
    ready = [(name.lower(), name) for name, _ in _READY[game]]
    return [(SPARRING_KEY, f"{_SPARRING[game][0]} (beginner)")] + ready


def opponent(game: str, key: str) -> tuple[dict, str]:
    """The opponent's fighter and its kind ("sparring" or "ready"). Raises KeyError for an unknown key."""
    if key == SPARRING_KEY:
        return sparring_bot(game), "sparring"
    for name, skills in _READY[game]:
        if name.lower() == key:
            return _build(game, name, skills), "ready"
    raise KeyError(key)
