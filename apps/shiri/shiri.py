"""ShiRi: the fixed MCVS opponent for AGladiator (chess, Breakthrough, Israelis and Israelis Hold'em)."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Optional

from apps.shiri.abc.board_embedding import BoardEmbedding
from apps.shiri.constants import (
    BLACK, DEFAULT_THINKING, MAX_THINKING, MIN_THINKING, WHITE,
)
from apps.shiri.database.atomic_runner import AtomicRunner
from apps.shiri.database.vector_database import VectorDatabase
from apps.shiri.rules import make_rules
from apps.shiri.search.common import SearchConfig
from apps.shiri.search.mcvs_player import MCVSPlayer

log = logging.getLogger(__name__)

_COLORS = {"white": WHITE, "w": WHITE, "black": BLACK, "b": BLACK}


def clamp_thinking(seconds) -> float:
    """Same clamp the lobby applies to ``ai_thinking_seconds`` (3..15 s)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = DEFAULT_THINKING
    return max(MIN_THINKING, min(value, MAX_THINKING))


class ShiRi:
    NAME = "ShiRi"

    def __init__(self, game: str, *, seed: Optional[int] = None, background: bool = True,
                 config: Optional[SearchConfig] = None):
        self.rules = make_rules(game)
        self.game = self.rules.name
        self.config = config or SearchConfig()
        # Rules may opt out of background self-play; the database then stays cold and the search is plain UCT.
        self.background = background and getattr(self.rules, "self_play", True)
        self._seed = seed
        # Static board geometry only; it carries no information between games.
        self.embedding = BoardEmbedding(self.rules, connected=True)
        self._lock = threading.Lock()
        self.db: Optional[VectorDatabase] = None
        self.player: Optional[MCVSPlayer] = None
        self.runner: Optional[AtomicRunner] = None
        self.human_color: Optional[int] = None
        self.thinking_time = DEFAULT_THINKING
        self.games_started = 0
        self.last_result = None
        self._abort = threading.Event()

    def abort(self) -> None:
        """Make a running ``get_move`` return as soon as possible (its result is then arbitrary)."""
        self._abort.set()

    # ------------------------------------------------------------------ lifecycle
    @property
    def shiri_color(self) -> Optional[int]:
        return None if self.human_color is None else 1 - self.human_color

    @property
    def database(self) -> Optional[VectorDatabase]:
        return self.db

    def start_new_game(self, color: str, thinking_time: float) -> str:
        """Reset everything game-specific. ``color`` is the human's colour.

        Returns the resolved human colour ("white" / "black"); "random" is resolved here.
        """
        key = str(color).strip().lower()
        if key == "random":
            human = random.choice((WHITE, BLACK))
        elif key in _COLORS:
            human = _COLORS[key]
        else:
            raise ValueError(f"color must be 'white', 'black' or 'random', got {color!r}")
        with self._lock:
            self._abort.clear()
            self._stop_runner()
            self.human_color = human
            self.thinking_time = clamp_thinking(thinking_time)
            # A brand-new, empty database: nothing survives from the previous game.
            self.db = VectorDatabase(self.embedding.dim)
            seed = None if self._seed is None else self._seed + self.games_started
            rng = random.Random(seed)
            self.player = MCVSPlayer(self.rules, self.embedding, self.db, rng, self.config)
            self.runner = AtomicRunner(self.rules, self.embedding, self.db, seed=seed)
            self.runner.set_root(self.rules.initial_state())
            if self.background:
                self.runner.start()
        return "white" if human == WHITE else "black"

    def close(self) -> None:
        """Stop background work (call when the game / connection ends)."""
        with self._lock:
            self._stop_runner()

    def _stop_runner(self) -> None:
        if self.runner is not None:
            self.runner.stop()
            self.runner = None

    # ----------------------------------------------------------------------- play
    def get_move(self, board_state, thinking_time: Optional[float] = None, ply: Optional[int] = None) -> str:
        """Return a legal move for the side to move, in the site's UCI-style format.

        ``board_state``: ``chess.Board`` / FEN for chess, the site's Breakthrough FEN
        (or ``(grid, turn)``) for Breakthrough, the site's Israelis state dict (start of
        a turn in the Play phase) for Israelis; an Israelis move is a whole turn,
        ``"<tile>:<from>/<to>,..."``.  For Israelis Hold'em it is the REDACTED view of the side to
        move (own hand + the opponent's hand count); the hidden tiles are sampled per search
        (determinization, see ``_get_move_hidden``).  The search returns before
        ``thinking_time`` seconds (default: the value given to ``start_new_game``).
        """
        started = time.perf_counter()
        if self.db is None or self.player is None:
            raise RuntimeError("start_new_game() must be called before get_move()")
        budget = self.thinking_time if thinking_time is None else float(thinking_time)
        if budget <= 0:
            raise ValueError("thinking_time must be positive")
        with self._lock:
            self._abort.clear()
            state = self.rules.state_from(board_state, ply=ply)
            if not state.legal_moves():
                raise ValueError("No legal moves in this position")
            deadline = started + budget - min(0.05, 0.02 * budget)
            runner = self.runner
            if getattr(state, "hidden", False):
                return self._get_move_hidden(state, deadline, runner)
            if runner is not None:
                runner.pause()
                runner.set_root(state)
            result = None
            try:
                result = self.player.choose(state, deadline, self._abort)
                move = result.move
            except Exception:
                log.exception("ShiRi search failed; falling back to a random legal move")
                move = random.choice(state.legal_moves())
            self.last_result = result
            if runner is not None:
                after = state.copy()
                after.push(move)
                runner.set_root(after)  # self-play continues from the position the human will face
                runner.resume()
            return state.move_uci(move)

    def _get_move_hidden(self, state, deadline: float, runner) -> str:
        """Hidden-information games (Israelis Hold'em). ``state`` knows only ShiRi's own hand and
        the opponent's hand count. Several independent worlds are sampled (the opponent's hand is
        drawn from the unseen tiles) with a search-only generator; each is searched with an equal
        share of the time and the move chosen most often wins (ties: higher mean value). Samples
        live only inside the worlds: they never overwrite or leak into the real game.
        """
        rng = random.Random()  # search-only: independent of the live game's generator
        worlds = max(1, int(getattr(self.rules, "search_worlds", 1)))
        votes: dict = {}
        total: dict = {}
        first_world = None
        runner_paused = runner is not None
        if runner is not None:
            runner.pause()
        result = None
        for i in range(worlds):
            now = time.perf_counter()
            remaining = deadline - now
            if i > 0 and (remaining <= 0 or self._abort.is_set()):
                break
            world = state.sample_world(rng)
            if first_world is None:
                first_world = world
            slice_end = now + max(remaining, 0.0) / (worlds - i)
            try:
                result = self.player.choose(world, slice_end, self._abort)
            except Exception:
                log.exception("ShiRi search failed on a sampled world")
                continue
            uci = world.move_uci(result.move)
            votes[uci] = votes.get(uci, 0) + 1
            total[uci] = total.get(uci, 0.0) + float(result.value if result.value is not None else 0.5)
        self.last_result = result
        if votes:
            best = max(votes, key=lambda u: (votes[u], total[u] / votes[u]))
        else:
            log.error("ShiRi search failed on every sampled world; falling back to a random legal move")
            best = state.move_uci(random.choice(state.legal_moves()))
        if runner is not None and first_world is not None:
            after = first_world.copy()
            move = after.parse_uci(best)
            if move is not None:
                after.push(move)
                runner.set_root(after)  # self-play continues from a fully known world
        if runner_paused:
            runner.resume()
        return best
