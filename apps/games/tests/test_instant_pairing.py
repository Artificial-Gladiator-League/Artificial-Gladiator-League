"""Quick pairing (ws/instant/) for Ishkuka, Israelis and Israelis Hold'em, and Ishkuka play after it."""
import asyncio
import itertools
import json
from unittest import mock

from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.games import instant_consumer, instant_queue, instant_runtime, ishkuka_engine
from apps.games import israelis_engine, israelis_holdem_engine
from apps.games.consumers import GameConsumer
from apps.games.instant_consumer import InstantConsumer
from apps.games.models import Game

User = get_user_model()
SETTINGS = override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
STARTING = {
    "israelis": israelis_engine.STARTING_FEN,
    "israelis_holdem": israelis_holdem_engine.STARTING_FEN,
    "ishkuka": ishkuka_engine.STARTING_FEN,
}
_serial = itertools.count(1)


def _guest():
    return User.objects.create_user(
        f"guest_pair{next(_serial)}", password=None, is_guest=True, is_instant_guest=True,
        guest_expires_at=timezone.now() + timezone.timedelta(days=3),
    )


async def _socket(user):
    comm = WebsocketCommunicator(InstantConsumer.as_asgi(), "/ws/instant/")
    comm.scope["user"] = user
    connected, _ = await comm.connect()
    assert connected
    return comm


async def _queue(comm, game_type):
    await comm.send_json_to({"action": "queue", "game_type": game_type})
    return await comm.receive_json_from()


async def _table(game_id, user):
    comm = WebsocketCommunicator(GameConsumer.as_asgi(), f"/ws/games/{game_id}/")
    comm.scope["user"] = user
    comm.scope["url_route"] = {"kwargs": {"game_id": str(game_id)}}
    connected, _ = await comm.connect()
    assert connected
    return comm


async def _drain(comm):
    out = []
    while not await comm.receive_nothing(timeout=0.15, interval=0.01):
        out.append(await comm.receive_json_from())
    return out


@database_sync_to_async
def _games():
    return list(Game.objects.filter(is_instant_game=True))


@SETTINGS
class _PairingCase(TransactionTestCase):
    def setUp(self):
        cache.clear()
        instant_runtime._connected.clear()
        instant_runtime._absent.clear()
        self.addCleanup(instant_runtime._connected.clear)
        self.addCleanup(instant_runtime._absent.clear)
        patcher = mock.patch.object(instant_runtime, "ensure_running")  # no background sweep in tests
        patcher.start()
        self.addCleanup(patcher.stop)


