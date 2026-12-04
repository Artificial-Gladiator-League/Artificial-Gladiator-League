"""Quick Pairing guests show in every lobby's Open Tables while they wait, and the row becomes a game."""
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.games import instant_queue
from apps.games.instant_consumer import InstantConsumer

User = get_user_model()
MEMORY_LAYER = override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})


def _guest(name):
    return User.objects.create_user(
        name, password=None, is_guest=True, is_instant_guest=True,
        guest_expires_at=timezone.now() + timezone.timedelta(days=3),
    )


async def _lobby_listener(layer, group):
    channel = await layer.new_channel()
    await layer.group_add(group, channel)
    return channel


async def _updates(layer, channel, count):
    out = []
    for _ in range(count):
        message = await layer.receive(channel)
        out.append(message["data"])
    return out


@MEMORY_LAYER
class InstantOpenTablesTests(TransactionTestCase):
    def setUp(self):
        self.a, self.b = _guest("guest_ot_a"), _guest("guest_ot_b")
        self.addCleanup(lambda: [instant_queue.cancel(u.pk) for u in (self.a, self.b)])

    @staticmethod
    def _comm(user):
        comm = WebsocketCommunicator(InstantConsumer.as_asgi(), "/ws/instant/")
        comm.scope["user"] = user
        return comm

    def test_queued_guest_is_announced_then_removed_on_cancel(self):
        import asyncio

        async def run():
            layer = get_channel_layer()
            lobby, guest_lobby = await _lobby_listener(layer, "lobby"), await _lobby_listener(layer, "lobby_guest")
            comm = self._comm(self.a)
            await comm.connect()
            await comm.send_json_to({"action": "queue", "game_type": "israelis"})
            for channel in (lobby, guest_lobby):
                (added,) = await _updates(layer, channel, 1)
                self.assertEqual(added["type"], "new_waiting_game")
                self.assertEqual(
                    (added["game"]["pk"], added["game"]["white_name"], added["game"]["queued"]),
                    ("q%d" % self.a.pk, "Guest #%d" % self.a.pk, True),
                )
            await comm.send_json_to({"action": "cancel"})
            (removed,) = await _updates(layer, lobby, 1)
            self.assertEqual((removed["type"], removed["game_pk"]), ("remove_waiting_game", "q%d" % self.a.pk))
            await comm.disconnect()

        asyncio.run(run())

    def test_pairing_replaces_the_waiting_row_with_the_matched_game(self):
        import asyncio

        async def run():
            layer = get_channel_layer()
            lobby = await _lobby_listener(layer, "lobby")
            first, second = self._comm(self.a), self._comm(self.b)
            await first.connect()
            await second.connect()
            await first.send_json_to({"action": "queue", "game_type": "israelis_holdem"})
            await _updates(layer, lobby, 1)  # the waiting row
            await second.send_json_to({"action": "queue", "game_type": "israelis_holdem"})
            removed_a, removed_b, matched = await _updates(layer, lobby, 3)
            self.assertEqual({removed_a["game_pk"], removed_b["game_pk"]}, {"q%d" % self.a.pk, "q%d" % self.b.pk})
            game = matched["game"]
            self.assertEqual((matched["type"], game["table_full"], game["instant"]), ("new_waiting_game", True, True))
            self.assertEqual({game["white_name"], game["joiner_name"]}, {"Guest #%d" % self.a.pk, "Guest #%d" % self.b.pk})
            await first.disconnect()
            await second.disconnect()

        asyncio.run(run())
