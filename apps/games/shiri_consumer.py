"""WebSocket consumer for the "Playing against ShiRi" page.

Chess / Breakthrough: the logged-in user's own FIGHTER (their built fighter or their skill file, chosen before
the game starts) plays ShiRi through ``apps.skills.live``; the user only watches.
Israelis: the user plays ShiRi in person, or their fighter plays her (same turn actions as a lobby game); ShiRi
plays her tile and presses Done automatically.
Ishkuka (from Experimental games): the instant visitor plays ShiRi in person.
Games are ephemeral: nothing is written to the Game table, so ratings, the lobby and
tournaments are untouched.  One connection == one game at a time == one ShiRi instance;
a new game resets ShiRi's per-game VectorDatabase and closing the socket stops it.

Client -> server
    {"type": "new_game", "game_type": "chess"|"breakthrough"|"israelis"|"israelis_holdem",
     "color": "white"|"black"|"random",      # the colour ShiRi plays
     "fighter": "built"|"file"|"",           # which of the user's fighters plays (needed only with both)
     "base_minutes": 1|2|3|5|10|15|30|60,    # minutes per side (as in Create Lobby Game)
     "increment": 0|1|2|3|5|10,              # seconds added after each move
     "thinking": 3|5|8|12|15,                # ShiRi's thinking time per move
     "model_thinking": 3|5|8|12|15}          # the fighter's target pace per move
    {"type": "stop"}
    Israelis only (the human's turn): {"type": "draft_auto"}, {"type": "select_tile", "tile"},
    {"type": "play_tile", "tile"}, {"type": "move", "from", "to"}, {"type": "done"},
    {"type": "undo"} (Back: take back the turn's last tile / step before Done)
    Ishkuka (instant visitors only, in person): new_game with "game_type": "ishkuka", then
    {"type": "ishkuka_move", "move"}; game_state carries "ishkuka", the engine's client_view
Server -> client
    {"type": "start_refused", "code", "message"}
    {"type": "game_state", "game_type", "fen", "last_move", "turn", "moves", "status",
     "result", "reason", "message", "model_name", "model_color", "shiri_color",
     "thinking", "model_thinking", "base_minutes", "increment",
     "white_time", "black_time", "clock_active", "thinking_side", "phase"}
    (Israelis adds "israelis": the board view of apps.games.israelis_engine.client_view; Israelis Hold'em
    adds the viewer's redacted view of apps.games.israelis_holdem_engine.view_for and sends neither the
    fen nor the deal events)
    status: ongoing | finished | cancelled | stopped

Clocks: a standard chess clock. Exactly one clock runs at any moment: it starts at the instant the
opponent's move is made and stops at the instant its own move is made (same timestamp, no gap, no
overlap). That includes the fighter's pace wait. The increment is added after every move and
a side whose clock reaches zero loses on time.
"""
import asyncio
import functools
import json
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace

import chess
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings

from apps.games import breakthrough_engine as bt_engine
from apps.games import ishkuka_engine
from apps.games import israelis_engine as isr_engine
from apps.games import israelis_family
from apps.games import israelis_holdem_engine as holdem_engine
from apps.games.chess_engine import is_legal_move as chess_is_legal_move
from apps.shiri import ShiRi
from apps.shiri.constants import (
    BASE_MINUTES_CHOICES, BLACK, DEFAULT_BASE_MINUTES, DEFAULT_INCREMENT, DRAW, GAME_ISHKUKA, GAME_ISRAELIS,
    GAME_ISRAELIS_HOLDEM,
    INCREMENT_CHOICES, SUPPORTED_GAMES, THINKING_CHOICES, WHITE,
)
from apps.users.guests import is_guest
from apps.users.instant import is_instant_guest

log = logging.getLogger(__name__)

# Instant guests (no sign-up): Israelis games and Ishkuka against ShiRi in person only, ShiRi thinks at
# most this many seconds, and only a few such games run at once so registered users are not starved.
INSTANT_SHIRI_MAX_THINKING = 5
_INSTANT_SHIRI_TYPES = (GAME_ISRAELIS, GAME_ISRAELIS_HOLDEM, GAME_ISHKUKA)
_INSTANT_SHIRI: dict[int, "ShiRiConsumer"] = {}   # user id -> the one connection holding their game


def running_instant_shiri_game(user_id: int) -> str | None:
    """Game type of the instant guest's ShiRi game still in progress (even with no socket open), else None."""
    game = _INSTANT_SHIRI.get(user_id)
    return game.game_type if game is not None and game._resumable() else None
_INSTANT_REFUSALS = {
    "instant_game_type": "Instant guests can play Israelis, Israelis Hold'em and Ishkuka against ShiRi.",
    "instant_player": "Instant guests play ShiRi in person. Playing with a fighter needs a registered account.",
    "instant_other_tab": "You already have a ShiRi game open in another tab or window. Finish or stop it there first.",
    "instant_busy": "ShiRi is busy playing other guests right now. Please try again in a minute, "
                    "or try Quick Pairing.",
}

# ShiRi's searches are CPU-bound pure Python; fighter moves are quick but get their own pool so a slow
# fighter can never starve ShiRi (or the other way round).
_SEARCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(getattr(settings, "SHIRI_MAX_CONCURRENT_SEARCHES", 4)),
    thread_name_prefix="shiri-search",
)
_MODEL_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(getattr(settings, "SHIRI_MAX_CONCURRENT_MODEL_CALLS", 4)),
    thread_name_prefix="shiri-model",
)

_RESULT_TEXT = {WHITE: "1-0", BLACK: "0-1", DRAW: "1/2-1/2"}
_COLOR_NAME = {WHITE: "white", BLACK: "black"}
_GAME_LABEL = {"chess": "Chess", "breakthrough": "Breakthrough", "israelis": "Israelis",
               "israelis_holdem": "Israelis Hold'em"}
