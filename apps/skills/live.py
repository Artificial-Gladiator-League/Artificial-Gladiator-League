"""Live play: a saved fighter chooses the moves of a real game (lobby, tournament, ShiRi).

The fighter is data only. Its skills score the legal moves the platform's own rule engines give,
so a fighter can never play a move the game would not allow. ``engine.py`` is not changed: this
module builds the same adapters a skill fight uses, puts the live position into them, and asks the
same ``SkillBot`` to choose.

The same fighter version in the same position always gives the same move.
"""
from __future__ import annotations

import random
from functools import lru_cache

import chess

from apps.skills import registry
from apps.skills.engine import Decision, SkillBot
from apps.skills.games import israelis as isr_games

NO_LIMIT = 10 ** 9


class LiveError(Exception):
    """The fighter could not answer. The caller treats this like a player who failed to move."""


@lru_cache(maxsize=256)
def _bot(version_id: int, loadout_json: str) -> SkillBot:
    import json
    return SkillBot(json.loads(loadout_json))


def bot_for(version) -> SkillBot:
    """The skill bot of a saved fighter version (cached; versions never change after they are saved)."""
    import json
    return _bot(version.pk, json.dumps(version.loadout, sort_keys=True))


def _rng(version, position: str) -> random.Random:
    return random.Random(f"{version.sha256}:{position}")


def _check_game(version, game_type: str) -> None:
    if version.loadout.get("game") != game_type:
        raise LiveError(f"This fighter is for {version.loadout.get('game')}, not {game_type}.")


def choose_move(version, game_type: str, fen: str, player: str = "", *, ply: int = 0) -> str | None:
    """One move of a chess or Breakthrough game as the move string the game expects, or None if none is legal.

    ``ply`` is how many moves have been played (used for a skill's from-turn / until-turn window).
    """
    _check_game(version, game_type)
    rng = _rng(version, fen)
    if game_type == "chess":
        adapter = registry.adapter_for("chess")
        adapter.start(rng)
        adapter.board = chess.Board(fen)
        adapter.seen = {adapter._key(adapter.board): 1}
        turn = adapter.board.fullmove_number
    elif game_type == "breakthrough":
        adapter = registry.adapter_for("breakthrough")
        adapter.start(rng)
        adapter.table.current_fen = fen
        turn = ply // 2 + 1
    else:
        raise LiveError(f"choose_move does not play {game_type}.")
    step = adapter.advance(rng, NO_LIMIT)
    if not isinstance(step, Decision) or not step.cands:
        return None
    chosen, _ = bot_for(version).choose(adapter, step, turn, rng)
    return chosen.key


def play_israelis_turn(version, game_type: str, state: dict) -> list[tuple[str, dict]] | None:
    """The whole turn of the side to move in Israelis or Israelis Hold'em: the tile, every checker step, then Done.

    ``state`` is the full server-side state at the start of the turn (it is copied, never changed).
    Returns ``(action, data)`` pairs for the engine's ``make_action``, or None if the fighter cannot finish
    the turn. Hold'em fighters see only the mover's own hand: the adapter redacts the rest.
    """
    _check_game(version, game_type)
    adapter = registry.adapter_for(game_type)
    engine = adapter.engine
    s = engine.copy_state(state)
    color = s["turn"]
    rng = _rng(version, f"{game_type}:{color}:{s.get('turns')}:{s.get('points')}:{s.get('bar')}:{s.get('off')}")
    adapter.start(rng)
    adapter.state = s
    bot = bot_for(version)
    actions: list[tuple[str, dict]] = []
    turns0 = s["turns"]
    turn_no = turns0 // 2 + 1
    while not s["result"] and s["phase"] == "play" and s["turns"] == turns0:
        kind = isr_games.E.decision(s)
        if kind == isr_games.E.DECISION_DONE:
            act = ("done", {})
        else:
            obs = adapter.observe(color)
            ctx = isr_games.IsrCtx(obs, color)
            answers = isr_games.E.legal_answers(obs)
            if not answers:
                return None
            cands = ([isr_games.TileCand(ctx, a) for a in answers] if kind == isr_games.E.DECISION_TILE
                     else [isr_games.StepCand(ctx, a) for a in answers])
            chosen, _ = bot.choose(adapter, Decision(0 if color == isr_games.E.WHITE else 1, cands), turn_no, rng)
            act = engine.answer_to_action(s, chosen.key)
            if act is None:
                return None
        ok, _err, _events = engine.perform(s, color, act[0], act[1])
        if not ok:
            return None
        actions.append(act)
    return actions
