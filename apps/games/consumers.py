import asyncio
import json
import logging
import random
import time
from datetime import timedelta

from django.db import transaction


import chess
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from apps.tournaments.models import Tournament

log = logging.getLogger(__name__)

# Client actions of an Israelis turn (validated by apps.games.israelis_engine).
ISRAELIS_ACTIONS = {"draft_auto", "select_tile", "play_tile", "move", "done", "undo"}
# Israelis and Israelis Hold'em share the table / bot-loop code; Hold'em views are private.
ISRAELIS_FAMILY = ("israelis", "israelis_holdem")


# ── Repo validation ────────────────────────────────────────────────────────
def has_repo_for_game_type(user, game_type: str) -> bool:
    """Return True if *user* has a non-empty HF model repo for *game_type*.

    Uses ``UserGameModel.hf_model_repo_id`` (the canonical per-game field)
    plus the legacy ``CustomUser.hf_model_repo_id`` fallback for chess.
    Chess, breakthrough and israelis require a submitted repo to create or join AI games.
    Israelis human tables (Human vs Human) need none — callers skip this check for them.
    """
    try:
        from apps.users.models import UserGameModel
        gm = UserGameModel.objects.get(user=user, game_type=game_type)
        return bool(gm.hf_model_repo_id and gm.hf_model_repo_id.strip())
    except Exception:
        pass
    # Legacy fallback: chess repo on the user object itself
    if game_type == "chess":
        legacy = getattr(user, "hf_model_repo_id", "") or ""
        return bool(legacy.strip())
    return False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  In‑memory matchmaking queues (per time‑control)
#  Production: move to Redis sorted sets.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_queues: dict[str, list[dict]] = {}

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  In‑memory spectator count per game
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_spectator_counts: dict[int, int] = {}
# Each entry: {"channel": channel_name, "user_id": int, "username": str}

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Ready tracking for casual game start
#  game_id -> set of user PKs who clicked Start
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_game_ready_players: dict[int, set] = {}

VALID_TIME_CONTROLS = {"1+0", "1+1", "2+0", "2+1", "3+0", "3+1"}


def _prewarm_user_models_sync(user_pk) -> None:
    """Load this user's sandbox worker(s) so their first move is never a cold start.

    Runs in a plain worker thread. Never raises.
    """
    from django.db import connection
    try:
        from apps.users.models import UserGameModel
        from .local_inference import prewarm_local
        for gm in UserGameModel.objects.filter(user_id=user_pk):
            repo = (getattr(gm, "hf_model_repo_id", "") or "").strip()
            if not repo:
                continue
            t0 = time.monotonic()
            ok = prewarm_local(user_pk, gm.game_type, repo_id=repo)
            log.info("[prewarm] user=%s game_type=%s repo=%s ok=%s in %.2fs (lobby/page warm-up)",
                     user_pk, gm.game_type, repo, ok, time.monotonic() - t0)
    except Exception:
        log.warning("[prewarm] user=%s warm-up failed", user_pk, exc_info=True)
    finally:
        connection.close()


class LobbyConsumer(AsyncWebsocketConsumer):
    """
    Lobby WebSocket — handles:
      • live player / spectator count
      • tournament player‑count broadcasts
      • quick‑pair matchmaking queue
    """

    GROUP = "lobby"

    async def connect(self):
        self.user = self.scope.get("user")
        if getattr(self.user, "is_authenticated", False) and getattr(self.user, "is_guest", False) \
                and not getattr(self.user, "is_instant_guest", False):
            self.GROUP = "lobby_guest"  # guests never see, or are seen by, the registered lobby
        username = getattr(self.user, "username", "anonymous")
        log.info("[LOBBY CONNECT]  user=%s channel=%s", username, self.channel_name)
        await self.channel_layer.group_add(self.GROUP, self.channel_name)
        await self.accept()
        if getattr(self.user, "is_instant_guest", False):
            from . import instant_runtime
            instant_runtime.ensure_running()  # an instant guest in the lobby keeps the instant sweep alive
        counts = await self._tournament_counts()
        await self.send(text_data=json.dumps({
            "type": "tournament_counts",
            "counts": counts,
        }))
        # Load the player's model while they browse the lobby, long before any game.
        if self.user and not self.user.is_anonymous:
            asyncio.ensure_future(database_sync_to_async(
                _prewarm_user_models_sync, thread_sensitive=False,
            )(self.user.pk))

    async def disconnect(self, close_code):
        username = getattr(self.user, "username", "anonymous") if hasattr(self, "user") else "unknown"
        log.info("[LOBBY DISCONNECT] user=%s channel=%s close_code=%s", username, self.channel_name, close_code)
        self._remove_from_all_queues()
        await self.channel_layer.group_discard(self.GROUP, self.channel_name)

    # ── Incoming messages ──────────────────────
    async def receive(self, text_data=None, bytes_data=None):
        data = json.loads(text_data)
        action = data.get("action")

        if action == "queue":
            await self._handle_queue(data)
        elif action == "cancel_queue":
            await self._handle_cancel(data)
        elif action == "request_counts":
            counts = await self._tournament_counts()
            await self.send(text_data=json.dumps({
                "type": "tournament_counts",
                "counts": counts,
            }))

    # ── Queue logic ────────────────────────────
    async def _handle_queue(self, data):
        tc = data.get("time_control", "3+1")
        if tc not in VALID_TIME_CONTROLS:
            tc = "3+1"

        if not self.user or self.user.is_anonymous:
            await self.send(text_data=json.dumps({
                "type": "error", "message": "Login required.",
            }))
            return

        # ── Rated-game model-lock check ────────────
        # The client sends their HF token so we can verify the model
        # commit hasn't changed since they were locked at 30 games.
        hf_token = data.get("hf_token", "")
        game_type = data.get("game_type", "chess")
        if game_type in ("israelis", "israelis_holdem"):
            tc = "10+0"  # Israelis games are always 10 minutes, no increment
        guest = bool(getattr(self.user, "is_guest", False))
        if guest:
            # Guests play unrated: no rating-lock check, no HF token, own queue.
            if game_type not in ("chess", "breakthrough", "israelis", "israelis_holdem"):
                game_type = "chess"
            allowed, reason = True, ""
        else:
            allowed, reason = await self._check_rated_permission(hf_token, game_type=game_type)
        if not allowed:
            await self.send(text_data=json.dumps({
                "type": "error", "message": reason,
            }))
            return

        # ── Repo gate: block users without a model for this game type ──────
        repo_ok = await database_sync_to_async(has_repo_for_game_type)(self.user, game_type)
        if not repo_ok:
            log.warning(
                "BLOCKED no repo: user=%s game_type=%s — refusing queue entry",
                self.user.username, game_type,
            )
            await self.send(text_data=json.dumps({
                "type": "error",
                "message": (
                    f"Missing {game_type} repo. "
                    "Upload your Artificial Gladiator to Hugging Face first."
                ),
            }))
            return

        # Snapshot the latest commit so we can lock it at game 30
        if hf_token and not guest:
            await self._snapshot_commit(hf_token, game_type=game_type)

        if guest:
            from apps.users.guests import guest_snapshot_block
            wait = await database_sync_to_async(guest_snapshot_block)(self.user, game_type)
            if wait:
                await self.send(text_data=json.dumps({"type": "error", "message": wait}))
                return

        qkey = f"guest:{game_type}:{tc}" if guest else tc
        queue = _queues.setdefault(qkey, [])

        # Don't double‑queue
        if any(e["user_id"] == self.user.id for e in queue):
            await self.send(text_data=json.dumps({
                "type": "queued", "time_control": tc,
                "position": next(
                    i + 1 for i, e in enumerate(queue)
                    if e["user_id"] == self.user.id
                ),
            }))
            return

        entry = {
            "channel": self.channel_name,
            "user_id": self.user.id,
            "username": self.user.username,
            "guest": guest,
            "game_type": game_type,
        }

        # Try to match with someone waiting
        if queue:
            opponent = queue.pop(0)
            if opponent["user_id"] == self.user.id:
                # Edge case — same user in two tabs
                queue.append(entry)
                return

            # Create game with random colour assignment
            game = await self._create_game(
                entry, opponent, tc
            )

            match_msg = {
                "type": "matched",
                "game_id": game["id"],
                "time_control": tc,
            }
            # Notify both players
            await self.send(text_data=json.dumps({
                **match_msg,
                "opponent": opponent["username"],
                "color": game["your_color"],
            }))
            await self.channel_layer.send(opponent["channel"], {
                "type": "match.found",
                "data": {
                    **match_msg,
                    "opponent": entry["username"],
                    "color": game["opp_color"],
                },
            })

            # Broadcast updated queue size
            await self._broadcast_queue_size(tc, qkey)
        else:
            queue.append(entry)
            await self.send(text_data=json.dumps({
                "type": "queued", "time_control": tc, "position": len(queue),
            }))
            await self._broadcast_queue_size(tc, qkey)

    async def _handle_cancel(self, data):
        tc = data.get("time_control")
        if tc and tc in _queues:
            _queues[tc] = [
                e for e in _queues[tc]
                if e["channel"] != self.channel_name
            ]
            await self.send(text_data=json.dumps({"type": "queue_cancelled"}))
            await self._broadcast_queue_size(tc)
        else:
            self._remove_from_all_queues()
            await self.send(text_data=json.dumps({"type": "queue_cancelled"}))

    def _remove_from_all_queues(self):
        for tc in list(_queues.keys()):
            _queues[tc] = [
                e for e in _queues[tc]
                if e["channel"] != self.channel_name
            ]

    # ── DB helpers ─────────────────────────────
    @database_sync_to_async
    def _check_rated_permission(self, hf_token: str, game_type: str = "chess") -> tuple[bool, str]:
        """Check whether this user may enter a rated queue."""
        from apps.users.rating_lock import can_play_rated_game

        self.user.refresh_from_db()
        return can_play_rated_game(self.user, hf_token, game_type=game_type)

    @database_sync_to_async
    def _snapshot_commit(self, hf_token: str, game_type: str = "chess") -> None:
        """Save the latest commit SHA as last_known_commit_id for future locking."""
        from apps.users.rating_lock import get_latest_commit_id
        from apps.users.models import UserGameModel

        self.user.refresh_from_db()
        try:
            gm = UserGameModel.objects.get(user=self.user, game_type=game_type)
            repo_id = gm.hf_model_repo_id
        except UserGameModel.DoesNotExist:
            gm = None
            repo_id = self.user.hf_model_repo_id

        commit = get_latest_commit_id(repo_id, hf_token)
        if gm:
            if commit and commit != gm.last_known_commit_id:
                gm.last_known_commit_id = commit
                gm.save(update_fields=["last_known_commit_id"])
        else:
            if commit and commit != self.user.last_known_commit_id:
                self.user.last_known_commit_id = commit
                self.user.save(update_fields=["last_known_commit_id"])

    @database_sync_to_async
    def _create_game(self, entry, opponent, tc):
        from .models import Game

        if random.random() < 0.5:
            white_id, black_id = entry["user_id"], opponent["user_id"]
            your_color, opp_color = "white", "black"
        else:
            white_id, black_id = opponent["user_id"], entry["user_id"]
            your_color, opp_color = "black", "white"

        # Parse time control to set correct initial clocks
        parts = tc.split("+")
        base_sec = int(parts[0]) * 60 if parts else 180
        inc = int(parts[1]) if len(parts) > 1 else 0

        guest_fields = {}
        if entry.get("guest"):
            from . import breakthrough_engine as bt
            from . import israelis_engine as isr
            from . import israelis_holdem_engine as holdem
            game_type = entry.get("game_type", "chess")
            starting = {"breakthrough": bt.STARTING_FEN, "israelis": isr.AI_STARTING_FEN,
                        "israelis_holdem": holdem.AI_STARTING_FEN}
            guest_fields = {
                "is_guest_game": True,
                "game_type": game_type,
                "current_fen": starting.get(game_type, chess.STARTING_FEN),
            }

        game = Game.objects.create(
            white_id=white_id,
            black_id=black_id,
            time_control=tc,
            white_time=float(base_sec),
            black_time=float(base_sec),
            increment=inc,
            status=Game.Status.WAITING,
            ai_thinking_seconds=1.0,
            **guest_fields,
        )
        return {
            "id": game.pk,
            "your_color": your_color,
            "opp_color": opp_color,
        }

    @database_sync_to_async
    def _tournament_counts(self):
        result = {}
        for t in Tournament.objects.filter(
            status__in=[Tournament.Status.OPEN, Tournament.Status.FULL,
                        Tournament.Status.ONGOING],
        ):
            result[t.id] = {
                "count": t.participant_count,
                "capacity": t.capacity,
                "status": t.status,
            }
        return result

    # ── Broadcast helpers ──────────────────────
    async def _broadcast_queue_size(self, tc, qkey=None):
        size = len(_queues.get(qkey or tc, []))
        await self.channel_layer.group_send(self.GROUP, {
            "type": "queue.size",
            "data": {"time_control": tc, "size": size},
        })

    # ── Group message handlers ─────────────────
    async def lobby_update(self, event):
        await self.send(text_data=json.dumps(event["data"]))

    async def queue_size(self, event):
        await self.send(text_data=json.dumps({
            "type": "queue_size",
            **event["data"],
        }))

    async def tournament_count(self, event):
        await self.send(text_data=json.dumps({
            "type": "tournament_count",
            **event["data"],
        }))

    async def match_found(self, event):
        """Direct channel send from matcher to the waiting player."""
        await self.send(text_data=json.dumps(event["data"]))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  GameConsumer — server‑validated chess moves
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
class _GameAccessMixin:
    """Guest-game isolation shared by the game and spectate consumers."""

    @database_sync_to_async
    def _can_view_game(self):
        from apps.users.guests import can_view_game
        from .models import Game

        try:
            game = Game.objects.only("white_id", "black_id", "is_guest_game", "is_instant_game").get(pk=self.game_id)
        except Game.DoesNotExist:
            return True  # the normal "game not found" state is shown instead
        return can_view_game(self.user, game)

    @database_sync_to_async
    def _is_guest_game(self):
        from .models import Game

        return Game.objects.filter(pk=self.game_id, is_guest_game=True).exists()

    @database_sync_to_async
    def _is_instant_game(self):
        from .models import Game

        return Game.objects.filter(pk=self.game_id, is_instant_game=True).exists()

    async def _lobby_group(self):
        if getattr(self, "_lobby_group_name", None) is None:
            self._lobby_group_name = "lobby_guest" if await self._is_guest_game() else "lobby"
        return self._lobby_group_name

    async def _is_instant(self):
        if getattr(self, "_instant_game_cache", None) is None:
            self._instant_game_cache = await self._is_instant_game()
        return self._instant_game_cache

    async def _lobby_send(self, message):
        """Send a lobby update; instant games go to every lobby that lists them, others to their usual group."""
        if await self._is_instant():
            from .instant_lobby import LOBBY_GROUPS

            groups = LOBBY_GROUPS
        else:
            groups = (await self._lobby_group(),)
        for group in groups:
            await self.channel_layer.group_send(group, message)


