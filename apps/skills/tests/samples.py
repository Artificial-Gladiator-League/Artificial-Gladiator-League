"""Plain loadouts for tests that need two fighters. They are test data only; the site ships no fighters of its own."""
from __future__ import annotations

from apps.skills import conf
from apps.skills.validation import validate_loadout


def _s(rule, weight, **options):
    return {"rule": rule, "weight": weight, **options}


_OPPONENT = {
    "chess": [_s("capture_value", 3, safe_only=True), _s("develop_pieces", 2, until_turn=10),
              _s("push_pawn", 1), _s("give_check", 1)],
    "breakthrough": [_s("keep_wall", 5), _s("advance", 5), _s("capture", 3)],
    "israelis": [_s("bear_off", 6), _s("hit_opponent", 4), _s("avoid_blots", 3), _s("make_points", 2)],
    "israelis_holdem": [_s("bear_off", 6), _s("hit_opponent", 4), _s("avoid_blots", 3), _s("make_points", 2)],
}

_FIGHTERS = {
    "chess": [
        ("Test Attacker", [_s("capture_value", 7, safe_only=False), _s("give_check", 4),
                           _s("push_pawn", 3), _s("promote_pawn", 4)]),
        ("Test Defender", [_s("capture_value", 6), _s("develop_pieces", 3, until_turn=10),
                           _s("castle", 6, until_turn=14), _s("give_check", 2), _s("push_pawn", 4)]),
        ("Test Controller", [_s("limit_opponent_moves", 5), _s("capture_value", 4), _s("give_check", 2),
                             _s("push_passed_pawn", 3), _s("trade_when_ahead", 5)]),
    ],
    "breakthrough": [
        ("Test Attacker", [_s("rush_runner", 6), _s("stay_protected", 2), _s("capture", 2)]),
        ("Test Defender", [_s("hold_home_row", 5), _s("stay_protected", 5), _s("block_opponent", 3),
                           _s("capture", 2, safe_only=True)]),
        ("Test Controller", [_s("block_opponent", 6), _s("keep_wall", 5), _s("stay_protected", 3),
                             _s("advance", 2)]),
    ],
    "israelis": [
        ("Test Attacker", [_s("hit_opponent", 7), _s("play_big_tiles_first", 3),
                           _s("bear_off", 3), _s("make_points", 2)]),
        ("Test Defender", [_s("avoid_blots", 6), _s("make_points", 5), _s("hit_opponent", 4),
                           _s("bear_off", 4)]),
        ("Test Controller", [_s("block_opponent", 7), _s("make_points", 5), _s("hit_opponent", 3),
                             _s("double_with_purpose", 4)]),
    ],
    "israelis_holdem": [
        ("Test Attacker", [_s("hit_opponent", 7), _s("risk_when_behind", 3), _s("bear_off", 3),
                           _s("make_points", 2)]),
        ("Test Defender", [_s("avoid_blots", 6), _s("make_points", 5), _s("hit_opponent", 4),
                           _s("bear_off", 4), _s("spend_weak_tiles_first", 2)]),
        ("Test Controller", [_s("block_opponent", 7), _s("make_points", 4), _s("double_with_purpose", 5),
                             _s("hit_opponent", 3)]),
    ],
}


def _build(game: str, name: str, skills: list) -> dict:
    return validate_loadout({"format_version": conf.FORMAT_VERSION, "game": game, "name": name, "skills": skills})


def opponent(game: str) -> dict:
    """A simple, beatable fighter."""
    return _build(game, "Test Opponent", _OPPONENT[game])


def fighters(game: str) -> list[dict]:
    """Three fighters with different skill sets."""
    return [_build(game, name, skills) for name, skills in _FIGHTERS[game]]
