"""ws/instant/ -- quick pairing for instant guests.

Only instant guests may connect (registered users and Hugging Face guests are refused here, on
the server). The socket carries queue and match messages only: ids, urls and game types. It never
sends a board, ``current_fen``, ``move_list``, deal events or any hand.

Client messages: {"action": "queue", "game_type": "israelis"|"israelis_holdem"}, {"action": "cancel"}
Server messages: queued, matched, in_game, offer_shiri, queue_cancelled, error.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.urls import reverse

from apps.users.guests import rate_allowed
from apps.users.instant import is_instant_guest

from . import instant_lobby, instant_queue, instant_runtime

log = logging.getLogger(__name__)

SHIRI_OFFER_SECONDS = 30
WAIT_TICK_SECONDS = 5
HEARTBEAT_SECONDS = 15
QUEUE_RATE = "60/m"


def _user_group(user_id: int) -> str:
    return f"instant_user_{user_id}"


class InstantConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self._accepted = False
        self._queued = False
        self._wait_task = None
        self.user = self.scope.get("user")
        if not getattr(self.user, "is_authenticated", False):
            await self.close(code=4401)
            return
        if not is_instant_guest(self.user):
            await self.close(code=4403)
            return
        self.group = _user_group(self.user.pk)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()
        self._accepted = True
        instant_runtime.ensure_running()

    async def disconnect(self, close_code):
        if not self._accepted:
            return
        was_queued = self._queued
        self._stop_wait()
        await self.channel_layer.group_discard(self.group, self.channel_name)
        if was_queued:
            await database_sync_to_async(instant_queue.cancel)(self.user.pk)
            await self._remove_queue_row()

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data or len(text_data) > 512:
            return
        try:
            data = json.loads(text_data)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        action = data.get("action")
        if action == "queue":
            await self._queue(data.get("game_type"))
        elif action == "cancel":
            await self._cancel()

    # ── Actions ────────────────────────────────────────────────────────────
    async def _queue(self, game_type):
        if game_type not in instant_queue.GAME_TYPES:
            await self._send({"type": "error", "message": "Choose Israelis or Israelis Hold'em."})
            return
        allowed = await database_sync_to_async(rate_allowed)("instant-queue", self.user.pk, QUEUE_RATE)
        if not allowed:
            await self._send({"type": "error", "message": "Too many requests. Please wait a moment."})
            return
        result = await self._join(game_type)
        if result is None:
            return
        if result["status"] == "queued":
            self._queued = True
            await self._send({"type": "queued", "game_type": result["game_type"]})
            if self._wait_task is None:
                self._wait_task = asyncio.ensure_future(self._wait_loop(result["game_type"]))

    async def _join(self, game_type):
        """Join / refresh the queue. A match or an existing game is announced to the guest's tabs."""
        try:
            result = await database_sync_to_async(instant_queue.join)(self.user.pk, game_type)
        except instant_queue.QueueBusy:
            await self._send({"type": "error", "message": "Pairing is busy. Please try again."})
            return None
        # Shielded: the first message may cancel this very task (instant_found), and the
        # opponent must still be told.
        await asyncio.shield(self._announce(result))
        await self._update_open_tables(result)
        return result

    async def _update_open_tables(self, result):
        """Keep every lobby's Open Tables in step with the queue (best-effort, never blocks pairing)."""
        try:
            if result["status"] == "queued" and result.get("new"):
                await instant_lobby.abroadcast(self.channel_layer, {
                    "type": "new_waiting_game",
                    "game": instant_lobby.queued_item(self.user.pk, result["game_type"]),
                })
            elif result["status"] == "matched":
                for user_id in (result["white_id"], result["black_id"]):
                    await instant_lobby.abroadcast(self.channel_layer, {
                        "type": "remove_waiting_game", "game_pk": instant_lobby.queue_pk(user_id),
                    })
                item = await self._matched_item(result["game_id"])
                await instant_lobby.abroadcast(self.channel_layer, {"type": "new_waiting_game", "game": item})
        except Exception:
            log.exception("Instant Open Tables update failed")

    @staticmethod
    @database_sync_to_async
    def _matched_item(game_id):
        from .models import Game

        return instant_lobby.waiting_game_item(Game.objects.select_related("white", "black").get(pk=game_id))

    async def _remove_queue_row(self):
        try:
            await instant_lobby.abroadcast(self.channel_layer, {
                "type": "remove_waiting_game", "game_pk": instant_lobby.queue_pk(self.user.pk),
            })
        except Exception:
            log.exception("Instant Open Tables update failed")

    async def _announce(self, result):
        if result["status"] == "matched":
            for user_id, color in ((result["white_id"], "white"), (result["black_id"], "black")):
                await self.channel_layer.group_send(_user_group(user_id), {
                    "type": "instant.found",
                    "data": self._game_message("matched", result["game_id"], color),
                })
        elif result["status"] == "in_game":
            await self.channel_layer.group_send(self.group, {
                "type": "instant.found",
                "data": self._game_message("in_game", result["game_id"]),
            })

    @staticmethod
    def _game_message(kind: str, game_id: int, color: str | None = None) -> dict:
        message = {"type": kind, "game_id": game_id, "url": reverse("games:game_detail", args=[game_id])}
        if color:
            message["color"] = color
        return message

    async def _cancel(self):
        self._stop_wait()
        self._queued = False
        await database_sync_to_async(instant_queue.cancel)(self.user.pk)
        await self._remove_queue_row()
        await self._send({"type": "queue_cancelled"})

    # ── Waiting: keep the queue entry fresh and offer ShiRi after 30 s ─────
    async def _wait_loop(self, game_type: str):
        started = last_beat = time.monotonic()
        offered = False
        try:
            while True:
                await asyncio.sleep(WAIT_TICK_SECONDS)
                now = time.monotonic()
                if not offered and now - started >= SHIRI_OFFER_SECONDS:
                    offered = True
                    await self._send({
                        "type": "offer_shiri", "game_type": game_type,
                        "url": reverse("games:shiri") + "?game=" + game_type,
                    })
                if now - last_beat >= HEARTBEAT_SECONDS:
                    last_beat = now
                    result = await self._join(game_type)
                    if result is not None and result["status"] != "queued":
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Instant wait loop failed for user %s", self.user.pk)
        finally:
            if self._wait_task is asyncio.current_task():
                self._wait_task = None

    def _stop_wait(self):
        task, self._wait_task = self._wait_task, None
        if task is not None:
            task.cancel()

    # ── Group messages ─────────────────────────────────────────────────────
    async def instant_found(self, event):
        self._stop_wait()
        self._queued = False
        await self._send(event["data"])

    async def _send(self, payload: dict):
        await self.send(text_data=json.dumps(payload))
