"""What a browser may be sent about a finished match. Nothing here leaks hidden information:

* fighters are described by name, kind and hash only (their skills stay private to the owner);
* moves are the public move list (Hold'em deals are replaced by markers, no tiles);
* the optional Hold'em frames come from ``replay_views`` (viewer=None, so no hands at all).
"""
from __future__ import annotations

import copy

from apps.games import israelis_engine as isr
from apps.games import israelis_holdem_engine as holdem
from apps.skills import registry
from apps.skills.engine import WIN_RULE

# Every line of text the replay writes comes from these templates (and ``registry.fired_message``).
WIN_LINE = "Turn {turn}: {name} wins the game."

# The board fields the Israelis board needs; everything else in the engine state stays on the server.
ISRAELIS_FRAME_KEYS = ("phase", "turn", "points", "bar", "off", "hands", "played", "pending", "turns", "result")


def israelis_replay(events: list[str], *, frames: bool = True) -> tuple[list[str], list[dict], list[int]]:
    """Replay an open Israelis match for the browser.

    Returns ``(moves, frames, where)``. Each run of tile deals ("d:" events) becomes one "n:<deal>" marker,
    as in Hold'em's public move list. ``frames[k]`` is the board after ``moves[k - 1]`` (``frames[0]`` is the
    start). ``where[i]`` is the position in ``moves`` of the recorded event ``i``, so a skill message that
    belongs to event ``i`` can be moved to the right row.
    """
    state = isr.new_state()
    moves: list[str] = []
    boards = [_israelis_frame(state)] if frames else []
    where: list[int] = []
    in_deal = False
    deals = 0
    for event in events:
        ok, _ = isr.apply_event(state, event)
        if not ok:
            raise ValueError(f"The recorded event {event!r} does not follow the rules.")
        if event.startswith("d:"):
            if not in_deal:
                deals += 1
                moves.append(f"n:{deals}")
                if frames:
                    boards.append(None)
            in_deal = True
            if frames:
                boards[-1] = _israelis_frame(state)      # the board when the whole deal is done
        else:
            in_deal = False
            moves.append(event)
            if frames:
                boards.append(_israelis_frame(state))
        where.append(len(moves) - 1)
    return moves, boards, where


def _israelis_frame(state: dict) -> dict:
    view = copy.deepcopy({key: state[key] for key in ISRAELIS_FRAME_KEYS})
    view["pips"] = {color: isr.pip_count(state, color) for color in isr.COLORS}
    if view["phase"] == "selection" and not view["result"]:
        view["phase"] = "play"      # the next deal is shown as its own marker, not as a half-dealt board
    return view


def build_messages(game: str, names: list[str], decisions: list[dict], visible: list[bool] | None = None,
                   where: list[int] | None = None) -> list[dict]:
    """One line per move a skill decided. A side whose skills are private only gets its winning line.
    ``where`` maps a recorded event number to its row in the move list (see ``israelis_replay``)."""
    cards = registry.catalog(game)
    out = []
    for d in decisions:
        fired = d.get("fired")
        if not fired:
            continue
        name = names[d["side"]]
        if fired["rule"] == WIN_RULE:
            text = WIN_LINE.format(turn=d["turn"], name=name)
        elif visible is not None and not visible[d["side"]]:
            continue
        else:
            text = registry.fired_message(d["turn"], name, fired["value"], cards[fired["rule"]].sentence)
        out.append({"ev": where[d["ev"]] if where else d["ev"], "side": d["side"], "rule": fired["rule"], "text": text})
    return out


def build_replay_payload(match, *, include_frames: bool = False, visible: list[bool] | None = None) -> dict:
    """The public replay. ``visible[i]`` False hides side i's skill messages and its hash (a hash of a
    short loadout could be used to check guesses about the skills).

    With ``include_frames`` Israelis and Hold'em also get the board after every move, because the browser
    has no rules engine for them (chess and Breakthrough boards are worked out from the moves alone).
    """
    names = [f["name"] for f in match.fighters]
    shown = visible or [True] * len(match.fighters)
    moves, where, frames = list(match.moves), None, None
    if match.game == "israelis":
        moves, frames, where = israelis_replay(moves, frames=include_frames)
    payload = {
        "id": match.pk,
        "game": match.game,
        "status": match.status,
        "fighters": [{"name": f["name"], "kind": f["kind"], "sha256": f["sha256"] if shown[i] else None}
                     for i, f in enumerate(match.fighters)],
        "result": match.result,
        "moves": moves,
        "messages": build_messages(match.game, names, match.decisions, visible, where),
        "private_sides": [i for i, ok in enumerate(shown) if not ok],
    }
    if include_frames and match.game == "israelis":
        payload["frames"] = frames
    elif include_frames and match.game == "israelis_holdem":
        _, views = holdem.replay_views(match.private_events)
        payload["frames"] = views
    return payload