class GameConsumer(_GameAccessMixin, AsyncWebsocketConsumer):
    """
    Real‑time game WebSocket.

    Every move is validated server‑side using python‑chess.
    The server is the single source of truth for:
        • board position (FEN)
        • clocks (white_time, black_time)
        • game outcome

    Client messages:
        {"type": "move", "uci": "e2e4", "clock": 178.5}
        {"type": "resign"}
        {"type": "request_state"}

    Server broadcasts:
        {"type": "game_state", fen, last_move, white_time, black_time, turn, status, …}
        {"type": "game_over", result, winner, reason}
        {"type": "armageddon", game_id, white, black, white_time, black_time}
        {"type": "error", message}
    """

    async def connect(self):
        self.game_id = int(self.scope["url_route"]["kwargs"]["game_id"])
        self.group_name = f"game_{self.game_id}"
        self.user = self.scope.get("user")
        if not await self._can_view_game():
            self._rejected = True
            await self.close(code=4403)
            return
        username = getattr(self.user, "username", "anonymous")
        log.info(
            "[CONNECT] game=%s user=%s channel=%s",
            self.game_id, username, self.channel_name,
        )
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        # ── Repo gate: block players who lack a model for this game type ───
        # We read game_type from the DB here (cheap single-field query).
        # Spectators are always allowed through — only block if the
        # connecting user is an actual player in this game.
        if self.user and not self.user.is_anonymous:
            game_type_for_check = await self._get_game_type()
            is_player = await self._user_is_player()
            if is_player and await self._needs_model():
                repo_ok = await database_sync_to_async(has_repo_for_game_type)(
                    self.user, game_type_for_check
                )
                if not repo_ok:
                    log.warning(
                        "BLOCKED no repo: user=%s game=%s game_type=%s — closing WS",
                        self.user.username, self.game_id, game_type_for_check,
                    )
                    await self.send(text_data=json.dumps({
                        "type": "error",
                        "message": (
                            f"Missing {game_type_for_check} repo. "
                            "Upload your Artificial Gladiator to Hugging Face first."
                        ),
                    }))
                    await self.close(code=4003)
                    return

        # Log model cache status for this user
        await self._log_model_cache_status()

        # Warm this player's sandbox worker in the background (fire-and-forget) so the
        # model is already loaded by the time both players click Start.
        if self.user and not self.user.is_anonymous:
            self._prewarm_task = asyncio.ensure_future(self._prewarm_workers_both_if_waiting())

        # Push full game state on connect: this user's own view to this user only; the group
        # only ever gets the public view (a Hold'em hand never goes through the channel layer).
        state = await self._get_game_state()
        await self.send(text_data=json.dumps(state))
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_state",
            "data": await self._get_game_state(public=True),
        })

        if await self._tracks_presence():
            await self._instant_on_connect()

    async def _tracks_presence(self) -> bool:
        """Instant games and Israelis / Hold'em human tables: a player who leaves starts the
        20-second countdown shown to the other player."""
        if await self._is_instant():
            return True
        return await self._is_israelis() and not await self._needs_model()

    async def disconnect(self, close_code):
        if getattr(self, "_rejected", False):
            return
        instant_left = False
        if getattr(self, "_instant_counted", False):
            from . import instant_runtime
            instant_runtime.leave(self.game_id, self.user.pk)
            self._instant_counted = False
            instant_left = True
        username = getattr(self.user, "username", "anonymous") if hasattr(self, "user") else "unknown"
        log.info(
            "[DISCONNECT] game=%s user=%s channel=%s close_code=%s",
            getattr(self, "game_id", "?"), username, self.channel_name, close_code,
        )
        # Remove from ready set so a reconnect requires re-confirming
        game_id = getattr(self, 'game_id', None)
        if game_id and hasattr(self, 'user') and self.user and not self.user.is_anonymous:
            ready_set = _game_ready_players.get(game_id)
            if ready_set:
                ready_set.discard(self.user.pk)
            # If the game is still WAITING and this user was the joiner, revert their slot
            await self._maybe_revert_joiner_slot()
        await self.channel_layer.group_discard(self.group_name, self.channel_name)
        if instant_left:
            await self._instant_on_leave()

    @database_sync_to_async
    def _log_model_cache_status(self):
        """Log whether this user's model is cached and ready to play."""
        if not self.user or self.user.is_anonymous:
            return
        try:
            from apps.users.models import UserGameModel
            import os
            game_models = UserGameModel.objects.filter(user=self.user)
            if not game_models.exists():
                log.warning(
                    "[WARN] CONNECT game=%s user=%s — no UserGameModel found (no AI model configured)",
                    self.game_id, self.user.username,
                )
                return
            for gm in game_models:
                if gm.cached_path and os.path.exists(gm.cached_path):
                    log.info(
                        "[OK] CONNECT game=%s user=%s game_type=%s — model ready at %s",
                        self.game_id, self.user.username, gm.game_type, gm.cached_path,
                    )
                elif gm.cached_path:
                    log.warning(
                        "[WARN] CONNECT game=%s user=%s game_type=%s — cached_path set but file MISSING: %s",
                        self.game_id, self.user.username, gm.game_type, gm.cached_path,
                    )
                else:
                    log.warning(
                        "[WARN] CONNECT game=%s user=%s game_type=%s — no cached model (status=%s)",
                        self.game_id, self.user.username, gm.game_type, gm.verification_status,
                    )
        except Exception:
            log.exception("[ERROR] _log_model_cache_status failed for user=%s", self.user.username)

    @database_sync_to_async
    def _maybe_revert_joiner_slot(self):
        """Revert the joiner's DB slot if the game is still WAITING and they are not the host."""
        from .models import Game
        from .views import _broadcast_lobby_update
        try:
            game = Game.objects.select_related("white", "black", "host").get(pk=self.game_id)
        except Game.DoesNotExist:
            return
        if game.status != Game.Status.WAITING:
            return
        if not game.host_id:
            return
        if game.host_id == self.user.pk:
            return
        update_fields = None
        if game.white_id == self.user.pk:
            game.white = None
            update_fields = ["white"]
        elif game.black_id == self.user.pk:
            game.black = None
            update_fields = ["black"]
        if update_fields:
            game.save(update_fields=update_fields)
            log.info(
                "[DISCONNECT] game=%s user=%s reverted joiner slot",
                self.game_id, self.user.username,
            )
            _broadcast_lobby_update("update_waiting_game", game)

    async def receive(self, text_data=None, bytes_data=None):
        data = json.loads(text_data)
        msg_type = data.get("type", "")

        if msg_type in ISRAELIS_ACTIONS and await self._is_israelis():
            await self._handle_israelis(msg_type, data)
        elif msg_type == "move":
            await self._handle_move(data)
        elif msg_type == "resign":
            await self._handle_resign()
        elif msg_type == "start":
            await self._handle_start()
        elif msg_type == "request_state":
            if await self._is_israelis():
                await self._israelis_check_clock()
            state = await self._get_game_state()
            await self.send(text_data=json.dumps(state))
        else:
            await self.send(text_data=json.dumps({
                "type": "error", "message": f"Unknown message type: {msg_type}",
            }))

    # ── Move handling (the core loop) ──────────
    async def _handle_move(self, data):
        uci = data.get("uci", "")
        client_clock = data.get("clock")  # optional client-reported remaining time

        result = await self._process_move(uci, client_clock)
        if result.get("error"):
            await self.send(text_data=json.dumps({
                "type": "error", "message": result["error"],
            }))
            return

        # Broadcast new state to all spectators / players
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_state",
            "data": result["state"],
        })

        # If game ended, broadcast game_over + possibly trigger Armageddon
        if result.get("game_over"):
            await self.channel_layer.group_send(self.group_name, {
                "type": "broadcast_game_over",
                "data": result["game_over"],
            })
        if result.get("armageddon"):
            await self.channel_layer.group_send(self.group_name, {
                "type": "broadcast_armageddon",
                "data": result["armageddon"],
            })

    async def _handle_resign(self):
        result = await self._process_resign()
        if result.get("error"):
            await self.send(text_data=json.dumps({
                "type": "error", "message": result["error"],
            }))
            return
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_game_over",
            "data": result["game_over"],
        })

    async def _handle_start(self):
        """Player clicks 'Start Match'. Game begins only when BOTH players have clicked."""
        if not self.user or self.user.is_anonymous:
            await self.send(text_data=json.dumps({"type": "error", "message": "Authentication required."}))
            return

        # ── Repo gate (not for Israelis human tables: no model plays there) ──
        game_type_for_check = await self._get_game_type()
        needs_model = await self._needs_model()
        repo_ok = not needs_model or await database_sync_to_async(has_repo_for_game_type)(
            self.user, game_type_for_check
        )
        if not repo_ok:
            log.warning(
                "BLOCKED no repo at start: user=%s game=%s game_type=%s",
                self.user.username, self.game_id, game_type_for_check,
            )
            await self.send(text_data=json.dumps({
                "type": "error",
                "message": (
                    f"Missing {game_type_for_check} repo. "
                    "Upload your Artificial Gladiator to Hugging Face first."
                ),
            }))
            return

        # ── Guests start only once their pinned snapshot is ready ────────────
        from apps.users.guests import guest_snapshot_block
        wait = needs_model and await database_sync_to_async(guest_snapshot_block)(self.user, game_type_for_check)
        if wait:
            await self.send(text_data=json.dumps({"type": "error", "message": wait}))
            return

        # ── Verify user is actually a player in this game ────────────────────
        white_id, black_id = await self._get_player_ids()
        if white_id is None or black_id is None:
            await self.send(text_data=json.dumps({"type": "error", "message": "Waiting for an opponent to join."}))
            return
        if self.user.pk not in (white_id, black_id):
            await self.send(text_data=json.dumps({"type": "error", "message": "Only players in this game can start it."}))
            return

        # ── Record this player as ready ──────────────────────────────────────
        ready_set = _game_ready_players.setdefault(self.game_id, set())
        ready_set.add(self.user.pk)
        my_color = "white" if self.user.pk == white_id else "black"

        # Broadcast to group so the other player's UI updates
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_player_ready",
            "color": my_color,
        })
        # Start loading this player's model now, while we wait for the opponent.
        asyncio.ensure_future(self._prewarm_workers(only_user_pk=self.user.pk))

        # ── If both players are ready, start the game ────────────────────────
        if white_id not in ready_set or black_id not in ready_set:
            # Still waiting for the other player
            return

        # Atomically claim the start (guard against duplicate triggers)
        if _game_ready_players.pop(self.game_id, None) is None:
            return

        # First-move budget starts HERE (the moment the match is actually started),
        # so nothing that happens before the bot loop is hidden from the timer.
        self._first_turn_started = time.monotonic()
        result = await self._process_start()
        if result.get("error"):
            self._first_turn_started = None
            await self.send(text_data=json.dumps({
                "type": "error", "message": result["error"],
            }))
            return
        game_type = await self._get_game_type()
        if not needs_model:
            # Israelis human table: no bot loop. The clients ask for the random tile draft
            # (``draft_auto``) and then every turn is driven by the players.
            log.info("[GAME START] Game %s started -- type=%s -- human play", self.game_id, game_type)
        else:
            log.info("[GAME START] Game %s started -- type=%s -- launching bot loop", self.game_id, game_type)
            # Launch the bot loop NOW; lobby bookkeeping below runs concurrently with it
            # instead of delaying the first move.
            asyncio.ensure_future(self._run_bot_game_loop())
        # Broadcast updated game state to all participants
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_state",
            "data": result["state"],
        })
        # Catchphrase intro for both players; purely cosmetic, must never affect the start.
        try:
            await self.channel_layer.group_send(self.group_name, {"type": "broadcast_gladiate_intro"})
        except Exception:
            log.exception("[game %s] gladiate_intro broadcast failed", self.game_id)
        # Notify the lobby that a new live game has started.
        # Notify the lobby to remove from Open Tables and add to Ongoing Games.
        try:
            await self._lobby_send({
                "type": "lobby_update",
                "data": {
                    "type": "remove_waiting_game",
                    "game_pk": self.game_id,
                },
            })
        except Exception as exc:
            log.exception("[ERROR] [game %s] Failed to broadcast remove_waiting_game: %s", self.game_id, exc)
        try:
            game_data = await self._get_lobby_game_data()
            if game_data:
                await self._lobby_send({
                    "type": "lobby_update",
                    "data": {
                        "type": "ongoing_game_added",
                        "game": game_data,
                    },
                })
            else:
                log.warning("[WARN] [game %s] _get_lobby_game_data returned None -- skipping lobby broadcast", self.game_id)
        except Exception as exc:
            log.exception("[ERROR] [game %s] Failed to broadcast ongoing_game_added: %s", self.game_id, exc)

    # ── Instant games: start automatically once both players are connected ──
    async def _instant_on_connect(self):
        from . import instant_runtime

        instant_runtime.ensure_running()
        if not self.user or self.user.is_anonymous:
            return
        white_id, black_id = await self._get_player_ids()
        if self.user.pk not in (white_id, black_id):
            return  # spectators do not count
        instant_runtime.enter(self.game_id, self.user.pk)
        self._instant_counted = True
        here = instant_runtime.present_ids(self.game_id)
        if white_id in here and black_id in here and await self._is_instant():
            await self._instant_auto_start()
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_opponent_back",
            "data": {"type": "opponent_back", "color": "white" if self.user.pk == white_id else "black"},
        })
        other_id = black_id if self.user.pk == white_id else white_id
        left = instant_runtime.absent_seconds_left(self.game_id, other_id)
        if left is not None and await self._instant_is_ongoing():
            await self.send(text_data=json.dumps({
                "type": "opponent_left", "color": "black" if self.user.pk == white_id else "white",
                "seconds": round(left, 1),
            }))

    @database_sync_to_async
    def _instant_is_ongoing(self) -> bool:
        from .models import Game

        return Game.objects.filter(pk=self.game_id, status=Game.Status.ONGOING).exists()

    async def _instant_on_leave(self):
        """A player's last socket of an ongoing game closed (another page, or the site, was left):
        tell the opponent the game ends in ABSENT_SECONDS unless the player returns."""
        from . import instant_runtime

        if self.user.pk in instant_runtime.present_ids(self.game_id) or not await self._instant_is_ongoing():
            return
        white_id, _ = await self._get_player_ids()
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_opponent_left",
            "data": {
                "type": "opponent_left", "color": "white" if self.user.pk == white_id else "black",
                "seconds": instant_runtime.ABSENT_SECONDS,
            },
        })
        asyncio.ensure_future(self._instant_absence_timer())

    async def _instant_absence_timer(self):
        from . import instant_runtime

        await asyncio.sleep(instant_runtime.ABSENT_SECONDS + 0.5)
        try:
            await database_sync_to_async(instant_runtime.end_if_absent, thread_sensitive=False)(self.game_id)
        except Exception:
            log.exception("[game %s] ending the game of a player who left failed", self.game_id)

    async def broadcast_opponent_left(self, event):
        await self.send(text_data=json.dumps(event["data"]))

    async def broadcast_opponent_back(self, event):
        await self.send(text_data=json.dumps(event["data"]))

    async def _instant_auto_start(self):
        from . import instant_runtime

        if not await database_sync_to_async(instant_runtime.start_if_ready)(self.game_id):
            return
        log.info("[GAME START] Instant game %s started -- both players connected", self.game_id)
        # Public view to the group; each seated Hold'em player rebuilds their own view per consumer.
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_state",
            "data": await self._get_game_state(public=True),
        })
        try:
            await self.channel_layer.group_send(self.group_name, {"type": "broadcast_gladiate_intro"})
        except Exception:
            log.exception("[game %s] gladiate_intro broadcast failed", self.game_id)
        try:
            await self._lobby_send({
                "type": "lobby_update",
                "data": {"type": "remove_waiting_game", "game_pk": self.game_id},
            })
            game_data = await self._get_lobby_game_data()
            if game_data:
                await self._lobby_send({
                    "type": "lobby_update",
                    "data": {"type": "ongoing_game_added", "game": game_data},
                })
        except Exception:
            log.exception("[game %s] lobby broadcast for the instant start failed", self.game_id)

    # ── Israelis (human vs human) ──────────────
    async def _is_israelis(self) -> bool:
        if getattr(self, "_game_type_cache", None) is None:
            self._game_type_cache = await self._get_game_type()
        return self._game_type_cache in ISRAELIS_FAMILY

    async def _needs_model(self) -> bool:
        """False only for Israelis / Hold'em human tables; every other game is played by models."""
        if getattr(self, "_needs_model_cache", None) is None:
            from .models import Game
            from . import israelis_family as fam

            def load():
                game = Game.objects.only("game_type", "current_fen").filter(pk=self.game_id).first()
                return True if game is None else fam.uses_models(game)
            self._needs_model_cache = await database_sync_to_async(load)()
        return self._needs_model_cache

    async def _handle_israelis(self, action, data):
        result = await self._process_israelis(action, data)
        if result.get("error"):
            await self.send(text_data=json.dumps({"type": "error", "message": result["error"]}))
            if result.get("my_state"):
                await self.send(text_data=json.dumps(result["my_state"]))  # resync the board (own view)
            return
        if result.get("quiet"):
            return
        await self.channel_layer.group_send(self.group_name, {
            "type": "broadcast_state", "data": result["state"],
        })
        if result.get("game_over"):
            await self.channel_layer.group_send(self.group_name, {
                "type": "broadcast_game_over", "data": result["game_over"],
            })

    async def _israelis_check_clock(self):
        """Flag the side to move if its clock ran out while it did nothing (any client may ask)."""
        result = await self._process_israelis("check_clock", {})
        if result.get("game_over"):
            await self.channel_layer.group_send(self.group_name, {
                "type": "broadcast_state", "data": result["state"],
            })
            await self.channel_layer.group_send(self.group_name, {
                "type": "broadcast_game_over", "data": result["game_over"],
            })

    @staticmethod
    def _israelis_flag_if_expired(game, state, now) -> bool:
        """Charge the running clock; True if the side to move has run out of time."""
        from . import israelis_engine as isr

        if state["phase"] != "play" or state["result"] or game.last_move_at is None:
            return False
        color = state["turn"]
        left = game.white_time if color == isr.WHITE else game.black_time
        elapsed = (now - game.last_move_at).total_seconds()
        if elapsed < left:
            return False
        isr.apply_time_spent(game, color, elapsed)
        return True

    @database_sync_to_async
    def _process_israelis(self, action: str, data: dict) -> dict:
        """Validate and apply one Israelis / Hold'em action under a row lock. Return payloads.

        ``state`` is the PUBLIC view (safe for the channel group); ``my_state`` is the acting
        user's own view and goes to that user only.
        """
        from django.utils import timezone
        from .models import Game
        from . import israelis_family as fam

        with transaction.atomic():
            try:
                game = Game.objects.select_related("white", "black", "winner").select_for_update().get(pk=self.game_id)
            except Game.DoesNotExist:
                return {"error": "Game not found."}
            if not fam.is_family(game.game_type):
                return {"error": "Not an Israelis game."}
            isr = fam.engine(game.game_type)
            if fam.uses_models(game):
                # AI table / tournament game: the models play (bot loop), never the browser.
                return {"quiet": True} if action in ("check_clock", "draft_auto") else {
                    "error": "The players' AI models play this game."}
            if game.is_finished:
                return {"error": "Game is already finished.", "quiet": action == "check_clock"}
            if game.status != Game.Status.ONGOING:
                return {"quiet": True} if action == "check_clock" else {"error": "The game has not started yet."}

            now = timezone.now()
            state = isr.load(game)
            if self._israelis_flag_if_expired(game, state, now):
                game.save()
                return {"state": self._build_state(game), "game_over": self._build_game_over(game)}
            if action == "check_clock":
                return {"quiet": True}

            if not self.user or self.user.is_anonymous:
                return {"error": "Authentication required."}
            if self.user.pk == game.white_id:
                color = isr.WHITE
            elif self.user.pk == game.black_id:
                color = isr.BLACK
            else:
                return {"error": "Only the players can play in this game."}
            if action == "undo":
                ok, err = isr.undo_last_move(game, color)
                if not ok:
                    return {"error": err, "my_state": self._build_state(game, color)}
                if isr.load(game)["turns"] != state["turns"]:
                    # The reversed move had passed the turn: take back its increment; the side
                    # to move again has its clock running from now.
                    if color == isr.WHITE:
                        game.white_time = max(0.0, game.white_time - game.increment)
                    else:
                        game.black_time = max(0.0, game.black_time - game.increment)
                    game.last_move_at = now
                game.save()
                return {"state": self._build_state(game)}

            undealt = "deal" if game.game_type == "israelis_holdem" else "selection"
            if action == "draft_auto" and state["phase"] != undealt:
                return {"quiet": True}  # both clients ask; the deal happens once (row lock)

            # Hold'em: clients never pass tiles, seeds or deal events; ``draft_auto`` carries no data.
            if action == "draft_auto" and game.game_type == "israelis_holdem":
                data = {}
            ok, err = isr.make_action(game, color, action, data)
            if not ok:
                return {"error": err, "my_state": self._build_state(game, color)}

            after = isr.load(game)
            clock_start = now + timedelta(
                seconds=fam.clock_start_delay(game.game_type, state["draft_round"], after))
            if action == "draft_auto":
                game.last_move_at = clock_start  # White's clock starts once the tiles are dealt
            elif action == "done" or game.is_finished or after["turns"] != state["turns"]:
                # Also a tile whose remaining steps were blocked: it ends the turn without Done.
                elapsed = max(0.0, (now - game.last_move_at).total_seconds()) if game.last_move_at else 0.0
                if game.is_finished:
                    # Bear-off win / zero-progress draw: stop the clock without re-deciding the game.
                    if color == isr.WHITE:
                        game.white_time = max(0.0, game.white_time - elapsed)
                    else:
                        game.black_time = max(0.0, game.black_time - elapsed)
                else:
                    isr.apply_time_spent(game, color, elapsed)
                    if not game.is_finished:
                        isr.apply_increment(game, color)
                game.last_move_at = clock_start
            game.save()
            result = {"state": self._build_state(game)}
            if game.is_finished:
                result["game_over"] = self._build_game_over(game)
            return result

    # ── Group broadcast handlers ───────────────
    async def broadcast_state(self, event):
        data = event["data"]
        if data.get("game_type") == "israelis_holdem" and self.user and not self.user.is_anonymous:
            # The group carries the public view only; a seated player gets their own view,
            # built here from the database for the authenticated user.
            mine = await self._get_game_state()
            if mine.get("type") == "game_state":
                data = mine
        await self.send(text_data=json.dumps(data))

    async def broadcast_game_over(self, event):
        data = event["data"]
        result  = data.get("result", "*")
        winner  = data.get("winner") or "—"
        reason  = data.get("reason") or "unknown"
        print(
            f"\n{'='*50}\n"
            f"  GAME OVER  game_id={self.game_id}\n"
            f"  Result : {result}\n"
            f"  Winner : {winner}\n"
            f"  Reason : {reason}\n"
            f"{'='*50}\n"
        )
        await self.send(text_data=json.dumps(data))
        # Notify the lobby that this live game is now finished.
        try:
            await self._lobby_send({
                "type": "lobby_update",
                "data": {
                    "type": "ongoing_game_removed",
                    "game_pk": self.game_id,
                },
            })
        except Exception:
            pass

    async def broadcast_armageddon(self, event):
        await self.send(text_data=json.dumps(event["data"]))

    async def broadcast_player_ready(self, event):
        """Notify clients which color has clicked 'Start Match'."""
        await self.send(text_data=json.dumps({
            "type": "player_ready",
            "color": event["color"],
        }))

    async def broadcast_gladiate_intro(self, event):
        await self.send(text_data=json.dumps({"type": "gladiate_intro"}))

    async def broadcast_game_cancelled(self, event):
        """Notify all connected clients that the game was cancelled by the creator."""
        await self.send(text_data=json.dumps({"type": "game_cancelled"}))

    async def broadcast_game_aborted(self, event):
        """The game was cancelled because the platform's sandbox is unavailable (no rating change)."""
        await self.send(text_data=json.dumps(event["data"]))
        try:
            await self._lobby_send({
                "type": "lobby_update",
                "data": {"type": "ongoing_game_removed", "game_pk": self.game_id},
            })
        except Exception:
            pass

    async def _send_game_aborted(self, payload):
        await self.channel_layer.group_send(
            self.group_name, {"type": "broadcast_game_aborted", "data": payload},
        )
        if payload.get("match_id"):
            await self.channel_layer.group_send(
                f"match_{payload['match_id']}", {"type": "game_aborted", "data": payload},
            )

    def _cancel_for_sandbox_fault(self):
        """Sync part of the cancel: runs inside the database_sync_to_async move functions."""
        from .platform_fault import handle_sandbox_unavailable
        payload = handle_sandbox_unavailable(self.game_id)
        return {"cancelled": payload} if payload else {"already_finished": True}

    # ── AI Bot game loop ───────────────────────
    @database_sync_to_async
    def _load_bots(self):
        """Create bot handles for both players using Docker sandbox inference."""
        from .models import Game
        from .bot_runner import load_bot

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return None, None

        game_type = game.game_type or "chess"

        white_repo = game.white.get_repo_for_game(game_type) if game.white else ""
        black_repo = game.black.get_repo_for_game(game_type) if game.black else ""

        white_bot = load_bot(white_repo, game_type=game_type) if game.white else None
        black_bot = load_bot(black_repo, game_type=game_type) if game.black else None
        return white_bot, black_bot

    async def _prewarm_workers_both_if_waiting(self):
        """Page-open warm-up for BOTH players' models (colours are random, so either
        one may have to move first). Only while the game has not started yet."""
        try:
            if not await self._user_is_player():
                return
            from .models import Game
            status = await database_sync_to_async(
                lambda: Game.objects.values_list("status", flat=True).get(pk=self.game_id)
            )()
            if status != Game.Status.WAITING:
                return
            await self._prewarm_workers(only_color="white")
            await self._prewarm_workers(only_color="black")
        except Exception:
            log.warning("[prewarm] game=%s page warm-up failed", self.game_id, exc_info=True)

    async def _prewarm_workers(self, only_user_pk=None, only_color=None):
        """Warm the sandbox worker(s) for this game. Never raises."""
        try:
            await database_sync_to_async(
                self._prewarm_workers_sync, thread_sensitive=False,
            )(only_user_pk, only_color)
        except Exception:
            log.warning("[prewarm] game=%s failed", self.game_id, exc_info=True)

    def _prewarm_workers_sync(self, only_user_pk=None, only_color=None):
        """Blocking part of the pre-warm (runs in a worker thread, not the event loop).

        ``only_user_pk`` -> warm just that player's model, and only while the
        game is still WAITING (page-open warm-up). ``None`` -> warm every
        player's model in parallel (game start).
        """
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connection
        from .models import Game
        from .local_inference import prewarm_local

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return
        if game.is_finished:
            return
        if only_user_pk is not None and only_color is None and game.status != Game.Status.WAITING:
            return

        game_type = game.game_type or "chess"
        repos = []
        for color, player in (("white", game.white), ("black", game.black)):
            if player is None:
                continue
            if only_user_pk is not None and player.pk != only_user_pk:
                continue
            if only_color is not None and color != only_color:
                continue
            repo = player.get_repo_for_game(game_type)
            if repo and repo not in repos:
                repos.append(repo)
        if not repos:
            return

        def _one(repo):
            try:
                from apps.users.models import UserGameModel
                gm = UserGameModel.objects.filter(
                    hf_model_repo_id=repo, game_type=game_type,
                ).first()
                if gm is None:
                    return False
                t0 = time.monotonic()
                ok = prewarm_local(gm.user_id, game_type, repo_id=repo)
                log.info(
                    "[prewarm] game=%s repo=%s ok=%s in %.2fs",
                    self.game_id, repo, ok, time.monotonic() - t0,
                )
                return ok
            finally:
                connection.close()  # this thread owns its own DB connection

        with ThreadPoolExecutor(max_workers=len(repos)) as pool:
            list(pool.map(_one, repos))

    async def _run_bot_game_loop(self):
        """Run the AI-vs-AI game loop after the match has been started."""
        game_type = await self._get_game_type()
        log.info("[BOT LOOP] [game %s] Bot loop starting -- type=%s", self.game_id, game_type)
        # The FIRST move's thinking budget starts NOW, so worker warm-up counts
        # toward the time the player chose (e.g. 3s) instead of being added on top.
        if getattr(self, "_first_turn_started", None) is None:
            self._first_turn_started = time.monotonic()
        log.info("[first-move] game=%s budget already used before bot loop: %.2fs",
                 self.game_id, time.monotonic() - self._first_turn_started)
        # Wait only for the side that moves first; warm the other side in the
        # background so it is ready by the time it has to answer.
        _w0 = time.monotonic()
        try:
            await asyncio.wait_for(self._prewarm_workers(only_color="white", only_user_pk=None), timeout=120)
            _w = time.monotonic() - _w0
            if _w > 0.5:
                log.warning(
                    "[first-move] game=%s COLD START: first mover's model was not loaded and "
                    "needed %.2fs - first move cannot fit the chosen thinking time",
                    self.game_id, _w,
                )
        except Exception:
            log.warning("[prewarm] game=%s did not finish - continuing anyway", self.game_id, exc_info=True)
        self._second_side_warm = asyncio.ensure_future(self._prewarm_workers(only_color="black"))
        if game_type == 'breakthrough':
            await self._run_bt_bot_loop()
            return
        if game_type in ('israelis', 'israelis_holdem'):
            await self._run_isr_bot_loop()
            return

        white_bot, black_bot = await self._load_bots()

        if white_bot is None or black_bot is None:
            # Determine which side failed and forfeit properly
            log.error("[ERROR] [game %s] Failed to load bots -- white=%s black=%s",
                      self.game_id,
                      "loaded" if white_bot else "FAILED",
                      "loaded" if black_bot else "FAILED")
            if white_bot is None and black_bot is None:
                forfeit_color = "white"  # arbitrary when both fail
            elif white_bot is None:
                forfeit_color = "white"
            else:
                forfeit_color = "black"
            forfeit = await self._bot_forfeit(forfeit_color)
            if forfeit.get("game_over"):
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_game_over",
                    "data": forfeit["game_over"],
                })
            return

        # Play moves in a loop until the game ends
        while True:
            # NOTE: no fixed sleep here any more - the per-move pad below is computed from
            # wall-clock time and already guarantees a minimum gap for the UI.

            result = await self._bot_make_move(white_bot, black_bot)

            if result.get("already_finished"):
                break

            if result.get("cancelled"):
                await self._send_game_aborted(result["cancelled"])
                break

            if result.get("error"):
                # Bot failed to produce a move — forfeit
                forfeit = await self._bot_forfeit(result.get("forfeit_color"))
                if forfeit.get("game_over"):
                    await self.channel_layer.group_send(self.group_name, {
                        "type": "broadcast_game_over",
                        "data": forfeit["game_over"],
                    })
                break

            # Await the thinking delay on the event loop so concurrent games don't serialize
            thinking_delay = result.get("thinking_delay", 0.0)
            if thinking_delay > 0:
                log.debug("[thinking-time] game=%s sleeping %.3fs before broadcast", self.game_id, thinking_delay)
                await asyncio.sleep(thinking_delay)

            # Broadcast the new state
            if result.get("state"):
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_state",
                    "data": result["state"],
                })

            # Check if game ended
            if result.get("game_over"):
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_game_over",
                    "data": result["game_over"],
                })
                if result.get("armageddon"):
                    await self.channel_layer.group_send(self.group_name, {
                        "type": "broadcast_armageddon",
                        "data": result["armageddon"],
                    })
                break

    @staticmethod
    def _resolve_thinking_target(game, user, is_white) -> float:
        """Thinking time (seconds) the player chose for this side.

        Order: per-side field on the Game, then (tournament games) the
        participant's ``ai_thinking_seconds``, then ``game.ai_thinking_seconds``.
        Applies identically to the first move and to every later move.
        """
        target = game.white_thinking_seconds if is_white else game.black_thinking_seconds
        if target:
            return float(target)
        if user is not None and getattr(game, "is_tournament_game", False):
            try:
                from apps.tournaments.models import TournamentParticipant
                tm = game.tournament_match
                if tm and tm.tournament_id:
                    tp = TournamentParticipant.objects.filter(
                        tournament_id=tm.tournament_id, user=user,
                    ).first()
                    if tp is not None and getattr(tp, "ai_thinking_seconds", None):
                        return float(tp.ai_thinking_seconds)
            except Exception:
                log.exception("thinking-target lookup failed game=%s", game.pk)
        return float(getattr(game, "ai_thinking_seconds", 0.0) or 0.0)

    @staticmethod
    def _pad_to_target(total_elapsed, target) -> float:
        """Seconds still to wait so the whole turn lasts at least ``target``.

        Computed directly (not via a per-repo helper) so a cold/first move
        gets exactly the same floor as any other move.
        """
        from .bot_runner import MOVE_DELAY
        return max(0.0, max(target or 0.0, MOVE_DELAY) - total_elapsed)

    @database_sync_to_async
    def _bot_make_move(self, white_bot, black_bot):
        """Get the current side's bot to produce a move and process it."""
        # First move of the game: budget counts from the start of the bot loop (includes warm-up).
        turn_started = getattr(self, "_first_turn_started", None) or time.monotonic()
        self._first_turn_started = None
        from django.utils import timezone
        from .models import Game
        from .bot_runner import get_bot_move, MOVE_DELAY
        from .chess_engine import (
            make_move, apply_increment, apply_time_spent,
            create_armageddon, resolve_armageddon_draw,
        )

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        if game.is_finished:
            return {"already_finished": True}

        board = game.board()
        moving_color = board.turn  # chess.WHITE or chess.BLACK

        # Pick the right bot
        if moving_color == chess.WHITE:
            bot = white_bot
            bot_time = game.white_time
            opp_time = game.black_time
            forfeit_color = "white"
        else:
            bot = black_bot
            bot_time = game.black_time
            opp_time = game.white_time
            forfeit_color = "black"

        # ── Mid-game HF SHA check (deterministic, once per player per game) ──
        # For tournament games we run exactly ONE anti-cheat SHA check per
        # participant per game, before that participant's first move. The
        # check is delegated to the unified pipeline
        # (apps.tournaments.sha_audit.perform_sha_check) which compares
        # against the immutable round-pinned baseline, prints the loud
        # terminal banner, flips disqualified_for_sha_mismatch, calls the
        # disqualification service (admin email + WS broadcast +
        # disqualified.html redirect), and returns FAIL on a mismatch.
        moving_user = game.white if moving_color == chess.WHITE else game.black
        if moving_user is not None and game.is_tournament_game:
            sha_failed = self._tournament_sha_check_for_move(
                user=moving_user, game=game,
            )
            if sha_failed:
                log.warning(
                    "Mid-game repo change detected for user %s (username=%s) "
                    "in tournament game %s — forfeiting %s",
                    moving_user.pk, moving_user.username,
                    self.game_id, forfeit_color,
                )
                return {
                    "error": (
                        f"Bot ({forfeit_color}) repo changed mid-game — "
                        "forfeiting per Fair Play Policy."
                    ),
                    "forfeit_color": forfeit_color,
                    "reason": "mid_game_repo_change",
                }

        # Ask the bot for a move
        from .exceptions import SandboxUnavailableError
        try:
            uci, bot_elapsed = get_bot_move(bot, game.current_fen, time_left=bot_time, opponent_time=opp_time)
        except SandboxUnavailableError:
            return self._cancel_for_sandbox_fault()
        if not uci:
            return {"error": f"Bot ({forfeit_color}) failed to produce a move.", "forfeit_color": forfeit_color}

        # Capture time after the bot finishes thinking; opponent's clock starts from here.
        move_completed_at = timezone.now()

        # Lock the row for the entire check-apply-save; prevents a concurrent resign from being overwritten.
        with transaction.atomic():
            game = Game.objects.select_related("white", "black").select_for_update().get(pk=self.game_id)
            if game.is_finished:
                # Re-fetch sees a resignation (or other finish) that landed during inference.
                log.info(
                    "[BOT LOOP] game=%s late %s move discarded — game already finished",
                    self.game_id, "white" if moving_color == chess.WHITE else "black",
                )
                return {"already_finished": True}

            # Deduct the bot's actual thinking time from its clock (opponent-moved → bot-finished).
            if game.last_move_at:
                elapsed = (move_completed_at - game.last_move_at).total_seconds()
                apply_time_spent(game, moving_color, elapsed)
                if game.is_finished:
                    game.save()
                    return {
                        "state": self._build_state(game),
                        "game_over": self._build_game_over(game),
                    }

            # Validate and apply
            ok, err = make_move(game, uci)
            if not ok:
                return {"error": f"Bot ({forfeit_color}) made an illegal move: {uci}", "forfeit_color": forfeit_color}

            apply_increment(game, moving_color)
            game.last_move_at = move_completed_at

            if not game.is_finished:
                game.status = Game.Status.ONGOING

            result = {"state": self._build_state(game)}

            if game.is_finished:
                if game.armageddon_of is not None and game.result == Game.Result.DRAW:
                    resolve_armageddon_draw(game)
                game.save()
                result["game_over"] = self._build_game_over(game)
                if (game.result == Game.Result.DRAW
                        and game.armageddon_of is None
                        and game.is_tournament_game):
                    arm = create_armageddon(game)
                    arm.save()
                    result["armageddon"] = {
                        "type": "armageddon",
                        "game_id": arm.pk,
                        "white": arm.white.username if arm.white else "?",
                        "black": arm.black.username if arm.black else "?",
                        "white_time": arm.white_time,
                        "black_time": arm.black_time,
                        "message": "Draw! Armageddon tiebreak starting.",
                    }
            else:
                game.save()

        target_secs = self._resolve_thinking_target(
            game, moving_user, moving_color == chess.WHITE,
        )
        # WALL-CLOCK for the whole turn (SHA check, DB, sandbox start-up, inference).
        total_elapsed = time.monotonic() - turn_started
        result["thinking_delay"] = self._pad_to_target(total_elapsed, target_secs)
        log.info(
            "[thinking-time] game=%s move=%d target=%.2fs elapsed=%.2fs pad=%.2fs",
            self.game_id, len(game.move_list or []), target_secs,
            total_elapsed, result["thinking_delay"],
        )

        return result

    @database_sync_to_async
    def _bot_forfeit(self, forfeit_color):
        """Forfeit the game for the bot that failed to move."""
        from .models import Game

        try:
            with transaction.atomic():
                game = Game.objects.select_related("white", "black").select_for_update().get(pk=self.game_id)
                if game.is_finished:
                    return {"error": "Game is already finished."}

                if forfeit_color == "white":
                    game.status = Game.Status.BLACK_WINS
                    game.result = Game.Result.BLACK_WIN
                    game.result_reason = "bot_error"
                    game.winner = game.black
                else:
                    game.status = Game.Status.WHITE_WINS
                    game.result = Game.Result.WHITE_WIN
                    game.result_reason = "bot_error"
                    game.winner = game.white

                game.save()
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        return {"game_over": self._build_game_over(game)}

    # ── Mid-game SHA verification helpers ──────
    def _tournament_sha_check_for_move(self, *, user, game) -> bool:
        """Run an anti-cheat SHA check for *user* before they move.

        Runs exactly ONCE per (game, user) per consumer lifetime — the
        result is cached on ``self._sha_checked_user_ids`` so we do not
        hit the HF API on every move. Delegates to the unified
        ``perform_sha_check`` pipeline, which:

            * compares against ``participant.round_pinned_sha`` (the
              immutable round baseline — NOT the mutable
              ``last_known_commit_id`` that ``live_sha_check`` keeps
              re-syncing);
            * on FAIL: prints the "🚨 TERMINAL: REPO CHANGED" banner,
              calls ``disqualify_for_repo_change`` (which sets
              ``disqualified_for_sha_mismatch=True`` so the
              ``DisqualificationInterceptMiddleware`` redirects the
              cheater to ``/tournaments/disqualified/``), emails admins,
              and broadcasts a WebSocket alert.

        Returns True iff the participant was disqualified by this
        check (i.e. the caller should forfeit the current move).
        Network errors / missing baseline / no participant → False
        (fail-open: do not penalise honest users for a glitch).
        """
        # Per-consumer dedupe — first move triggers the check, the rest
        # of the game just trusts the verdict.
        cached = getattr(self, "_sha_checked_user_ids", None)
        if cached is None:
            cached = set()
            self._sha_checked_user_ids = cached
        if user.pk in cached:
            return False
        cached.add(user.pk)

        try:
            from apps.tournaments.models import (
                Tournament, TournamentParticipant, TournamentShaCheck,
            )
            from apps.tournaments.sha_audit import perform_sha_check
        except Exception:
            log.exception("mid-game sha check: import failed")
            return False

        try:
            tm = game.tournament_match
            if not tm or not tm.tournament_id:
                return False
            try:
                participant = TournamentParticipant.objects.select_related(
                    "tournament", "user",
                ).get(
                    tournament_id=tm.tournament_id, user=user,
                )
            except TournamentParticipant.DoesNotExist:
                return False
            if participant.disqualified_for_sha_mismatch or participant.eliminated:
                # Already disqualified — forfeit the move.
                return True
            if participant.tournament.status != Tournament.Status.ONGOING:
                return False

            row = perform_sha_check(
                participant,
                context="mid-game",
                round_num=getattr(participant.tournament, "current_round", None),
            )
            if row is None:
                return False
            return row.result == TournamentShaCheck.Result.FAIL
        except Exception:
            log.exception(
                "mid-game sha check failed for user=%s game=%s",
                getattr(user, "username", "?"), self.game_id,
            )
            return False

    # ── Breakthrough helpers ───────────────────

    @database_sync_to_async
    def _get_game_type(self):
        from .models import Game
        try:
            return Game.objects.values_list('game_type', flat=True).get(pk=self.game_id)
        except Game.DoesNotExist:
            return 'chess'

    @database_sync_to_async
    def _get_player_ids(self):
        """Return (white_id, black_id) for this game, or (None, None) if not found / incomplete."""
        from .models import Game
        try:
            row = Game.objects.values('white_id', 'black_id').get(pk=self.game_id)
            return row['white_id'], row['black_id']
        except Game.DoesNotExist:
            return None, None

    @database_sync_to_async
    def _user_is_player(self):
        """Return True if self.user is white or black in this game."""
        from django.db.models import Q
        from .models import Game
        if not self.user or self.user.is_anonymous:
            return False
        try:
            return Game.objects.filter(
                pk=self.game_id,
            ).filter(
                Q(white=self.user) | Q(black=self.user)
            ).exists()
        except Exception:
            return False

    @database_sync_to_async
    def _get_lobby_game_data(self):
        """Return a JSON-serialisable dict for the lobby ongoing_game_added event."""
        import json
        from django.urls import reverse
        from .models import Game
        from .views import _serialize_display_game

        try:
            game = Game.objects.select_related("white", "black", "host").get(pk=self.game_id)
        except Game.DoesNotExist:
            log.warning("[WARN] [game %s] _get_lobby_game_data: game not found", self.game_id)
            return None

        if game.is_instant_game:
            from . import instant_lobby
            return instant_lobby.ongoing_item(game)

        try:
            d = _serialize_display_game(game, is_live=True)
        except Exception:
            log.exception("[ERROR] [game %s] _serialize_display_game failed", self.game_id)
            return None

        # Convert preview_moves_json string → Python list so it serialises cleanly
        try:
            d["preview_moves"] = json.loads(d.pop("preview_moves_json", "[]"))
        except Exception:
            d["preview_moves"] = []
        # date_played is a datetime — convert to ISO string
        if d.get("date_played"):
            d["date_played"] = d["date_played"].strftime("%Y-%m-%d %H:%M:%S")
        # Determine host_color from the host FK
        host_color = None
        if game.host_id:
            if game.host_id == game.white_id:
                host_color = "white"
            elif game.host_id == game.black_id:
                host_color = "black"
        d["host_color"] = host_color
        log.info("[OK] [game %s] _get_lobby_game_data success: white=%s black=%s", self.game_id, d.get("white_name"), d.get("black_name"))
        return d

    async def _run_isr_bot_loop(self):
        """Run the AI-vs-AI loop for Israelis: the server's random draft, then one whole
        model turn per step (tile, each move, Done pressed automatically)."""
        import copy
        from .bot_runner import israelis_bot_step, MOVE_DELAY
        from .exceptions import SandboxUnavailableError

        def sha_failed(user, game):
            return game.is_tournament_game and self._tournament_sha_check_for_move(user=user, game=game)

        while True:
            turn_started = getattr(self, "_first_turn_started", None) or time.monotonic()
            self._first_turn_started = None
            try:
                result = await database_sync_to_async(israelis_bot_step)(self.game_id, sha_failed)
            except SandboxUnavailableError:
                cancelled = await database_sync_to_async(self._cancel_for_sandbox_fault)()
                if cancelled.get("cancelled"):
                    await self._send_game_aborted(cancelled["cancelled"])
                break
            if result.get("already_finished"):
                break
            if result.get("forfeit_color"):
                forfeit = await self._bot_forfeit(result["forfeit_color"])
                if forfeit.get("game_over"):
                    await self.channel_layer.group_send(self.group_name, {
                        "type": "broadcast_game_over", "data": forfeit["game_over"],
                    })
                break
            game = result["game"]
            frames = result["frames"]
            for fen, moves in frames[:-1]:  # the tile and every checker move, one by one
                frame = copy.copy(game)
                frame.current_fen, frame.move_list = fen, moves
                state = await database_sync_to_async(self._build_state)(frame)
                await self.channel_layer.group_send(self.group_name, {"type": "broadcast_state", "data": state})
                await asyncio.sleep(MOVE_DELAY * 2)
            if result["repo"] and not game.is_finished:
                user = game.white if result["color"] == "w" else game.black
                target = self._resolve_thinking_target(game, user, result["color"] == "w")
                delay = self._pad_to_target(time.monotonic() - turn_started, target)
                if delay > 0:
                    await asyncio.sleep(delay)
            state = await database_sync_to_async(self._build_state)(game)
            await self.channel_layer.group_send(self.group_name, {"type": "broadcast_state", "data": state})
            if game.is_finished:
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_game_over", "data": self._build_game_over(game),
                })
                break

    async def _run_bt_bot_loop(self):
        """Run the AI-vs-AI loop for Breakthrough using random legal moves."""
        while True:
            result = await self._bt_bot_make_move()

            if result.get("already_finished"):
                break

            if result.get("cancelled"):
                await self._send_game_aborted(result["cancelled"])
                break

            if result.get("error"):
                forfeit = await self._bot_forfeit(result.get("forfeit_color"))
                if forfeit.get("game_over"):
                    await self.channel_layer.group_send(self.group_name, {
                        "type": "broadcast_game_over",
                        "data": forfeit["game_over"],
                    })
                break

            # Await the thinking delay on the event loop so concurrent games don't serialize
            thinking_delay = result.get("thinking_delay", 0.0)
            if thinking_delay > 0:
                log.debug("[thinking-time] game=%s sleeping %.3fs before broadcast", self.game_id, thinking_delay)
                await asyncio.sleep(thinking_delay)

            if result.get("state"):
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_state",
                    "data": result["state"],
                })

            if result.get("game_over"):
                await self.channel_layer.group_send(self.group_name, {
                    "type": "broadcast_game_over",
                    "data": result["game_over"],
                })
                break

    @database_sync_to_async
    def _bt_bot_make_move(self):
        """Get a Breakthrough move via Docker sandbox and apply it."""
        # First move of the game: budget counts from the start of the bot loop (includes warm-up).
        turn_started = getattr(self, "_first_turn_started", None) or time.monotonic()
        self._first_turn_started = None
        from django.utils import timezone
        from .models import Game
        from . import breakthrough_engine as bt
        from .bot_runner import _get_bot_move, _get_repo_for_user, MOVE_DELAY

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        if game.is_finished:
            return {"already_finished": True}

        parts = game.current_fen.strip().split()
        turn = parts[1] if len(parts) >= 2 else bt.WHITE
        forfeit_color = "white" if turn == bt.WHITE else "black"

        # Get the bot's move via Docker sandbox
        current_user = game.white if turn == bt.WHITE else game.black

        # ── Mid-game HF SHA check (deterministic, once per player per game) ──
        # Same anti-cheat path as the chess loop in `_bot_make_move`. For
        # tournament Breakthrough games we run exactly ONE SHA check per
        # participant per game, before that participant's first move,
        # delegating to ``apps.tournaments.sha_audit.perform_sha_check``
        # so the loud terminal banner + ``disqualified.html`` redirect
        # fire the same way they do for chess.
        if current_user is not None and game.is_tournament_game:
            sha_failed = self._tournament_sha_check_for_move(
                user=current_user, game=game,
            )
            if sha_failed:
                log.warning(
                    "Mid-game repo change detected for user %s (username=%s) "
                    "in tournament Breakthrough game %s — forfeiting %s",
                    current_user.pk, current_user.username,
                    self.game_id, forfeit_color,
                )
                return {
                    "error": (
                        f"Bot ({forfeit_color}) repo changed mid-game — "
                        "forfeiting per Fair Play Policy."
                    ),
                    "forfeit_color": forfeit_color,
                    "reason": "mid_game_repo_change",
                }

        repo = _get_repo_for_user(current_user, "breakthrough") or ""
        from .exceptions import SandboxUnavailableError
        try:
            uci, bt_elapsed = _get_bot_move("breakthrough", game.current_fen, turn, repo)
        except SandboxUnavailableError:
            return self._cancel_for_sandbox_fault()

        if not uci:
            return {"error": f"Bot ({forfeit_color}) failed to produce a move.", "forfeit_color": forfeit_color}

        # Capture time after the bot finishes thinking; opponent's clock starts from here.
        move_completed_at = timezone.now()

        # Lock the row for the entire check-apply-save; prevents a concurrent resign from being overwritten.
        with transaction.atomic():
            game = Game.objects.select_related("white", "black").select_for_update().get(pk=self.game_id)
            if game.is_finished:
                # Re-fetch sees a resignation (or other finish) that landed during inference.
                log.info(
                    "[BOT LOOP] game=%s late Breakthrough move discarded — game already finished",
                    self.game_id,
                )
                return {"already_finished": True}

            # Deduct the bot's actual thinking time from its clock (opponent-moved → bot-finished).
            if game.last_move_at:
                elapsed = (move_completed_at - game.last_move_at).total_seconds()
                bt.apply_time_spent(game, turn, elapsed)
                if game.is_finished:
                    game.save()
                    return {
                        "state": self._build_state(game),
                        "game_over": self._build_game_over(game),
                    }

            ok, err = bt.make_move(game, uci)
            if not ok:
                return {"error": f"Bot ({forfeit_color}) illegal move: {uci}", "forfeit_color": forfeit_color}

            bt.apply_increment(game, turn)
            game.last_move_at = move_completed_at

            if not game.is_finished:
                game.status = Game.Status.ONGOING

            result = {"state": self._build_state(game)}

            if game.is_finished:
                game.save()
                result["game_over"] = self._build_game_over(game)
            else:
                game.save()

        target_secs = self._resolve_thinking_target(game, current_user, turn == bt.WHITE)
        total_elapsed = time.monotonic() - turn_started  # wall-clock for the whole turn
        result["thinking_delay"] = self._pad_to_target(total_elapsed, target_secs)
        log.info(
            "[thinking-time] game=%s target=%.2fs elapsed=%.2fs pad=%.2fs",
            self.game_id, target_secs, total_elapsed, result["thinking_delay"],
        )

        return result

    def _process_move_bt(self, game, uci, client_clock):
        """Process a Breakthrough move (sync helper called from _process_move)."""
        from django.utils import timezone
        from .models import Game as GameModel
        from . import breakthrough_engine as bt

        parts = game.current_fen.strip().split()
        turn = parts[1] if len(parts) >= 2 else bt.WHITE

        if self.user and not self.user.is_anonymous:
            if turn == bt.WHITE and self.user.pk != getattr(game.white, "pk", None):
                return {"error": "It is not your turn (White to move)."}
            if turn == bt.BLACK and self.user.pk != getattr(game.black, "pk", None):
                return {"error": "It is not your turn (Black to move)."}

        now = timezone.now()
        if client_clock is not None:
            # thinking time was already subtracted by the bot
            elapsed = max(0.0, client_clock - bt_elapsed)
            log.debug("Using client-reported clock time after subtracting thinking: %.3f seconds", elapsed)
        else:
            elapsed = (now - game.last_move_at).total_seconds() if game.last_move_at else 0.0

        bt.apply_time_spent(game, turn, elapsed)

        if game.is_finished:
            game.save()
            return {
                "state": self._build_state(game),
                "game_over": self._build_game_over(game),
            }

        ok, err = bt.make_move(game, uci)
        if not ok:
            return {"error": err}

        bt.apply_increment(game, turn)
        game.last_move_at = now

        if not game.is_finished:
            game.status = GameModel.Status.ONGOING

        # SAVE ONLY ONCE — after both time update and move
        game.save()

        return {"state": self._build_state(game)}

    # ── DB‑touching logic (sync, wrapped) ──────
    @database_sync_to_async
    def _process_move(self, uci: str, client_clock: float | None) -> dict:
        """Validate move, update clocks, check outcome, save. Return broadcast payload."""
        from django.utils import timezone
        from .models import Game
        from .chess_engine import (
            make_move, apply_increment, apply_time_spent,
            create_armageddon, resolve_armageddon_draw,
        )

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        if game.is_finished:
            return {"error": "Game is already finished."}

        # ── Breakthrough path ──────────────────
        if game.game_type == Game.GameType.BREAKTHROUGH:
            return self._process_move_bt(game, uci, client_clock)

        # Auth check: only the player whose turn it is may move
        if self.user and not self.user.is_anonymous:
            board = game.board()
            if board.turn == chess.WHITE and self.user.pk != getattr(game.white, "pk", None):
                return {"error": "It is not your turn (White to move)."}
            if board.turn == chess.BLACK and self.user.pk != getattr(game.black, "pk", None):
                return {"error": "It is not your turn (Black to move)."}
            moving_color = board.turn
        else:
            moving_color = game.board().turn

        # Apply elapsed time
        now = timezone.now()
        if client_clock is not None:
            elapsed = max(0.0, client_clock - 0.0)  # thinking time already handled by client for human moves
            log.debug("Using client-reported clock time for move: %.3f seconds", elapsed)
        else:
            elapsed = (now - game.last_move_at).total_seconds() if game.last_move_at else 0.0

        apply_time_spent(game, moving_color, elapsed)

        if game.is_finished:
            game.save()
            return {
                "state": self._build_state(game),
                "game_over": self._build_game_over(game),
            }

        ok, err = make_move(game, uci)
        if not ok:
            return {"error": err}

        apply_increment(game, moving_color)
        game.last_move_at = now

        if not game.is_finished:
            game.status = Game.Status.ONGOING

        # SAVE ONLY ONCE
        game.save()

        return {"state": self._build_state(game)}

        # Handle game-ending scenarios
        if game.is_finished:
            # Armageddon draw odds
            if game.armageddon_of is not None and game.result == Game.Result.DRAW:
                resolve_armageddon_draw(game)

            game.save()
            result["game_over"] = self._build_game_over(game)

            # If this was a regular game that drew (and it's a tournament game),
            # create an Armageddon tiebreak
            if (game.result == Game.Result.DRAW
                    and game.armageddon_of is None
                    and game.is_tournament_game):
                arm = create_armageddon(game)
                arm.save()
                result["armageddon"] = {
                    "type": "armageddon",
                    "game_id": arm.pk,
                    "white": arm.white.username if arm.white else "?",
                    "black": arm.black.username if arm.black else "?",
                    "white_time": arm.white_time,
                    "black_time": arm.black_time,
                    "message": "Draw! Armageddon tiebreak starting.",
                }
        else:
            game.save()

        return result

    @database_sync_to_async
    def _process_resign(self) -> dict:
        from .models import Game

        if not self.user or self.user.is_anonymous:
            return {"error": "Authentication required."}

        try:
            with transaction.atomic():
                game = Game.objects.select_related("white", "black").select_for_update().get(pk=self.game_id)
                if game.is_finished:
                    return {"error": "Game is already finished."}

                if self.user.pk == getattr(game.white, "pk", None):
                    game.status = Game.Status.BLACK_WINS
                    game.result = Game.Result.BLACK_WIN
                    game.result_reason = "resignation"
                    game.winner = game.black
                elif self.user.pk == getattr(game.black, "pk", None):
                    game.status = Game.Status.WHITE_WINS
                    game.result = Game.Result.WHITE_WIN
                    game.result_reason = "resignation"
                    game.winner = game.white
                else:
                    return {"error": "You are not a player in this game."}

                game.save()
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        return {"game_over": self._build_game_over(game)}

    @database_sync_to_async
    def _try_activate_game(self) -> bool:
        """If the game is 'waiting' and both players are assigned, set it to 'ongoing'.

        Returns True if the game was just activated.
        """
        from .models import Game

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return False

        if game.status != Game.Status.WAITING:
            return False

        # Both players must be assigned — don't auto-activate;
        # white must click "Start Match" via the start message.
        return False

    @database_sync_to_async
    def _process_start(self) -> dict:
        """Transition game from WAITING to ONGOING when white clicks Start."""
        from .models import Game

        try:
            game = Game.objects.select_related("white", "black").get(pk=self.game_id)
        except Game.DoesNotExist:
            return {"error": "Game not found."}

        if game.status != Game.Status.WAITING:
            return {"error": "Game has already started."}

        if not self.user or self.user.is_anonymous:
            return {"error": "Authentication required."}

        is_white = self.user.pk == getattr(game.white, "pk", None)
        is_black = self.user.pk == getattr(game.black, "pk", None)
        if not is_white and not is_black:
            return {"error": "Only a player in this game can start the match."}

        if game.black is None:
            return {"error": "Waiting for an opponent to join."}

        # Validate both players have an AI model configured (chess and Israelis AI tables;
        # Breakthrough falls back to a default repo, Israelis human tables have no models)
        from . import israelis_family as fam
        if game.game_type != Game.GameType.BREAKTHROUGH and fam.uses_models(game):
            if not game.white.get_repo_for_game(game.game_type):
                return {"error": f"{game.white.username} does not have an AI model configured."}
            if not game.black.get_repo_for_game(game.game_type):
                return {"error": f"{game.black.username} does not have an AI model configured."}

        game.status = Game.Status.ONGOING
        game.save(update_fields=["status"])
        return {"state": self._build_state(game)}

    @database_sync_to_async
    def _get_game_state(self, public: bool = False) -> dict:
        """The game state for THIS consumer's authenticated user (``public``: no viewer at all).
        The viewer is derived here from ``self.user``, never from client input."""
        from .models import Game
        from . import israelis_family as fam

        try:
            game = Game.objects.select_related("white", "black", "winner").get(pk=self.game_id)
        except Game.DoesNotExist:
            return {"type": "error", "message": "Game not found."}
        viewer = None
        if not public and fam.is_holdem(game.game_type):
            viewer = fam.human_viewer(game, self.user)
        return self._build_state(game, viewer)

    # ── Payload builders ───────────────────────
    @staticmethod
    def _build_san_move_list(game) -> list[str]:
        if game.game_type in ('breakthrough', 'israelis'):
            return list(game.move_list)
        if game.game_type == 'israelis_holdem':
            from . import israelis_family as fam
            return fam.public_events(game.game_type, game.move_list)
        board = chess.Board()
        san_moves: list[str] = []
        for uci in game.move_list:
            try:
                move = chess.Move.from_uci(uci)
                san_moves.append(board.san(move))
                board.push(move)
            except Exception:
                # Keep spectators connected even if historical move data is imperfect.
                return game.move_list
        return san_moves

    @staticmethod
    def _build_state(game, viewer=None) -> dict:
        """Client payload. ``viewer`` ('w'/'b'/None) only matters for Hold'em: it never carries
        ``current_fen`` or the raw ``move_list`` (they hold the hands and the deal)."""
        holdem = game.game_type == "israelis_holdem"
        san_move_list = GameConsumer._build_san_move_list(game)
        move_list = san_move_list if holdem else game.move_list
        last_move = move_list[-1] if move_list else None
        white_fide = game.white.get_fide_title() if game.white else {}
        black_fide = game.black.get_fide_title() if game.black else {}
        def _ai_name(user):
            if not user:
                return ""
            return user.ai_name or ""

        return {
            "type": "game_state",
            "game_id": game.pk,
            "fen": "" if holdem else game.current_fen,
            "last_move": last_move,
            "move_list": move_list,
            "san_move_list": san_move_list,
            "white": game.white.username if game.white else "?",
            "white_elo": game.white.elo if game.white else 0,
            "white_model": _ai_name(game.white),
            "black": game.black.username if game.black else "?",
            "black_elo": game.black.elo if game.black else 0,
            "black_model": _ai_name(game.black),
            "white_fide_abbr": white_fide.get("abbr", ""),
            "white_fide_css": white_fide.get("css", ""),
            "white_fide_title": white_fide.get("title", ""),
            "black_fide_abbr": black_fide.get("abbr", ""),
            "black_fide_css": black_fide.get("css", ""),
            "black_fide_title": black_fide.get("title", ""),
            "white_time": round(game.white_time, 1),
            "black_time": round(game.black_time, 1),
            "increment": game.increment,
            "turn": game.turn_color,
            "status": game.status,
            "result": game.result,
            "time_control": game.time_control,
            "is_armageddon": game.armageddon_of_id is not None,
            "game_type": game.game_type,
            **GameConsumer._israelis_payload(game, viewer),
        }

    @staticmethod
    def _israelis_payload(game, viewer=None) -> dict:
        """Board view (hands, played tiles, legal steps …) and the running clock for Israelis /
        Hold'em. Hold'em hands only for ``viewer``; Israelis hands are public."""
        from . import israelis_family as fam
        if not fam.is_family(game.game_type):
            return {}
        from django.utils import timezone

        state = fam.engine(game.game_type).load(game)
        view = fam.view_for(game.game_type, state, viewer)
        view["undo_by"] = fam.undo_by(game)
        running = (
            game.status == "ongoing" and state["phase"] == "play"
            and not state["result"] and game.last_move_at is not None
        )
        # ``last_move_at`` lies in the future while the clients show a deal: the clock starts then.
        since_start = (timezone.now() - game.last_move_at).total_seconds() if running else 0
        return {
            "israelis": view,
            "clock_active": game.turn_color if running else None,
            "turn_elapsed": round(max(0.0, since_start), 3),
            "clock_delay": round(max(0.0, -since_start), 3),
        }

    @staticmethod
    def _build_game_over(game) -> dict:
        return {
            "type": "game_over",
            "game_id": game.pk,
            "result": game.result,
            "winner": game.winner.username if game.winner else None,
            "reason": game.result_reason,
            "status": game.status,
        }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SpectateConsumer — live spectator count
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
class SpectateConsumer(_GameAccessMixin, AsyncWebsocketConsumer):
    """
    Tracks how many spectators are watching a game and broadcasts
    the count to everyone in the spectate group.
    """

    async def connect(self):
        self.game_id = int(self.scope["url_route"]["kwargs"]["game_id"])
        self.group_name = f"spectate_{self.game_id}"
        self.user = self.scope.get("user")
        if not await self._can_view_game():
            self._rejected = True
            await self.close(code=4403)
            return
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        _spectator_counts[self.game_id] = _spectator_counts.get(self.game_id, 0) + 1
        await self._broadcast_count()

    async def disconnect(self, close_code):
        if getattr(self, "_rejected", False):
            return
        count = _spectator_counts.get(self.game_id, 1)
        _spectator_counts[self.game_id] = max(0, count - 1)
        if _spectator_counts[self.game_id] == 0:
            _spectator_counts.pop(self.game_id, None)

        await self._broadcast_count()
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        pass

    async def _broadcast_count(self):
        count = _spectator_counts.get(self.game_id, 0)
        await self.channel_layer.group_send(self.group_name, {
            "type": "spectator_count",
            "data": {
                "type": "spectator_count",
                "count": count,
                "game_id": self.game_id,
            },
        })

    async def spectator_count(self, event):
        await self.send(text_data=json.dumps(event["data"]))