class QuickPairingTests(_PairingCase):
    def _each_game(self, scenario):
        for game_type in instant_queue.GAME_TYPES:
            with self.subTest(game_type=game_type):
                cache.clear()
                Game.objects.all().delete()
                asyncio.run(scenario(game_type, _guest(), _guest()))

    def test_the_three_experimental_games_are_paired(self):
        self.assertEqual(set(instant_queue.GAME_TYPES), set(STARTING))

    def test_match(self):
        async def scenario(game_type, a, b):
            first, second = await _socket(a), await _socket(b)
            self.assertEqual((await _queue(first, game_type))["type"], "queued")
            mine = await _queue(second, game_type)
            theirs = await first.receive_json_from()
            (game,) = await _games()
            self.assertEqual({mine["type"], theirs["type"]}, {"matched"})
            self.assertEqual({mine["color"], theirs["color"]}, {"white", "black"})
            self.assertEqual((mine["game_id"], theirs["game_id"]), (game.pk, game.pk))
            self.assertEqual((game.game_type, game.current_fen, game.time_control),
                             (game_type, STARTING[game_type], "10+0"))
            self.assertEqual({game.white_id, game.black_id}, {a.pk, b.pk})
            self.assertEqual(instant_queue.waiting_entries(), [])
            await first.disconnect()
            await second.disconnect()

        self._each_game(scenario)

    def test_cancel(self):
        async def scenario(game_type, a, b):
            first, second = await _socket(a), await _socket(b)
            await _queue(first, game_type)
            await first.send_json_to({"action": "cancel"})
            self.assertEqual((await first.receive_json_from())["type"], "queue_cancelled")
            self.assertEqual((await _queue(second, game_type))["type"], "queued")
            self.assertEqual(await _games(), [])
            await first.disconnect()
            await second.disconnect()

        self._each_game(scenario)

    def test_disconnect(self):
        async def scenario(game_type, a, b):
            first = await _socket(a)
            await _queue(first, game_type)
            await first.disconnect()
            self.assertEqual(instant_queue.waiting_entries(), [])
            second = await _socket(b)
            self.assertEqual((await _queue(second, game_type))["type"], "queued")
            self.assertEqual(await _games(), [])
            await second.disconnect()

        self._each_game(scenario)

    def test_double_click(self):
        async def scenario(game_type, a, b):
            first = await _socket(a)
            await _queue(first, game_type)
            self.assertEqual((await _queue(first, game_type))["type"], "queued")
            self.assertEqual([e["uid"] for e in instant_queue.waiting_entries()], [a.pk])
            self.assertEqual(await _games(), [])
            await first.disconnect()

        self._each_game(scenario)

    def test_two_tabs_never_pair_with_themselves_or_twice(self):
        async def scenario(game_type, a, b):
            tab1, tab2, other = await _socket(a), await _socket(a), await _socket(b)
            await _queue(tab1, game_type)
            self.assertEqual((await _queue(tab2, game_type))["type"], "queued")
            self.assertEqual(await _games(), [])
            await _queue(other, game_type)
            for tab in (tab1, tab2):
                self.assertEqual((await tab.receive_json_from())["type"], "matched")
            self.assertEqual(len(await _games()), 1)
            self.assertEqual(instant_queue.waiting_entries(), [])
            for comm in (tab1, tab2, other):
                await comm.disconnect()

        self._each_game(scenario)

    def test_different_games_never_pair_and_a_guest_waits_for_one_game_only(self):
        async def run():
            sockets = []
            for game_type in instant_queue.GAME_TYPES:
                user = await database_sync_to_async(_guest)()
                sockets.append((await _socket(user), user))
                self.assertEqual((await _queue(sockets[-1][0], game_type))["type"], "queued")
            self.assertEqual(await _games(), [])
            second_tab = await _socket(sockets[0][1])
            reply = await _queue(second_tab, "ishkuka")
            self.assertEqual(reply, {"type": "queued", "game_type": instant_queue.GAME_TYPES[0]})
            self.assertEqual(len(instant_queue.waiting_entries()), 3)
            for comm, _ in sockets:
                await comm.disconnect()
            await second_tab.disconnect()

        asyncio.run(run())

    def test_ishkuka_never_offers_shiri(self):
        async def run():
            for game_type, offered in (("israelis", True), ("ishkuka", False)):
                comm = await _socket(await database_sync_to_async(_guest)())
                await _queue(comm, game_type)
                self.assertEqual("offer_shiri" in [m["type"] for m in await _drain(comm)], offered, game_type)
                await comm.disconnect()

        with mock.patch.object(instant_consumer, "SHIRI_OFFER_SECONDS", 0), \
                mock.patch.object(instant_consumer, "WAIT_TICK_SECONDS", 0.01):
            asyncio.run(run())


