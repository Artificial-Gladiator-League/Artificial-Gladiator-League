"""ws/instant/ -- quick pairing and friend invites for instant guests.

Only instant guests may connect (registered users and any other guests are refused here, on
the server). The socket carries queue, invite and match messages only: ids, urls, game types and
time controls. It never sends a board, ``current_fen``, ``move_list``, deal events or any hand.

Client messages: {"action": "queue", "game_type": "israelis"|"israelis_holdem"|"ishkuka"}, {"action": "cancel"},
{"action": "invite", "game_type", "time_control"}, {"action": "watch_invite", "token"},
{"action": "cancel_invite", "token"}, {"action": "accept", "token"}
Server messages: queued, matched, in_game, offer_shiri, queue_cancelled, invited, invite_closed, error.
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
SHIRI_GAME_TYPES = ("israelis", "israelis_holdem")  # Ishkuka has no AI opponent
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
        self._invite = None  # the token of the link this socket is waiting on
        self._invite_task = None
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
        invite = self._invite
        self._stop_invite()
        await self.channel_layer.group_discard(self.group, self.channel_name)
        if invite is not None:
            await database_sync_to_async(instant_queue.leave_invite)(self.user.pk, invite)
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
        elif action == "invite":
            await self._create_invite(data.get("game_type"), data.get("time_control"))
        elif action == "watch_invite":
            await self._watch_invite(data.get("token"))
        elif action == "cancel_invite":
            await self._cancel_invite(data.get("token"))
        elif action == "accept":
            await self._accept(data.get("token"))

    # ── Actions ────────────────────────────────────────────────────────────
    async def _allowed(self) -> bool:
        allowed = await database_sync_to_async(rate_allowed)("instant-queue", self.user.pk, QUEUE_RATE)
        if not allowed:
            await self._send({"type": "error", "message": "Too many requests. Please wait a moment."})
        return allowed

    async def _queue(self, game_type):
        if game_type not in instant_queue.GAME_TYPES:
            await self._send({"type": "error", "message": "Choose Ishkuka, Israelis or Israelis Hold'em."})
            return
        if not await self._allowed():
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

    # ── Friend invites ─────────────────────────────────────────────────────
    async def _invite_call(self, function, *args):
        try:
            return await database_sync_to_async(function)(self.user.pk, *args)
        except instant_queue.QueueBusy:
            await self._send({"type": "error", "message": "Pairing is busy. Please try again."})
            return None

    async def _create_invite(self, game_type, time_control):
        from .views import TIME_CONTROLS

        if game_type not in instant_queue.GAME_TYPES or time_control not in [tc["value"] for tc in TIME_CONTROLS]:
            await self._send({"type": "error", "message": "Choose a game and a time control."})
            return
        if not await self._allowed():
            return
        result = await self._invite_call(instant_queue.create_invite, game_type, time_control)
        if result is not None:
            await self._follow_invite(result)

    async def _watch_invite(self, token):
        if not isinstance(token, str) or not await self._allowed():
            return
        result = await self._invite_call(instant_queue.watch_invite, token)
        if result is not None:
            await self._follow_invite(result)

    async def _follow_invite(self, result):
        """Tell the creator how the link stands and, while it is open, keep watching it."""
        self._stop_invite()
        if result["status"] == "invited":
            self._invite = result["token"]
            self._invite_task = asyncio.ensure_future(self._invite_loop(result["token"], result["seconds_left"]))
        await self._send_invite(result)

    async def _send_invite(self, result):
        status = result["status"]
        if status == "invited":
            url = reverse("games:challenge_link", args=[result["token"]])
            await self._send({**{k: v for k, v in result.items() if k != "status"}, "type": "invited", "url": url})
        elif status == "in_game":
            await self._send(self._game_message("in_game", result["game_id"]))
        else:
            await self._send({"type": "invite_closed", "reason": status})

    async def _invite_loop(self, token: str, seconds_left: int):
        """Keep the creator marked as waiting, and say when the link stops working."""
        try:
            while True:
                await asyncio.sleep(min(HEARTBEAT_SECONDS, seconds_left + 1))
                try:
                    result = await database_sync_to_async(instant_queue.watch_invite)(self.user.pk, token)
                except instant_queue.QueueBusy:
                    continue
                if result["status"] != "invited":
                    self._invite = None
                    await self._send_invite(result)
                    return
                seconds_left = result["seconds_left"]
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Instant invite loop failed for user %s", self.user.pk)

    async def _cancel_invite(self, token):
        token = token if isinstance(token, str) else self._invite
        self._stop_invite()
        if token is not None:
            await self._invite_call(instant_queue.cancel_invite, token)  # the creator's own link only
        await self._send({"type": "invite_closed", "reason": "cancelled"})

    async def _accept(self, token):
        if not isinstance(token, str) or not await self._allowed():
            return
        result = await self._invite_call(instant_queue.accept_invite, token)
        if result is None:
            return
        if result["status"] in ("matched", "in_game"):
            await self._announce(result)
            if result["status"] == "matched":
                await self._update_open_tables(result)
        else:
            await self._send_invite(result)

    def _stop_invite(self):
        self._invite = None
        task, self._invite_task = self._invite_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
    # ── Waiting: keep the queue entry fresh and offer ShiRi after 30 s ─────
    async def _wait_loop(self, game_type: str):
        started = last_beat = time.monotonic()
        offered = False
        try:
            while True:
                await asyncio.sleep(WAIT_TICK_SECONDS)
                now = time.monotonic()
                if not offered and game_type in SHIRI_GAME_TYPES and now - started >= SHIRI_OFFER_SECONDS:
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
        self._stop_invite()
        self._queued = False
        await self._send(event["data"])

    async def _send(self, payload: dict):
        await self.send(text_data=json.dumps(payload))
