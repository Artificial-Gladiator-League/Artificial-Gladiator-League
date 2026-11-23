"""
israelis_mcvs.py — example Israelis model using the load()/get_move() contract.

This is a minimal, WORKING example. It doesn't play strong Israelis — it just
demonstrates the two functions the platform calls, the position format and how
to read your own data files. Replace the body of load()/get_move() with your
real model.

Contract
--------
  state  = load(ctx)                     # called ONCE when your model is loaded.
  answer = get_move(state, fen, player)  # called once per decision you're asked for.

Israelis is backgammon played with a double-six domino set. The platform deals
the tiles at random (14 each), so your model is never asked to draft tiles.
On your turn it is asked several times:

  decision "tile" → return a tile from your hand, e.g. "35" for (3,5)
  decision "move" → return ONE checker move "from/to", e.g. "13/10",
                    "bar/22" (enter from the bar) or "6/off" (bear off)
  decision "done" → return "done" (the platform presses Done for you
                    automatically once the tile's moves are used up)

``fen`` is "israelis <w|b> <json>". The JSON holds the whole position:
``points`` (index 1..24; positive = White checkers, negative = Black;
White moves 24 → 1, Black moves 1 → 24), ``bar``, ``off``, ``hands``,
``played``, ``pending`` (the tile being played and its moves left),
``decision`` and ``legal`` — the list of every legal answer right now.
Always return one of the strings in ``legal``.

``ctx.model_dir`` and ``ctx.data_dir`` are real, read-only folders (Path
objects). ``ctx.data_dir`` is only set if your data repo was mounted.
"""
from __future__ import annotations

import json
import random


def load(ctx):
    """Called once. Load your weights / tables / etc. here.

    Return whatever you want — it's passed back to you as `state` on every
    get_move() call.
    """
    state = {"table": None}
    if ctx.data_dir is not None:
        table_path = ctx.data_dir / "israelis_table.json"
        if table_path.exists():
            state["table"] = json.loads(table_path.read_text(encoding="utf-8"))
    return state


def get_move(state, fen: str, player: str) -> str:
    """Return one legal answer for the current decision of *fen*.

    *player* is "w" or "b" — whoever is to move (also in the position).
    """
    position = json.loads(fen.split(" ", 2)[2])
    legal = position.get("legal") or []
    if position.get("decision") == "done":
        return "done"
    if not legal:
        return ""

    if position.get("decision") == "move":
        # Bear off whenever possible (a tiny example of using the position).
        offs = [m for m in legal if m.endswith("/off")]
        if offs:
            return offs[0]

    # Replace this with your real model's choice.
    return random.choice(legal)