class IshkukaTableTests(_PairingCase):
    def setUp(self):
        super().setUp()
        a, b = _guest(), _guest()
        self.game = Game.objects.create(
            white=a, black=b, game_type="ishkuka", current_fen=ishkuka_engine.STARTING_FEN,
            time_control="10+0", white_time=600, black_time=600, increment=0,
            status=Game.Status.WAITING, is_guest_game=True, is_instant_game=True,
        )
        self.a, self.b = a, b

    def test_starts_when_both_arrive_and_the_server_validates_every_move(self):
        async def run():
            white = await _table(self.game.pk, self.a)
            black = await _table(self.game.pk, self.b)
            watcher = await _table(self.game.pk, await database_sync_to_async(_guest)())
            states = [m for m in await _drain(white) if m["type"] == "game_state"]
            self.assertEqual((states[-1]["status"], states[-1]["clock_active"]), ("ongoing", "white"))
            self.assertIn("e4e6", states[-1]["ishkuka"]["moves"])
            await _drain(black)
            await _drain(watcher)

            for comm, message in (
                (black, {"type": "ishkuka_move", "move": "e9e7"}),   # not Black's turn
                (watcher, {"type": "ishkuka_move", "move": "e4e6"}),  # not a player
                (white, {"type": "ishkuka_move", "move": "a1a12"}),   # illegal
                (white, {"type": "move", "uci": "a2a3"}),             # the chess path is closed
                (white, {"type": "start"}),
            ):
                await comm.send_json_to(message)
                self.assertEqual((await comm.receive_json_from())["type"], "error", message)
                await _drain(comm)
            game = await database_sync_to_async(Game.objects.get)(pk=self.game.pk)
            self.assertEqual((game.current_fen, game.move_list), (ishkuka_engine.STARTING_FEN, []))

            await white.send_json_to({"type": "ishkuka_move", "move": "e4e6"})
            for comm in (white, black, watcher):
                state = (await _drain(comm))[-1]
                self.assertEqual((state["move_list"], state["turn"]), (["e4e6"], "black"))
            await black.send_json_to({"type": "resign"})
            over = [m for m in await _drain(white) if m["type"] == "game_over"]
            self.assertEqual((over[0]["result"], over[0]["reason"]), ("1-0", "resignation"))
            for comm in (white, black, watcher):
                await comm.disconnect()

        asyncio.run(run())

    def test_an_expired_clock_loses_on_time(self):
        Game.objects.filter(pk=self.game.pk).update(
            status=Game.Status.ONGOING, last_move_at=timezone.now() - timezone.timedelta(seconds=601))
        with mock.patch.object(instant_runtime, "_group_send"), \
                mock.patch("apps.games.instant_lobby.broadcast_removed"):
            self.assertTrue(instant_runtime._flag_if_expired(self.game.pk, timezone.now()))
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.winner_id), (Game.Status.TIMEOUT_WHITE, self.b.pk))

    def test_pages_and_replay(self):
        Game.objects.filter(pk=self.game.pk).update(
            status=Game.Status.WHITE_WINS, result="1-0", move_list=["e4e6", "e9e7"])
        for user in (self.a, None):
            client = Client()
            if user:
                client.force_login(user)
            for name in ("games:game_detail", "games:spectate"):
                html = client.get(reverse(name, args=[self.game.pk])).content.decode()
                self.assertIn("window.IshkukaUI", html)
                for piece in ("wQ", "bP"):
                    self.assertIn(f"img/pieces/ishkuka/{piece}.svg", html)
                self.assertIn(reverse("games:experimental"), html)
                self.assertNotIn("?quick=ishkuka", html)  # pairing is offered on the Experimental page only
            data = client.get(reverse("games:ishkuka_replay", args=[self.game.pk])).json()
            self.assertEqual((data["events"], len(data["snapshots"])), (["Start", "e4e6", "e9e7"], 3))
        self.assertIn("?quick=ishkuka", Client().get(reverse("games:experimental")).content.decode())


class HoldemPairingLeakTests(_PairingCase):
    def test_pairing_and_watching_reveal_no_hand(self):
        async def run():
            layer = get_channel_layer()
            lobby = await layer.new_channel()
            await layer.group_add("lobby", lobby)
            a, b, c = [await database_sync_to_async(_guest)() for _ in range(3)]
            first, second = await _socket(a), await _socket(b)
            seen = [await _queue(first, "israelis_holdem"), await _queue(second, "israelis_holdem")]
            seen.append(await first.receive_json_from())
            for message in seen:
                self.assertLessEqual(set(message), {"type", "game_type", "game_id", "url", "color"})
            game_id = seen[-1]["game_id"]

            (game,) = await _games()
            players = {game.white_id: a if a.pk == game.white_id else b, game.black_id: a if a.pk == game.black_id else b}
            white = await _table(game_id, players[game.white_id])
            black = await _table(game_id, players[game.black_id])
            watcher = await _table(game_id, c)
            await white.send_json_to({"type": "draft_auto"})
            own = {}
            for name, comm in (("w", white), ("b", black)):
                states = [m for m in await _drain(comm) if m["type"] == "game_state"]
                own[name] = states[-1]["israelis"]["hands"]
            self.assertEqual((len(own["w"]["w"]), own["w"]["b"], len(own["b"]["b"]), own["b"]["w"]), (8, [], 8, []))

            public = await _drain(watcher)
            while not lobby_empty(layer, lobby):
                public.append((await layer.receive(lobby))["data"])
            self.assertTrue(any(m.get("israelis", {}).get("phase") == "play" for m in public))
            for message in public:
                if "israelis" in message:
                    self.assertEqual(message["israelis"]["hands"], {"w": [], "b": []})
                    self.assertEqual(message["fen"], "")
                text = json.dumps(message)
                for secret in ('"current_fen"', '"d:w:', '"d:b:', '"seed"', '"pool"', "israelis_holdem w {"):
                    self.assertNotIn(secret, text)
            for comm in (first, second, white, black, watcher):
                await comm.disconnect()

        asyncio.run(run())


def lobby_empty(layer, channel) -> bool:
    queue = layer.channels.get(channel)
    return queue is None or queue.empty()