# Fights saved before the ready-made fighters were removed: their skills stay readable in old replays.
PUBLIC_KINDS = ("sparring", "ready")

HOW_IT_ENDED = {
    "checkmate": "by checkmate",
    "stalemate": "by stalemate",
    "insufficient_material": "because neither side had enough pieces left to checkmate",
    "seventyfive_moves": "by the seventy-five-move rule",
    "fifty_moves": "by the fifty-move rule",
    "repetition": "because the same position kept coming back",
    "move_limit": "because the move limit was reached",
    "breakthrough": "by reaching the far side of the board",
    "elimination": "by capturing every opposing piece",
    "no_moves": "because the other side had no move to play",
    "bear_off": "by bearing off every checker",
    "no_progress": "because neither side was making progress",
    "round_cap": "because the round limit was reached",
}

WIN_DETAIL = "{name} won {how}."
WIN_DETAIL_PLAIN = "{name} won the game."
DRAW_DETAIL = "The game ended in a draw {how}."
DRAW_DETAIL_PLAIN = "The game ended in a draw."


def your_side(match, viewer=None) -> int | None:
    """The side the viewer's own fighter played.

    In a challenge that is the side owned by the viewer. In an older fight against a ready-made opponent
    it is the side that is not the ready-made one.
    """
    # A challenge whose other owner's account was erased has challenged_owner empty but keeps its pair_key.
    if getattr(match, "challenged_owner_id", None) or getattr(match, "pair_key", ""):
        from apps.skills.challenges import side_of
        return side_of(match, viewer) if viewer is not None else None
    for index, side in enumerate(match.fighters):
        if side["kind"] not in PUBLIC_KINDS:
            return index
    return None


def visible_sides(match, viewer=None) -> list[bool]:
    """Whose skills this viewer may see: their own, and the former ready-made opponents'. An opponent's
    skills stay private, including in old replays of challenges."""
    you = your_side(match, viewer)
    return [side["kind"] in PUBLIC_KINDS or i == you for i, side in enumerate(match.fighters)]


def outcome_text(match, viewer=None) -> dict:
    """The result in plain words, from the viewer's side: win, loss or draw, and how it ended."""
    return _outcome(match, your_side(match, viewer))


def _outcome(match, you: int | None) -> dict:
    result = match.result or {}
    winner = result.get("winner")
    how = HOW_IT_ENDED.get(result.get("reason"), "")
    if winner is None:
        return {"kind": "draw", "title": "Draw",
                "detail": DRAW_DETAIL.format(how=how) if how else DRAW_DETAIL_PLAIN}
    name = match.fighters[winner]["name"]
    detail = WIN_DETAIL.format(name=name, how=how) if how else WIN_DETAIL_PLAIN.format(name=name)
    if you is None:
        return {"kind": "win", "title": f"{name} wins", "detail": detail}
    kind = "win" if winner == you else "loss"
    return {"kind": kind, "title": "You win" if kind == "win" else "You lose", "detail": detail}


def skill_cards(game: str, loadout: dict) -> list[dict]:
    from apps.skills import builder
    return [{"rule": row["rule"], "text": row["text"], "strength": row["strength"]}
            for row in builder.describe_loadout(loadout)]


def fight_payload(match, viewer=None) -> dict:
    """The replay page's data: the public replay, plus the skill cards this viewer may see."""
    visible = visible_sides(match, viewer)
    return _payload(match, visible, your_side(match, viewer))


def seat_payload(match, you: int) -> dict:
    """The replay for a Quick Challenge player, who is known only by the side they play (no account).

    Only that side's skills and hash are included: ``your_side`` cannot be used here because these matches
    have no owners, and it would treat side 0 as the viewer's for everyone."""
    return _payload(match, [i == you for i in range(len(match.fighters))], you)


def _payload(match, visible: list[bool], you: int | None) -> dict:
    payload = build_replay_payload(match, visible=visible, include_frames=True)
    payload["you"] = you
    payload["outcome"] = _outcome(match, you)
    payload["cards"] = [skill_cards(match.game, f["loadout"]) if visible[i] else []
                        for i, f in enumerate(match.fighters)]
    return payload