_ISR_TYPES = (GAME_ISRAELIS, GAME_ISRAELIS_HOLDEM)
_IN_PERSON_TYPES = (*_ISR_TYPES, GAME_ISHKUKA)  # games the person may play against ShiRi
_ISRAELIS_ACTIONS = {"draft_auto", "select_tile", "play_tile", "move", "done", "undo"}
_ISR_COLOR = {WHITE: isr_engine.WHITE, BLACK: isr_engine.BLACK}
_ISR_REASON_TEXT = {
    "bear_off": "{who} bore off all 15 checkers.",
    "no_progress": "Draw: a whole round was played without a single step.",
    "round_cap": "Draw: the game reached the limit of 300 rounds.",
}
# A fighter only scores moves with the site's own rules, so it answers at once; this is a safety limit.
_FIGHTER_TIMEOUT = float(getattr(settings, "SHIRI_FIGHTER_MOVE_TIMEOUT", 30))


@dataclass(frozen=True)
class _ModelCtx:
    user_id: int
    fighter: object      # the SkillFighterVersion that plays; fixed for the whole game
    name: str
    guest: bool


def _game_reason(rules_name: str, state) -> str:
    if rules_name == "chess":
        board = state.board
        if board.is_checkmate():
            return "checkmate"
        if board.is_stalemate():
            return "stalemate"
        if board.is_insufficient_material():
            return "insufficient_material"
        if board.halfmove_clock >= 100:
            return "fifty_moves"
        return "repetition"
    cells = state.cells
    if 1 in cells[0:8] or 2 in cells[56:64]:
        return "breakthrough"
    if 1 not in cells or 2 not in cells:
        return "elimination"
    return "no_moves"


# ------------------------------------------------------------------ blocking helpers
_FIGHTER_REFUSAL_CODES = {"missing": "no_fighter", "choose": "choose_fighter", "invalid": "bad_fighter"}


def _preflight(user, game_type: str, requested=None) -> dict:
    """Which of this user's fighters plays now? The user's own slots only, checked here on the server.

    Neither fighter -> the start is refused with a pointer to the builder and the upload page. Both -> the page
    must say which one. The version is pinned for the whole game. Runs in a thread (ORM).
    """
    from apps.skills import choice

    try:
        version = choice.pick(user, game_type, requested)
    except choice.ChoiceError as exc:
        info = choice.describe(user, game_type)
        return {"ok": False, "code": _FIGHTER_REFUSAL_CODES[exc.code], "message": exc.message,
                "builder_url": info["builder_url"], "upload_url": info["upload_url"]}
    name = user.username
    return {"ok": True, "ctx": _ModelCtx(user.pk, version, name, is_guest(user))}


def _call_model(ctx: _ModelCtx, game_type: str, fen: str, player: str, ply: int = 0):
    """Blocking: one fighter move. Returns (move_or_None, False)."""
    from apps.skills import live

    try:
        return live.choose_move(ctx.fighter, game_type, fen, player, ply=ply), False
    except Exception:
        log.exception("ShiRi: the fighter could not choose a move")
        return None, False


def _call_turn(ctx: _ModelCtx, game_type: str, state: dict):
    """Blocking: the fighter's whole Israelis turn as (action, data) pairs, or None."""
    from apps.skills import live

    try:
        return live.play_israelis_turn(ctx.fighter, game_type, state)
    except Exception:
        log.exception("ShiRi: the fighter could not play an Israelis turn")
        return None


def _search(bot, board, budget, ply):
    """Blocking: one ShiRi search."""
    return bot.get_move(board, budget, ply)


def _site_says_legal(game_type: str, fen: str, uci: str) -> bool:
    """The site's own legality check for a fighter's move."""
    if game_type == "breakthrough":
        return bt_engine.is_legal_move(fen, uci)
    if game_type == "israelis":
        return isr_engine.is_legal_answer(fen, uci)
    if game_type == "israelis_holdem":
        return holdem_engine.is_legal_answer(fen, uci)
    return chess_is_legal_move(chess.Board(fen), uci)


