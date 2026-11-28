# ──────────────────────────────────────────────────────────────────────────────
# apps/games/predict_israelis.py
#
# Israelis prediction — runs the user's model in the Docker sandbox.
#
# A model answers ONE decision per call (see israelis_engine.model_position):
#   "tile" → a tile from its hand, "move" → one checker move, "done" → "done".
# The draft is dealt by the server at random, so it is never asked; and the
# platform presses Done automatically once the tile's moves are used up, so
# games without a human never stall (``play_turn``).
#
# Priority order (same as predict_breakthrough.py):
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

from apps.games import israelis_engine as isr

log = logging.getLogger(__name__)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Repo → UserGameModel resolution
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _game_model_for_repo(hf_repo_id: str):
    """Look up the owning UserGameModel for an israelis repo, or None if unregistered."""
    try:
        from apps.users.models import UserGameModel
        return UserGameModel.objects.filter(
            hf_model_repo_id=hf_repo_id, game_type="israelis",
        ).first()
    except Exception:
        log.exception("[ISR] Failed to look up UGM for repo=%s", hf_repo_id)
        return None


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Public API
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def get_move(
    fen: str,
    player: str,
    hf_repo_id: str | None = None,
    hf_token: str | None = None,
) -> tuple[str | None, float]:
    """Return ``(answer, latency_seconds)`` for one decision of an Israelis position.

    *fen* is an ``israelis_engine.model_position`` string; *player* is ``'w'`` or ``'b'``.
    Falls back to a random legal answer if the sandbox ran but returned nothing valid —
    unless the model's last contract check failed (then ``None``: the caller forfeits).
    """
    _t0 = _time.monotonic()
    try:
        legal = isr.loads(fen).get("legal") or []
    except (ValueError, TypeError):
        legal = []
    if not legal:
        log.error("[ISR] No legal answers -- position: %.80s", fen)
        return None, _time.monotonic() - _t0

    log.info("[ISR] get_move: player=%s repo=%s legal=%d", player, hf_repo_id, len(legal))

    # -- Priority 1: Docker sandbox --
    game_model = None
    if hf_repo_id:
        from apps.games.local_inference import get_move_local

        game_model = _game_model_for_repo(hf_repo_id)
        user_id = game_model.user_id if game_model is not None else None
        if user_id is not None:
            answer = get_move_local(user_id, "israelis", fen, player, repo_id=hf_repo_id)
            if answer and isr.is_legal_answer(fen, answer):
                latency = _time.monotonic() - _t0
                log.info("[ISR] Sandbox answer: %s (%.2fs) repo=%s", answer, latency, hf_repo_id)
                return answer.strip(), latency
            if answer:
                log.warning("[ISR] Sandbox returned illegal answer %r repo=%s", answer, hf_repo_id)
        else:
            log.warning("[ISR] No UserGameModel registered for repo=%s", hf_repo_id)

    if game_model is not None and game_model.status == game_model.ContractStatus.FAILED:
        log.warning("[ISR] Model status=FAILED for repo=%s — refusing random fallback, forfeiting", hf_repo_id)
        return None, _time.monotonic() - _t0

    # -- Priority 2: random legal answer --
    answer = random.choice(legal)
    log.warning("[ISR] Random fallback answer: %s repo=%s", answer, hf_repo_id)
    return answer, _time.monotonic() - _t0


def play_turn(state: dict, hf_repo_id: str, ask=None) -> tuple[list[tuple[str, dict]] | None, float]:
    """Drive one whole turn of the side to move: tile, then every checker move, then Done.

    Works on a private copy of *state* (start of the turn, Play phase). Returns
    ``(actions, elapsed)`` where *actions* are ``(action, data)`` pairs for
    ``israelis_engine.perform`` / ``make_action`` — Done is pressed automatically —
    or ``(None, elapsed)`` if the model failed to answer (the caller forfeits).
    A turn that ends the game (bear-off win, zero-progress round) has no Done; a turn whose
    remaining steps are blocked ends by itself, also without Done.
    *ask* replaces ``get_move`` (``ask(fen, player, repo) -> (answer, latency)``).
    """
    ask = ask or get_move
    t0 = _time.monotonic()
    s = isr.copy_state(state)
    color = s["turn"]
    actions: list[tuple[str, dict]] = []
    turns0 = s["turns"]  # the next round is dealt at once, so the same side may be on move again
    while not s["result"] and s["phase"] == "play" and s["turns"] == turns0:
        d = isr.decision(s)
        if d == isr.DECISION_DONE:
            act = ("done", {})  # the platform presses Done for the model
        else:
            answer, _ = ask(isr.model_position(s), color, hf_repo_id)
            act = isr.answer_to_action(s, answer) if answer else None
            if act is None:
                return None, _time.monotonic() - t0
        ok, err, _ = isr.perform(s, color, act[0], act[1])
        if not ok:
            log.warning("[ISR] Turn action %r rejected: %s", act, err)
            return None, _time.monotonic() - t0
        actions.append(act)
    return actions, _time.monotonic() - t0
