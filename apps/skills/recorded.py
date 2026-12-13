"""Plays the match that the home page shows. Used by the ``record_home_match`` command, never by a web request.

The saved file is read by ``apps.core.home_recording``; the core app does not import anything from here.
"""
from __future__ import annotations

from datetime import datetime, timezone

from apps.core import home_recording
from apps.skills import presets
from apps.skills.engine import play_match
from apps.skills.replay import (DRAW_DETAIL, DRAW_DETAIL_PLAIN, HOW_IT_ENDED, WIN_DETAIL, WIN_DETAIL_PLAIN,
                                build_messages, skill_cards)

GAME = home_recording.GAME


def build_recording(first: str = "Berserker", second: str = "Fortress", *, seed: str) -> dict:
    """Play one chess match between two ready-made fighters (``first`` plays White) and describe it."""
    ready = {loadout["name"]: loadout for loadout in presets.ready_fighters(GAME)}
    loadouts = [ready[first], ready[second]]
    result = play_match(GAME, loadouts, seed=seed)
    names = [loadout["name"] for loadout in loadouts]
    how = HOW_IT_ENDED.get(result.reason, "")
    if result.winner is None:
        title = "Draw"
        detail = DRAW_DETAIL.format(how=how) if how else DRAW_DETAIL_PLAIN
    else:
        title = f"{names[result.winner]} wins"
        detail = (WIN_DETAIL.format(name=names[result.winner], how=how) if how
                  else WIN_DETAIL_PLAIN.format(name=names[result.winner]))
    return {
        "format": home_recording.FORMAT,
        "game": GAME,
        "seed": str(seed),
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "fighters": [{"name": name, "kind": "ready"} for name in names],
        "moves": list(result.moves),
        "messages": build_messages(GAME, names, result.decisions),
        "private_sides": [],
        "cards": [skill_cards(GAME, loadout) for loadout in loadouts],
        "outcome": {"title": title, "detail": detail, "reason": result.reason, "winner": result.winner},
    }