class ShiRiConsumer(AsyncWebsocketConsumer):
    budget_override = None   # tests only: replaces ShiRi's thinking time
    clock_scale = 1.0        # tests only: shrinks the clocks (real minutes -> real minutes * scale)
    pace_scale = 1.0         # tests only: shrinks the model's AI-thinking pace wait
    move_pause = float(getattr(settings, "SHIRI_MOVE_PAUSE", 0.4))   # minimum seconds each move takes on its clock
    max_plies = int(getattr(settings, "SHIRI_MAX_PLIES", 300))       # longer games are drawn

    # Instant guests' Israelis games outlive their socket (see _resumable): the game object stays here
    # and a later connection of the same guest takes it over. _sink is where messages go.
    _sink = None
    _owner = None
    _socket_open = False

    async def connect(self):
        user = self.scope.get("user")
        if user is None or not getattr(user, "is_authenticated", False):
            await self.close(code=4401)
            return
        self.bot = None
        self.task = None
        self.token = 0  # bumped whenever a game ends/changes so late results are never applied
        self.status = "idle"
        self._instant_reserved = False
        self._sink = self
        self._owner = None
        self._socket_open = True
        self._reset_game_fields()
        await self.accept()
        if is_instant_guest(user):
            game = _INSTANT_SHIRI.get(user.pk)
            if game is not None and game is not self and game._resumable():
                # The guest left (or refreshed) mid-game: this connection continues the same game.
                self._owner = game
                game._sink = self
                await game._send_state()

    def _reset_game_fields(self):
        self.game_type = "chess"
        self.state = None
        self.moves = []
        self.last_move = None
        self.result = None
        self.reason = None
        self.message = ""
        self.shiri_color = BLACK
        self.thinking = 5            # ShiRi's search time per move
        self.model_thinking = 5      # the user's AI thinking time (target pace per model move)
        self.base_minutes = DEFAULT_BASE_MINUTES
        self.increment = DEFAULT_INCREMENT
        self.clocks = {WHITE: 0.0, BLACK: 0.0}
        self.clock_color = None     # whose clock is running right now (never both)
        self.turn_started = None    # time.monotonic() at which that clock started
        self.turn_ended = None      # time.monotonic() at which the previous move was made
        self.ctx = None
        self.isr = None             # Israelis: the engine state dict (human vs ShiRi)
        self.isr_events = []
        self.isr_wake = asyncio.Event()   # set by every human Israelis action
        self._isr_draft_asked = False
        self._isr_dealt_round = 0   # the deal whose showing the clock has already waited for
        self.isr_model = False      # Israelis: the user's model (not the user) plays ShiRi
        self.ishk = None            # Ishkuka: the engine state dict

    def _resumable(self) -> bool:
        """An instant guest's running game in person: it survives its socket closing."""
        return (
            getattr(self, "status", None) == "ongoing"
            and self.game_type in _IN_PERSON_TYPES
            and not self.isr_model
            and is_instant_guest(self.scope.get("user"))
        )

    async def disconnect(self, code):
        self._socket_open = False
        owner = self._owner
        if owner is not None:  # this connection only took over another connection's game
            if owner._sink is self:
                owner._sink = None
            await owner._release_if_idle()
            return
        if self._sink is self:
            self._sink = None
        if self._resumable() or self._sink is not None:
            return  # the game outlives this socket (left or refreshed), or a newer connection holds it
        await self._teardown()

    async def _release_if_idle(self):
        """Free a game nobody is connected to any more once it has ended."""
        if not self._socket_open and self._sink is None and self.status != "ongoing":
            await self._teardown()

    async def _teardown(self):
        self.token = getattr(self, "token", 0) + 1
        user_id = getattr(self.scope.get("user"), "pk", None)
        if _INSTANT_SHIRI.get(user_id) is self:
            del _INSTANT_SHIRI[user_id]
        task = getattr(self, "task", None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        bot = getattr(self, "bot", None)
        self.bot = None
        if bot is not None:
            bot.abort()
            await asyncio.get_running_loop().run_in_executor(None, bot.close)

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data or len(text_data) > 2048:
            return
        try:
            data = json.loads(text_data)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        target = self._owner or self
        kind = data.get("type")
        if kind == "new_game":
            if data.get("auto") and self._owner is not None:
                return  # the page's automatic start must not replace the game this connection just resumed
            await target._new_game(data)
        elif kind == "stop":
            await target._stop()
        elif kind in _ISRAELIS_ACTIONS:
            await target._israelis_human_action(kind, data)
        elif kind == "ishkuka_move":
            await target._ishkuka_human_move(data.get("move"))

    # ------------------------------------------------------------------ actions
    def _halt(self):
        """Cancel the running game loop at once and invalidate everything it still has in flight."""
        self.token += 1
        if self.task is not None:
            self.task.cancel()
            self.task = None
        if self.bot is not None:
            self.bot.abort()

    def _instant_busy(self) -> bool:
        return self._instant_reserved or self.status == "ongoing"

    def _instant_reserve(self, data):
        """Instant guests only. Returns (refusal code, None) or (None, sanitised data).

        Server-side rules: Israelis / Hold'em / Ishkuka only, the human plays (never "model"), ShiRi thinks at
        most INSTANT_SHIRI_MAX_THINKING seconds, one game per guest (all tabs) and at most
        INSTANT_SHIRI_MAX_CONCURRENT instant-guest games at once. The check and the reservation
        happen with no await in between, so two starts can never both take the last slot.
        """
        if data.get("game_type") not in _INSTANT_SHIRI_TYPES:
            return "instant_game_type", None
        if data.get("player") == "model":
            return "instant_player", None
        user_id = self.scope["user"].pk
        for uid, consumer in list(_INSTANT_SHIRI.items()):
            if not consumer._instant_busy():
                del _INSTANT_SHIRI[uid]
        if _INSTANT_SHIRI.get(user_id, self) is not self:
            return "instant_other_tab", None
        others = sum(1 for uid in _INSTANT_SHIRI if uid != user_id)
        if others >= int(getattr(settings, "INSTANT_SHIRI_MAX_CONCURRENT", 2)):
            return "instant_busy", None
        _INSTANT_SHIRI[user_id] = self
        self._instant_reserved = True
        thinking = self._choice(data.get("thinking"), THINKING_CHOICES, 5)
        return None, {**data, "player": "human", "thinking": min(thinking, INSTANT_SHIRI_MAX_THINKING)}

    async def _new_game(self, data):
        if not is_instant_guest(self.scope["user"]):
            await self._new_game_inner(data)
            return
        code, data = self._instant_reserve(data)
        if code:
            await self._send_json({"type": "start_refused", "code": code, "message": _INSTANT_REFUSALS[code]})
            return
        try:
            await self._new_game_inner(data)
        finally:
            self._instant_reserved = False

    async def _new_game_inner(self, data):
        game_type = data.get("game_type")
        ishkuka = game_type == GAME_ISHKUKA and is_instant_guest(self.scope["user"])
        if game_type not in SUPPORTED_GAMES and not ishkuka:
            game_type = "chess"
        color = data.get("color") if data.get("color") in ("white", "black", "random") else "random"
        thinking = self._choice(data.get("thinking"), THINKING_CHOICES, 5)
        model_thinking = self._choice(data.get("model_thinking"), THINKING_CHOICES, 5)
        base_minutes = self._choice(data.get("base_minutes"), BASE_MINUTES_CHOICES, DEFAULT_BASE_MINUTES)
        increment = self._choice(data.get("increment"), INCREMENT_CHOICES, DEFAULT_INCREMENT)
        self._halt()  # one active game per connection
        self.status = "idle"
        isr_model = game_type in _ISR_TYPES and data.get("player") == "model"
        if game_type in _IN_PERSON_TYPES and not isr_model:
            # The user plays in person: no model, so none of the model gates apply.
            user = self.scope["user"]
            pre = {"ok": True, "ctx": _ModelCtx(
                user.pk, None, "You" if is_instant_guest(user) else user.username, is_guest(user))}
        else:
            pre = await database_sync_to_async(_preflight)(self.scope["user"], game_type, data.get("fighter"))
        if not pre["ok"]:
            await self._send_json({"type": "start_refused", "code": pre["code"], "message": pre["message"],
                                   "builder_url": pre.get("builder_url"), "upload_url": pre.get("upload_url")})
            return

        loop = asyncio.get_running_loop()
        old = self.bot
        if old is not None and old.game != game_type:
            self.bot = None
            await loop.run_in_executor(None, old.close)
        if self.bot is None:
            self.bot = ShiRi(game_type)
        shiri = random.choice((WHITE, BLACK)) if color == "random" else (WHITE if color == "white" else BLACK)
        # ShiRi.start_new_game() takes the *opponent's* colour; a fresh, empty database every game.
        await loop.run_in_executor(None, self.bot.start_new_game, _COLOR_NAME[1 - shiri], thinking)

        self._reset_game_fields()
        self.game_type, self.shiri_color, self.thinking, self.ctx = game_type, shiri, thinking, pre["ctx"]
        self.model_thinking, self.base_minutes, self.increment = model_thinking, base_minutes, increment
        base_seconds = base_minutes * 60 * self.clock_scale
        self.clocks = {WHITE: base_seconds, BLACK: base_seconds}
        self.state = self.bot.rules.initial_state()
        self.status = "ongoing"
        try:
            await self._send_json({"type": "gladiate_intro"})
        except Exception:
            pass  # cosmetic only; the game must start regardless
        if game_type in _ISR_TYPES:
            self.isr = self._eng().new_state()
            self.isr_model = isr_model
            self.task = asyncio.ensure_future(self._israelis_loop(self.token))
        elif game_type == GAME_ISHKUKA:
            self.ishk = ishkuka_engine.new_state()
            self.task = asyncio.ensure_future(self._ishkuka_loop(self.token))
        else:
            self.task = asyncio.ensure_future(self._game_loop(self.token))

    @staticmethod
    def _choice(value, allowed, default):
        """The value if it is one of the lobby's allowed options, else the default."""
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return default
        return number if number in allowed else default

    async def _stop(self):
        if self.status != "ongoing":
            return
        self._halt()
        self._settle()   # the running clock stops at the moment of Stop
        self._finish("stopped", None, "stopped", "The game was stopped.")
        await self._send_state()

    # -------------------------------------------------------------------- game loop
    async def _game_loop(self, token):
        loop = asyncio.get_running_loop()
        try:
            self._start_clock(self.state.turn())
            await self._send_state()
            while token == self.token and self.status == "ongoing":
                if self.state.turn() == self.shiri_color:
                    await self._shiri_turn(token)
                else:
                    await self._model_turn(token)
                if token != self.token:
                    return
                await self._send_state()   # also announces whose clock is now running
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ShiRi game loop crashed")
            if token == self.token:
                self._settle()
                self._finish("cancelled", None, "platform_problem",
                             "Cancelled because of an unexpected platform problem. "
                             "This is not your model's fault. No result was recorded.")
                await self._send_state()

    async def _shiri_turn(self, token):
        color = self.shiri_color
        # never let ShiRi's own search flag her: use at most half of what is left on her clock
        budget = min(self.budget_override if self.budget_override is not None else self.thinking,
                     max(0.2, self.clocks[color] / 2))
        board = self.bot.rules.state_from(self.state).board_state()  # private copy for the worker thread
        call = functools.partial(_search, self.bot, board, budget, self.state.ply())
        uci = await asyncio.get_running_loop().run_in_executor(_SEARCH_EXECUTOR, call)
        if token != self.token:
            return
        move = self.state.parse_uci(uci)
        if move is None:
            raise RuntimeError(f"ShiRi returned an illegal move {uci!r}")
        if not await self._hold_and_charge(color, token, self.move_pause):
            return
        self.clocks[color] += self.increment
        self._apply(move)

    async def _model_turn(self, token):
        ctx, game_type = self.ctx, self.game_type
        color = 1 - self.shiri_color
        left = self.clocks[color] - self._spent()
        fen = self.state.fen()
        player = "w" if self.state.turn() == WHITE else "b"
        limit = _FIGHTER_TIMEOUT
        clock_limited = left <= limit  # then the clock, not the safety limit, ends a slow move
        fut = asyncio.get_running_loop().run_in_executor(
            _MODEL_EXECUTOR, _call_model, ctx, game_type, fen, player, len(self.moves))
        try:
            move, _check_failed = await asyncio.wait_for(fut, max(0.0, min(limit, left)))
        except asyncio.TimeoutError:
            if token == self.token:
                if clock_limited:
                    self._flag(color)
                else:
                    self._forfeit("forfeit_timeout", f"{ctx.name} forfeited: it did not answer in time.")
            return
        if token != self.token:
            return  # stopped / restarted / closed while the fighter was thinking
        if not move:
            self._forfeit("forfeit_no_move", f"{ctx.name} forfeited: it returned no move.")
            return
        if not isinstance(move, str) or len(move) > 5 or not _site_says_legal(game_type, fen, move):
            self._forfeit("forfeit_illegal_move", f"{ctx.name} forfeited: it played an illegal move ({str(move)[:12]}).")
            return
        parsed = self.state.parse_uci(move)
        if parsed is None:
            self._forfeit("forfeit_illegal_move", f"{ctx.name} forfeited: it played an illegal move ({move}).")
            return
        # AI thinking time = target pace, as in Lobby games: a faster answer is held back until the target
        # is reached. The model's clock keeps running meanwhile: it is still that side's turn.
        target = max(self.model_thinking * self.pace_scale, self.move_pause)
        if not await self._hold_and_charge(color, token, target):
            return
        self.clocks[color] += self.increment
        self._apply(parsed)

    # ------------------------------------------------------------------- clocks
    # Exactly one clock runs at any moment. It starts at the instant the opponent's move is made and stops
    # at the instant its own move is made; both use the same timestamp, so there is no gap and no overlap.
    def _start_clock(self, color, at=None):
        self.clock_color = color
        self.turn_started = (time.monotonic() if at is None else at) + self._deal_delay()

    def _deal_delay(self) -> float:
        """Seconds the page spends showing a deal made since the last clock start (Israelis): the clock
        starts only after them, so none of that time is charged."""
        if self.game_type not in _ISR_TYPES or self.isr is None:
            return 0.0
        dealt, self._isr_dealt_round = self._isr_dealt_round, self.isr["draft_round"]
        if self.isr["draft_round"] <= dealt:
            return 0.0
        return israelis_family.clock_start_delay(self.game_type, dealt, self.isr)

    def _until_clock_start(self) -> float:
        """Seconds before the current turn's clock actually starts running (0 once it runs)."""
        if self.clock_color is None or self.turn_started is None:
            return 0.0
        return max(0.0, self.turn_started - time.monotonic())

    def _spent(self) -> float:
        """Seconds the running clock has been running in the current turn."""
        if self.clock_color is None or self.turn_started is None:
            return 0.0
        return max(0.0, time.monotonic() - self.turn_started)

    def _settle(self):
        """Stop the running clock (game ended some other way) and take its elapsed time off."""
        if self.clock_color is not None:
            self.clocks[self.clock_color] = max(0.0, self.clocks[self.clock_color] - self._spent())
            self.clock_color = None

    def _flag(self, color):
        """``color`` ran out of time: that side loses."""
        self.clocks[color] = 0.0
        self.clock_color = None
        who = "ShiRi" if color == self.shiri_color else self.ctx.name
        self._finish("finished", 1 - color, "timeout", f"{who} ran out of time.")

    async def _hold_and_charge(self, color, token, min_turn) -> bool:
        """Keep ``color``'s clock running until its turn has lasted ``min_turn`` seconds, then stop it.

        False if the side flagged meanwhile, or the game was stopped / replaced.
        """
        spent = self._spent()
        if spent < min_turn:
            await asyncio.sleep(min(min_turn - spent, max(0.0, self.clocks[color] - spent)))
            if token != self.token:
                return False
        now = time.monotonic()
        spent = max(0.0, now - self.turn_started)
        if spent >= self.clocks[color]:
            self._flag(color)
            return False
        self.clocks[color] -= spent
        self.clock_color = None
        self.turn_ended = now   # the opponent's clock starts at exactly this instant
        return True

    # ------------------------------------------------------------------- helpers
    def _apply(self, move):
        uci = self.state.move_uci(move)
        self.state.push(move)
        self.moves.append(uci)
        self.last_move = uci
        res = self.state.full_result()
        if res is not None:
            self._finish("finished", res, _game_reason(self.bot.rules.name, self.state))
        elif len(self.moves) >= self.max_plies:
            self._finish("finished", DRAW, "max_length",
                         f"Draw: the game reached the maximum length of {self.max_plies} moves.")
        else:
            self._start_clock(self.state.turn(), at=self.turn_ended)

    def _forfeit(self, reason: str, message: str):
        self._settle()
        model_color = 1 - self.shiri_color
        self._finish("finished", 1 - model_color, reason, message)

    def _finish(self, status, result, reason, message=""):
        self.status, self.result, self.reason, self.message = status, result, reason, message

    async def _send_state(self, phase=None):
        if self.game_type in _ISR_TYPES and self.isr is not None:
            await self._send_israelis_state(phase)
            return
        if self.game_type == GAME_ISHKUKA and self.ishk is not None:
            await self._send_ishkuka_state()
            return
        ongoing = self.status == "ongoing"
        running = self.clock_color if ongoing else None   # the one clock that is ticking right now
        await self._send_json({
            "type": "game_state",
            "game_type": self.game_type,
            "fen": self.state.fen(),
            "last_move": self.last_move,
            "turn": _COLOR_NAME[self.state.turn()],
            "moves": self.moves,
            "status": self.status,
            "result": None if self.result is None else _RESULT_TEXT[self.result],
            "reason": self.reason,
            "message": self.message,
            "model_name": self.ctx.name,
            "model_color": _COLOR_NAME[1 - self.shiri_color],
            "shiri_color": _COLOR_NAME[self.shiri_color],
            "thinking": self.thinking,
            "model_thinking": self.model_thinking,
            "base_minutes": self.base_minutes,
            "increment": self.increment,
            # times as they were when the running clock started; the page subtracts ``turn_elapsed`` and
            # keeps counting down, so the displayed clock matches the server's accounting exactly
            "white_time": round(self.clocks[WHITE], 3),
            "black_time": round(self.clocks[BLACK], 3),
            "clock_active": None if running is None else _COLOR_NAME[running],
            "turn_elapsed": round(self._spent(), 3) if running is not None else 0,
            "thinking_side": (None if running is None else ("shiri" if running == self.shiri_color else "model")),
            "phase": phase if ongoing else None,
        })

    async def _send_json(self, payload):
        sink = self._sink
        if sink is self:
            await self.send(text_data=json.dumps(payload))
        elif sink is not None:  # the game was taken over by a newer connection of the same guest
            try:
                await sink.send(text_data=json.dumps(payload))
            except Exception:
                log.debug("ShiRi: the connection holding the game is gone")
        # sink is None: the guest has left; the game keeps running and is resumed on return

    # ------------------------------------------------------------------- Ishkuka (human vs ShiRi)
    def _ishk_mover(self) -> int:
        return WHITE if self.ishk["turn"] == ishkuka_engine.WHITE else BLACK

    async def _ishkuka_loop(self, token):
        try:
            self._start_clock(WHITE)  # nothing is dealt: White's clock runs at once
            await self._send_state()
            while token == self.token and self.status == "ongoing":
                if self._ishk_mover() == self.shiri_color:
                    await self._ishkuka_shiri_turn(token)
                else:
                    await self._ishkuka_human_turn(token)
                if token != self.token:
                    return
                await self._send_state()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ShiRi Ishkuka game loop crashed")
            if token == self.token:
                self._settle()
                self._finish("cancelled", None, "platform_problem",
                             "Cancelled because of an unexpected platform problem. No result was recorded.")
                await self._send_state()
        finally:
            if token == self.token:
                await self._release_if_idle()  # a detached game that has ended frees its resources

    async def _ishkuka_human_turn(self, token):
        color = 1 - self.shiri_color
        while token == self.token and self.status == "ongoing" and self._ishk_mover() == color:
            self.isr_wake.clear()
            try:
                await asyncio.wait_for(self.isr_wake.wait(), max(0.0, self.clocks[color] - self._spent()))
            except asyncio.TimeoutError:
                if token == self.token and self.status == "ongoing":
                    self._flag(color)
                return

    async def _ishkuka_shiri_turn(self, token):
        color = self.shiri_color
        budget = min(self.budget_override if self.budget_override is not None else self.thinking,
                     max(0.2, self.clocks[color] / 2))
        board = ishkuka_engine.loads(ishkuka_engine.dumps(self.ishk))  # private copy for the worker thread
        call = functools.partial(_search, self.bot, board, budget, len(self.moves))
        uci = await asyncio.get_running_loop().run_in_executor(_SEARCH_EXECUTOR, call)
        if token != self.token:
            return
        if not await self._hold_and_charge(color, token, self.move_pause):
            return
        self.clocks[color] += self.increment
        ok, err = ishkuka_engine.apply_move(self.ishk, uci)
        if not ok:
            raise RuntimeError(f"ShiRi returned an illegal Ishkuka move {uci!r}: {err}")
        self._ishkuka_moved(uci)

    async def _ishkuka_human_move(self, move):
        if self.game_type != GAME_ISHKUKA or self.status != "ongoing" or self.ishk is None:
            return
        color = 1 - self.shiri_color
        if self._ishk_mover() != color:
            await self._send_json({"type": "error", "message": "It is not your turn."})
            return
        if self._spent() >= self.clocks[color]:
            self._flag(color)
            self.isr_wake.set()
            return
        ok, err = ishkuka_engine.apply_move(self.ishk, move) if isinstance(move, str) else (False, "Illegal move.")
        if not ok:
            await self._send_json({"type": "error", "message": err})
            await self._send_state()
            return
        now = time.monotonic()
        self.clocks[color] = max(0.0, self.clocks[color] - self._spent()) + self.increment
        self.clock_color = None
        self.turn_ended = now   # ShiRi's clock starts at exactly this instant
        self._ishkuka_moved(move)
        self.isr_wake.set()
        await self._send_state()

    def _ishkuka_moved(self, move):
        """After an applied move: end the game, or start the next side's clock."""
        self.moves.append(move)
        self.last_move = move
        res = self.ishk["result"]
        if res:
            winner = res["winner"]
            outcome = DRAW if winner is None else (WHITE if winner == ishkuka_engine.WHITE else BLACK)
            self._finish("finished", outcome, res["reason"])
        elif len(self.moves) >= self.max_plies:
            self._finish("finished", DRAW, "max_length",
                         f"Draw: the game reached the maximum length of {self.max_plies} moves.")
        else:
            self._start_clock(self._ishk_mover(), at=self.turn_ended)

    async def _send_ishkuka_state(self):
        running = self.clock_color if self.status == "ongoing" else None
        human = 1 - self.shiri_color
        view = ishkuka_engine.client_view(self.ishk)
        if self.status != "ongoing":
            view["moves"] = []
        await self._send_json({
            "type": "game_state",
            "game_type": self.game_type,
            "ishkuka": view,
            "last_move": self.last_move,
            "turn": _COLOR_NAME[self._ishk_mover()],
            "moves": self.moves,
            "status": self.status,
            "result": None if self.result is None else _RESULT_TEXT[self.result],
            "reason": self.reason,
            "message": self.message,
            "model_name": self.ctx.name,
            "model_color": _COLOR_NAME[human],
            "human_color": _COLOR_NAME[human],
            "shiri_color": _COLOR_NAME[self.shiri_color],
            "thinking": self.thinking,
            "model_thinking": self.model_thinking,
            "base_minutes": self.base_minutes,
            "increment": self.increment,
            "white_time": round(self.clocks[WHITE], 3),
            "black_time": round(self.clocks[BLACK], 3),
            "clock_active": None if running is None else _COLOR_NAME[running],
            "turn_elapsed": round(self._spent(), 3) if running is not None else 0,
            "thinking_side": None if running is None else ("shiri" if running == self.shiri_color else "human"),
            "phase": None,
        })

    # ------------------------------------------------------------------- Israelis (human vs ShiRi)
    def _eng(self):
        """The rules engine of the running Israelis-family game (same action API)."""
        return holdem_engine if self.game_type == GAME_ISRAELIS_HOLDEM else isr_engine

    def _isr_undealt_phase(self) -> str:
        return "deal" if self.game_type == GAME_ISRAELIS_HOLDEM else "selection"

    def _isr_mover(self) -> int:
        return WHITE if self.isr["turn"] == isr_engine.WHITE else BLACK

    async def _israelis_loop(self, token):
        try:
            await self._send_state()
            while token == self.token and self.status == "ongoing":
                if self.isr["phase"] == self._isr_undealt_phase():
                    await self._israelis_draft(token)
                elif self._isr_mover() == self.shiri_color:
                    await self._israelis_shiri_turn(token)
                elif self.isr_model:
                    await self._israelis_model_turn(token)
                else:
                    await self._israelis_human_turn(token)
                if token != self.token:
                    return
                if self.status == "ongoing" and self.isr["result"]:
                    # A draw settled by the last Done / blocked tile (a round with no step played).
                    self._settle()
                    self._finish_israelis(self._isr_mover())
                if self.status == "ongoing" and self.isr["turns"] >= self.max_plies:
                    self._settle()
                    self._finish("finished", DRAW, "max_length",
                                 f"Draw: the game reached the maximum length of {self.max_plies} turns.")
                self._isr_start_next_clock()
                await self._send_state()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ShiRi Israelis game loop crashed")
            if token == self.token:
                self._settle()
                self._finish("cancelled", None, "platform_problem",
                             "Cancelled because of an unexpected platform problem. No result was recorded.")
                await self._send_state()
        finally:
            if token == self.token:
                await self._release_if_idle()  # a detached game that has ended frees its resources

    def _isr_start_next_clock(self):
        """After a turn ends, start the next mover's clock at once, so the very state message that
        announces the turn change already carries a running clock (no clock runs during Selection)."""
        if self.status == "ongoing" and self.clock_color is None and self.isr["phase"] == "play" \
                and self.turn_ended is not None:
            self._start_clock(self._isr_mover(), at=self.turn_ended)

    async def _israelis_draft(self, token):
        """Random tile draft for both sides; the page asks with ``draft_auto`` (or we go after 1.5 s)."""
        self.isr_wake.clear()
        if self.isr["phase"] == self._isr_undealt_phase() and not getattr(self, "_isr_draft_asked", False):
            try:
                await asyncio.wait_for(self.isr_wake.wait(), 1.5)
            except asyncio.TimeoutError:
                pass
        self._isr_draft_asked = False
        if token != self.token or self.status != "ongoing":
            return
        self.isr_events += self._eng().draft_auto(self.isr)  # server-random; hold'em keeps the d: events server-side
        self.turn_ended = time.monotonic()
        self._start_clock(self._isr_mover(), at=self.turn_ended)

    async def _israelis_human_turn(self, token):
        color = 1 - self.shiri_color
        if self.clock_color is None:
            self._start_clock(color, at=self.turn_ended)
        while token == self.token and self.status == "ongoing" and self.isr["phase"] == "play" \
                and self._isr_mover() == color:
            self.isr_wake.clear()
            left = self.clocks[color] - self._spent() + self._until_clock_start()
            try:
                await asyncio.wait_for(self.isr_wake.wait(), max(0.0, left))
            except asyncio.TimeoutError:
                if token == self.token and self.status == "ongoing":
                    self._flag(color)
                return

    async def _israelis_model_turn(self, token):
        """The user's fighter plays one whole turn (tile, each move); Done is pressed automatically.
        Same timeouts / forfeits as ``_model_turn``. The fighter reads the full state on the server; in
        Hold'em it is only ever given the mover's own hand."""
        ctx = self.ctx
        color = 1 - self.shiri_color
        site = _ISR_COLOR[color]
        if self.clock_color is None:
            self._start_clock(color, at=self.turn_ended)
        limit = _FIGHTER_TIMEOUT
        turns0 = self.isr["turns"]  # a blocked tile ends the turn by itself (the count changes)
        left = self.clocks[color] - self._spent() + self._until_clock_start()
        clock_limited = left <= limit
        fut = asyncio.get_running_loop().run_in_executor(_MODEL_EXECUTOR, _call_turn, ctx, self.game_type, self.isr)
        try:
            actions = await asyncio.wait_for(fut, max(0.0, min(limit, left)))
        except asyncio.TimeoutError:
            if token == self.token:
                if clock_limited:
                    self._flag(color)
                else:
                    self._forfeit("forfeit_timeout", f"{ctx.name} forfeited: it did not answer in time.")
            return
        if token != self.token:
            return
        if not actions:
            self._forfeit("forfeit_no_move", f"{ctx.name} forfeited: it returned no move.")
            return
        for act in actions:
            if act[0] == "done":
                continue  # pressed below, after the pace wait
            ok, err, events = self._eng().perform(self.isr, site, act[0], act[1])
            if not ok:
                self._forfeit("forfeit_illegal_move", f"{ctx.name} forfeited: it played an illegal move ({act[1]}).")
                return
            self.isr_events += events
            if self.isr["result"]:
                self._settle()
                self._finish_israelis(color)
                return
            await self._send_state()
            if token != self.token:
                return
        # AI thinking time = target pace for the whole turn (as in Lobby games); then Done.
        target = max(self.model_thinking * self.pace_scale, self.move_pause)
        if not await self._hold_and_charge(color, token, target):
            return
        self.clocks[color] += self.increment
        if self.isr["turns"] == turns0:
            ok, err, events = self._eng().perform(self.isr, site, "done")
            if not ok:
                raise RuntimeError(f"Israelis auto-Done failed for the model: {err}")
            self.isr_events += events
        self.turn_ended = time.monotonic()

    async def _israelis_human_action(self, kind, data):
        if self.game_type not in _ISR_TYPES or self.status != "ongoing" or self.isr is None:
            return
        if self.isr_model and kind != "draft_auto":
            await self._send_json({"type": "error", "message": "Your model plays this game."})
            return
        if kind == "draft_auto":
            self._isr_draft_asked = True
            self.isr_wake.set()
            return
        color = 1 - self.shiri_color
        if self.isr["phase"] != "play" or self._isr_mover() != color:
            await self._send_json({"type": "error", "message": "It is not your turn."})
            return
        if kind in ("done", "undo") and self._spent() >= self.clocks[color]:
            self._flag(color)
            self.isr_wake.set()
            return
        if kind == "undo":
            await self._israelis_undo(color)
            return
        turns0 = self.isr["turns"]
        ok, err, events = self._eng().perform(self.isr, _ISR_COLOR[color], kind, data)
        if not ok:
            await self._send_json({"type": "error", "message": err})
            await self._send_state()
            return
        self.isr_events += events
        if self.isr["result"]:
            self._settle()
            self._finish_israelis(color)
        elif self.isr["turns"] != turns0:  # Done, or a tile whose rest was blocked
            now = time.monotonic()
            self.clocks[color] = max(0.0, self.clocks[color] - max(0.0, now - self.turn_started)) + self.increment
            self.clock_color = None
            self.turn_ended = now   # ShiRi's clock starts at exactly this instant
            self._isr_start_next_clock()
        self.isr_wake.set()
        await self._send_state()

    def _isr_undo_by(self):
        """Site colour ('w' / 'b') whose Back works now: the human, during their own turn and before
        Done, once they have played a tile or a step. ShiRi's moves are never taken back."""
        human = _ISR_COLOR[1 - self.shiri_color]
        if (self.status != "ongoing" or self.isr is None or self.isr_model or self.isr["result"]
                or self.isr["phase"] != "play" or self._isr_mover() == self.shiri_color):
            return None
        last = self._eng().last_move_event(self.isr_events)
        return human if last and last[1] == human else None

    async def _israelis_undo(self, color):
        """Back: take back the human's last tile / step of the running turn (the clock keeps running)."""
        human = _ISR_COLOR[color]
        if self._isr_undo_by() != human:
            await self._send_json({"type": "error", "message": "There is no move to take back."})
            await self._send_state()
            return
        eng = self._eng()
        game = SimpleNamespace(is_finished=False, move_list=list(self.isr_events), current_fen=eng.dumps(self.isr))
        ok, err = eng.undo_last_move(game, human)
        if not ok:
            await self._send_json({"type": "error", "message": err})
            await self._send_state()
            return
        self.isr = eng.loads(game.current_fen)
        self.isr_events = game.move_list
        self.isr_wake.set()
        await self._send_state()

    async def _israelis_shiri_turn(self, token):
        color = self.shiri_color
        if self.clock_color is None:
            self._start_clock(color, at=self.turn_ended)
        budget = min(self.budget_override if self.budget_override is not None else self.thinking,
                     max(0.2, self.clocks[color] / 2))
        site = _ISR_COLOR[color]
        if self.game_type == GAME_ISRAELIS_HOLDEM:
            board = holdem_engine.view_for(self.isr, site)  # ShiRi sees only its own redacted view
        else:
            board = isr_engine.copy_state(self.isr)   # private copy for the worker thread
        call = functools.partial(_search, self.bot, board, budget, self.isr["turns"])
        uci = await asyncio.get_running_loop().run_in_executor(_SEARCH_EXECUTOR, call)
        if token != self.token:
            return
        if not await self._hold_and_charge(color, token, self.move_pause):
            return
        self.clocks[color] += self.increment
        # No clock runs while ShiRi's tile is shown step by step on the board.
        site = _ISR_COLOR[color]
        turns0 = self.isr["turns"]
        tile, _, steps = (uci or "").partition(":")
        actions = [("play_tile", {"tile": tile})]
        for part in filter(None, steps.split(",")):
            frm, _, to = part.partition("/")
            actions.append(("move", {"from": frm, "to": to}))
        for kind, data in actions:
            ok, err, events = self._eng().perform(self.isr, site, kind, data)
            if not ok:
                raise RuntimeError(f"ShiRi returned an illegal Israelis turn {uci!r}: {err}")
            self.isr_events += events
            if self.isr["result"]:
                self._finish_israelis(color)
                return
            await self._send_state()
            await asyncio.sleep(self.move_pause)
            if token != self.token:
                return
        ok, err, events = (True, "", []) if self.isr["turns"] != turns0 else \
            self._eng().perform(self.isr, site, "done")
        if not ok:
            raise RuntimeError(f"ShiRi returned an incomplete Israelis turn {uci!r}: {err}")
        self.isr_events += events
        self.turn_ended = time.monotonic()

    def _finish_israelis(self, mover):
        res = self.isr["result"]
        who = "ShiRi" if mover == self.shiri_color else self.ctx.name
        message = _ISR_REASON_TEXT.get(res["reason"], "").format(who=who)
        winner = res.get("winner")
        outcome = DRAW if winner is None else (WHITE if winner == isr_engine.WHITE else BLACK)
        self._finish("finished", outcome, res["reason"], message)

    async def _send_israelis_state(self, phase=None):
        ongoing = self.status == "ongoing"
        running = self.clock_color if ongoing else None
        human = 1 - self.shiri_color
        holdem = self.game_type == GAME_ISRAELIS_HOLDEM
        if holdem:
            # The human sees their own hand; when the user's model plays, nobody's hand is shown
            # (the owner must not see it). The full state / fen / deal events never leave the server.
            viewer = None if self.isr_model else _ISR_COLOR[human]
            view = holdem_engine.view_for(self.isr, viewer)
            fen = ""
            events = holdem_engine.public_events(self.isr_events)
        else:
            view = isr_engine.client_view(self.isr)
            fen = isr_engine.dumps(self.isr)
            events = self.isr_events
        view["undo_by"] = self._isr_undo_by()
        await self._send_json({
            "type": "game_state",
            "game_type": self.game_type,
            "israelis": view,
            "fen": fen,
            "last_move": events[-1] if events else None,
            "turn": _COLOR_NAME[self._isr_mover()],
            "moves": events,
            "status": self.status,
            "result": None if self.result is None else _RESULT_TEXT[self.result],
            "reason": self.reason,
            "message": self.message,
            "model_name": self.ctx.name,
            "model_color": _COLOR_NAME[human],
            "human_color": _COLOR_NAME[human],
            "shiri_color": _COLOR_NAME[self.shiri_color],
            "thinking": self.thinking,
            "model_thinking": self.model_thinking,
            "base_minutes": self.base_minutes,
            "increment": self.increment,
            "white_time": round(self.clocks[WHITE], 3),
            "black_time": round(self.clocks[BLACK], 3),
            "clock_active": None if running is None else _COLOR_NAME[running],
            "turn_elapsed": round(self._spent(), 3) if running is not None else 0,
            "clock_delay": round(self._until_clock_start(), 3) if running is not None else 0,
            "thinking_side": (None if running is None else (
                "shiri" if running == self.shiri_color else ("model" if self.isr_model else "human"))),
            "israelis_player": "model" if self.isr_model else "human",
            "phase": phase if ongoing else None,
        })
