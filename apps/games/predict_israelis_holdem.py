# ──────────────────────────────────────────────────────────────────────────────
# apps/games/predict_israelis_holdem.py
#
# Israelis Hold'em prediction — runs the user's model in the Docker sandbox.
#
# A model answers ONE decision per call (see israelis_holdem_engine.model_position):
#   "tile" → a tile from its own hand, "move" → one checker move, "done" → "done".
# The deal is made by the server at random and is never a model decision; the
# platform presses Done automatically once the tile's moves are used up
# (``play_turn``).
#
# HIDDEN INFORMATION: the model receives ONLY ``model_position`` = the mover's
# redacted view (own hand, opponent hand COUNT, played tiles, board) plus
# "decision" and "legal". Never the opponent's hand, the undealt tiles, the full
# state or the move list — not as an argument, a file, an environment variable
# or a log line. The position strings are therefore never logged in full.
#
# Priority order (same as predict_israelis.py):
#   1. Docker sandbox (apps.games.local_inference.get_move_local())
#   2. Random legal answer fallback — UNLESS the model's last contract check
#      failed (UserGameModel.status == FAILED), in which case ``None`` is
#      returned so the caller (apps.games.bot_runner) forfeits the game.
#
# SandboxUnavailableError (Docker daemon/image unreachable) is an
# infrastructure fault and is NOT caught here — it propagates to the caller.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
import random
import time as _time

from apps.games import israelis_holdem_engine as isr

log = logging.getLogger(__name__)

GAME_TYPE = "israelis_holdem"


def _game_model_for_repo(hf_repo_id: str):
    """Look up the owning UserGameModel for an israelis_holdem repo, or None if unregistered."""
    try:
        from apps.users.models import UserGameModel
        return UserGameModel.objects.filter(
            hf_model_repo_id=hf_repo_id, game_type=GAME_TYPE,
        ).first()
    except Exception:
        log.exception("[ISH] Failed to look up UGM for repo=%s", hf_repo_id)
        return None


def get_move(
    fen: str,
    player: str,
    hf_repo_id: str | None = None,
    hf_token: str | None = None,
) -> tuple[str | None, float]:
    """Return ``(answer, latency_seconds)`` for one decision of a Hold'em position.

    *fen* is an ``israelis_holdem_engine.model_position`` string (already redacted);
    *player* is ``'w'`` or ``'b'``. Falls back to a random legal answer if the sandbox ran
    but returned nothing valid — unless the model's last contract check failed (then
    ``None``: the caller forfeits).
    """
    _t0 = _time.monotonic()
    try:
        legal = isr.loads(fen).get("legal") or []
    except (ValueError, TypeError):
        legal = []
    if not legal:
        log.error("[ISH] No legal answers in the position (len=%d)", len(fen or ""))
        return None, _time.monotonic() - _t0

    log.info("[ISH] get_move: player=%s repo=%s legal=%d", player, hf_repo_id, len(legal))

    game_model = None
    if hf_repo_id:
        from apps.games.local_inference import get_move_local

        game_model = _game_model_for_repo(hf_repo_id)
        user_id = game_model.user_id if game_model is not None else None
        if user_id is not None:
            answer = get_move_local(user_id, GAME_TYPE, fen, player, repo_id=hf_repo_id)
            if answer and isr.is_legal_answer(fen, answer):
                latency = _time.monotonic() - _t0
                log.info("[ISH] Sandbox answer: %s (%.2fs) repo=%s", answer, latency, hf_repo_id)
                return answer.strip(), latency
            if answer:
                log.warning("[ISH] Sandbox returned illegal answer %r repo=%s", answer, hf_repo_id)
        else:
            log.warning("[ISH] No UserGameModel registered for repo=%s", hf_repo_id)

    if game_model is not None and game_model.status == game_model.ContractStatus.FAILED:
        log.warning("[ISH] Model status=FAILED for repo=%s — refusing random fallback, forfeiting", hf_repo_id)
        return None, _time.monotonic() - _t0

    answer = random.choice(legal)
    log.warning("[ISH] Random fallback answer: %s repo=%s", answer, hf_repo_id)
    return answer, _time.monotonic() - _t0


def play_turn(state: dict, hf_repo_id: str, ask=None) -> tuple[list[tuple[str, dict]] | None, float]:
    """Drive one whole turn of the side to move: tile, then every checker move, then Done.

    *state* is the full server-side state (it never leaves this function); only
    ``model_position`` (the mover's redacted view) is passed to the model. Works on a private
    copy. Returns ``(actions, elapsed)`` where *actions* are ``(action, data)`` pairs for
    ``israelis_holdem_engine.make_action`` — Done is pressed automatically — or
    ``(None, elapsed)`` if the model failed to answer (the caller forfeits).
    A turn that ends the game (bear-off win, zero-progress round) has no Done; a turn whose
    remaining steps are blocked ends by itself, also without Done.
    The deal is never driven here: the server deals (``perform`` deals the next round at once,
    so the copy's re-deal is discarded and the real game deals its own).
    *ask* replaces ``get_move`` (``ask(fen, player, repo) -> (answer, latency)``).
    """
    ask = ask or get_move
    t0 = _time.monotonic()
    s = isr.copy_state(state)
    color = s["turn"]
    actions: list[tuple[str, dict]] = []
    turns0 = s["turns"]  # the next deal is made at once, so the same side may be on move again
    while not s["result"] and s["phase"] == "play" and s["turns"] == turns0:
        d = isr.decision(s)
        if d == isr.DECISION_DONE:
            act = ("done", {})  # the platform presses Done for the model
        else:
            answer, _ = ask(isr.model_position(s, color), color, hf_repo_id)
            act = isr.answer_to_action(s, answer) if answer else None
            if act is None:
                return None, _time.monotonic() - t0
        ok, err, _ = isr.perform(s, color, act[0], act[1])
        if not ok:
            log.warning("[ISH] Turn action %r rejected: %s", act, err)
            return None, _time.monotonic() - t0
        actions.append(act)
    return actions, _time.monotonic() - t0
