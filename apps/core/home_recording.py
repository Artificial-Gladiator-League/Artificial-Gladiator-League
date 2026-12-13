"""The recorded match shown on the home page.

The match is played once by the skills engine (``python manage.py record_home_match``) and saved as a data
file next to this module. The home page only reads that file: it never plays a match while a page loads.
If the file is missing or is not what we expect, ``load`` returns None and the home page shows its older
board instead.

This module only reads and writes data. Only ready-made fighters can be recorded, so the file never holds
a user's private skills.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

RECORDING_PATH = Path(__file__).resolve().parent / "data" / "home_match.json"
GAME = "chess"
FORMAT = 1
# Fighters whose skills anyone may read (the ready-made ones).
PUBLIC_KINDS = ("sparring", "ready")


def save(recording: dict, path=None) -> Path:
    path = Path(path or RECORDING_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(recording, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _usable(data) -> bool:
    """A cheap shape check, so a damaged file cannot break the home page."""
    try:
        fighters = data["fighters"]
        return (data["format"] == FORMAT and data["game"] == GAME and len(fighters) == 2
                and all(f["kind"] in PUBLIC_KINDS for f in fighters)
                and data["private_sides"] == []
                and isinstance(data["moves"], list) and data["moves"]
                and all(isinstance(m, str) for m in data["moves"])
                and isinstance(data["messages"], list) and len(data["cards"]) == 2
                and bool(data["outcome"]["title"]))
    except (KeyError, TypeError):
        return False


def _with_hands(data: dict) -> dict:
    """Add what the page lists under the board: each fighter, its colour and its skill cards."""
    data["hands"] = [{"side": i, "name": f["name"], "color": ("White", "Black")[i], "cards": data["cards"][i]}
                     for i, f in enumerate(data["fighters"])]
    return data


def load(path=None) -> dict | None:
    """The saved recording, or None when it is missing or not usable. Reads a small file, plays nothing."""
    path = Path(path or RECORDING_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log.warning("The home page recording %s could not be read.", path)
        return None
    if not _usable(data):
        log.warning("The home page recording %s is not usable.", path)
        return None
    return _with_hands(data)
