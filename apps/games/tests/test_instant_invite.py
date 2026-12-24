"""Challenge a friend: invite links over ws/instant/ and the invite page."""
import asyncio
import json
from unittest import mock

from channels.db import database_sync_to_async
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.games import instant_queue
from apps.games.models import Game
from apps.games.tests.test_instant_pairing import STARTING, _PairingCase, _drain, _games, _guest, _socket, _table

User = get_user_model()
new_guest = database_sync_to_async(_guest)


async def _say(comm, **message):
    await comm.send_json_to(message)
    return await comm.receive_json_from()


async def _invite(comm, game_type="israelis", time_control="5+1"):
    return await _say(comm, action="invite", game_type=game_type, time_control=time_control)


def _page(user, url):
    client = Client()
    if user is not None:
        client.force_login(user)
    return client.get(url)


page = database_sync_to_async(_page)


class InviteTests(_PairingCase):
    def test_accept_starts_one_game_with_the_creators_time_control_and_random_colours(self):
        async def run():
            for game_type in instant_queue.GAME_TYPES:
                with self.subTest(game_type=game_type):
                    await database_sync_to_async(Game.objects.all().delete)()
                    host, friend = await new_guest(), await new_guest()
                    first = await _socket(host)
                    invited = await _invite(first, game_type, "5+1")
                    self.assertEqual((invited["type"], invited["seconds_left"] > 590), ("invited", True))
                    self.assertEqual(invited["url"], reverse("games:challenge_link", args=[invited["token"]]))
                    self.assertEqual(instant_queue.waiting_entries(), [])  # private: not in the queue or lobby
                    second = await _socket(friend)
                    mine = await _say(second, action="accept", token=invited["token"])
                    theirs = await first.receive_json_from()
                    (game,) = await _games()
                    self.assertEqual({mine["type"], theirs["type"]}, {"matched"})
                    self.assertEqual({mine["color"], theirs["color"]}, {"white", "black"})
                    self.assertEqual({game.white_id, game.black_id}, {host.pk, friend.pk})
                    self.assertEqual(
                        (game.game_type, game.current_fen, game.time_control, game.white_time, game.increment),
                        (game_type, STARTING[game_type], "5+1", 300.0, 1))
                    self.assertEqual((game.is_instant_game, game.is_guest_game, game.white_fighter_id), (True, True, None))
                    await first.disconnect()
                    await second.disconnect()

        with mock.patch.object(instant_queue.random, "random", side_effect=[0.1, 0.9, 0.1]) as coin:
            asyncio.run(run())
        self.assertEqual(coin.call_count, 3)  # the seats are a coin toss

    def test_cancel_kills_the_link(self):
        async def run():
            host, friend = await new_guest(), await new_guest()
            first, second = await _socket(host), await _socket(friend)
            token = (await _invite(first))["token"]
            self.assertEqual(await _say(first, action="cancel_invite", token=token),
                             {"type": "invite_closed", "reason": "cancelled"})
            self.assertEqual(await _say(second, action="accept", token=token),
                             {"type": "invite_closed", "reason": "cancelled"})
            self.assertEqual(await _games(), [])
            response = await page(None, reverse("games:challenge_link", args=[token]))
            self.assertContains(response, "This invite was cancelled", status_code=410)
            await first.disconnect()
            await second.disconnect()

        asyncio.run(run())

    def test_only_the_creator_can_cancel(self):
        async def run():
            first, second = await _socket(await new_guest()), await _socket(await new_guest())
            token = (await _invite(first))["token"]
            await _say(second, action="cancel_invite", token=token)
            self.assertEqual(instant_queue.get_invite(token)["status"], "open")
            await first.disconnect()
            await second.disconnect()

        asyncio.run(run())

    def test_an_expired_link_cannot_be_used(self):
        async def run():
            host, friend = await new_guest(), await new_guest()
            first, second = await _socket(host), await _socket(friend)
            token = (await _invite(first))["token"]
            later = instant_queue.time.time() + instant_queue.INVITE_SECONDS + 1
            with mock.patch.object(instant_queue.time, "time", return_value=later):
                self.assertEqual(await _say(second, action="accept", token=token),
                                 {"type": "invite_closed", "reason": "expired"})
                response = await page(friend, reverse("games:challenge_link", args=[token]))
            self.assertContains(response, "This invite link has expired", status_code=410)
            self.assertEqual(await _games(), [])
            await first.disconnect()
            await second.disconnect()

        asyncio.run(run())

    def test_the_waiting_page_is_told_when_the_link_expires(self):
        async def run():
            comm = await _socket(await new_guest())
            await _invite(comm)
            self.assertEqual(await comm.receive_json_from(timeout=3), {"type": "invite_closed", "reason": "expired"})
            await comm.disconnect()

        with mock.patch.object(instant_queue, "INVITE_SECONDS", 0.2):
            asyncio.run(run())

    def test_a_second_visitor_is_refused_and_the_friend_can_come_back(self):
        async def run():
            host, friend, late = await new_guest(), await new_guest(), await new_guest()
            first, second, third = await _socket(host), await _socket(friend), await _socket(late)
            token = (await _invite(first))["token"]
            matched = await _say(second, action="accept", token=token)
            self.assertEqual(await _say(third, action="accept", token=token),
                             {"type": "invite_closed", "reason": "used"})
            again = await _say(second, action="accept", token=token)
            self.assertEqual((again["type"], again["game_id"]), ("in_game", matched["game_id"]))
            self.assertEqual(len(await _games()), 1)
            url = reverse("games:challenge_link", args=[token])
            self.assertContains(await page(late, url), "already used", status_code=410)
            self.assertEqual((await page(friend, url)).url, matched["url"])
            for comm in (first, second, third):
                await comm.disconnect()

        asyncio.run(run())

    def test_you_cannot_accept_your_own_link(self):
        async def run():
            host = await new_guest()
            first, other_tab = await _socket(host), await _socket(host)
            token = (await _invite(first))["token"]
            self.assertEqual(await _say(other_tab, action="accept", token=token),
                             {"type": "invite_closed", "reason": "own"})
            self.assertEqual(await _games(), [])
            self.assertEqual(instant_queue.get_invite(token)["status"], "open")
            response = await page(host, reverse("games:challenge_link", args=[token]))
            self.assertContains(response, "This is your own link")
            self.assertContains(response, "var MODE = 'host'")
            await first.disconnect()
            await other_tab.disconnect()

        asyncio.run(run())

    def test_link_is_not_used_up_while_the_creator_is_away(self):
        async def run():
            host, friend = await new_guest(), await new_guest()
            first, second = await _socket(host), await _socket(friend)
            token = (await _invite(first))["token"]
            await first.disconnect()
            self.assertEqual(await _say(second, action="accept", token=token),
                             {"type": "invite_closed", "reason": "away"})
            self.assertEqual(await _games(), [])
            back = await _socket(host)
            self.assertEqual((await _say(back, action="watch_invite", token=token))["type"], "invited")
            self.assertEqual((await _say(second, action="accept", token=token))["type"], "matched")
            await back.disconnect()
            await second.disconnect()

        asyncio.run(run())

    def test_a_new_link_replaces_the_old_one_and_a_busy_player_keeps_it_unused(self):
        async def run():
            host, friend, other = await new_guest(), await new_guest(), await new_guest()
            first, second = await _socket(host), await _socket(friend)
            old = (await _invite(first))["token"]
            token = (await _invite(first))["token"]
            self.assertEqual((await _say(second, action="accept", token=old))["reason"], "cancelled")
            busy = await database_sync_to_async(instant_queue._create_game)(host.pk, other.pk, "ishkuka")
            self.assertEqual((await _say(second, action="accept", token=token))["reason"], "busy")
            self.assertEqual(instant_queue.get_invite(token)["status"], "open")
            reply = await _invite(first)
            self.assertEqual((reply["type"], reply["game_id"]), ("in_game", busy.pk))
            await first.disconnect()
            await second.disconnect()

        asyncio.run(run())

    def test_bad_input_makes_no_link(self):
        async def run():
            comm = await _socket(await new_guest())
            for game_type, time_control in (("chess", "10+0"), ("israelis", "0+0"), ("israelis", None)):
                self.assertEqual((await _invite(comm, game_type, time_control))["type"], "error")
            self.assertEqual(await _say(comm, action="accept", token="nope"),
                             {"type": "invite_closed", "reason": "expired"})
            await comm.disconnect()

        asyncio.run(run())

    def test_pages_for_visitors_guests_and_signed_in_users(self):
        host = _guest()
        link = reverse("games:challenge_link",
                       args=[instant_queue.create_invite(host.pk, "ishkuka", "10+0")["token"]])
        create = reverse("games:challenge_new") + "?game=ishkuka"
        for user in (None, _guest()):
            self.assertContains(_page(user, create), "Create invite link")
            response = _page(user, link)
            self.assertContains(response, "var MODE = 'join'")
            self.assertEqual((response["Cache-Control"], response["X-Robots-Tag"]), ("no-store", "noindex, nofollow"))
        self.assertEqual(User.objects.count(), 2)  # viewing (a link preview) makes no guest

        member = User.objects.create_user("member", password="x")
        self.assertEqual(_page(member, create).url, reverse("games:lobby"))
        self.assertContains(_page(member, link), "signed in")
        self.assertEqual(instant_queue.get_invite(link.split("/")[-2])["status"], "open")
        self.assertEqual(_page(None, reverse("games:challenge_new") + "?game=chess").url,
                         reverse("games:experimental"))

    def test_challenge_buttons_are_on_the_experimental_page_only(self):
        html = Client().get(reverse("games:experimental")).content.decode()
        self.assertEqual(html.count("Challenge a friend"), 3)
        for game_type in instant_queue.GAME_TYPES:
            self.assertIn(f"{reverse('games:challenge_new')}?game={game_type}", html)
            self.assertIn(f"?game={game_type}&amp;start=1", html)
        self.assertNotIn(reverse("games:challenge_new"), Client().get(reverse("games:lobby")).content.decode())


class InviteHoldemLeakTests(_PairingCase):
    def test_link_page_and_messages_reveal_no_hand(self):
        secrets_ = ('"current_fen"', '"hands"', '"d:w:', '"d:b:', '"seed"', '"pool"', "israelis_holdem w {")

        async def run():
            host, friend, late = await new_guest(), await new_guest(), await new_guest()
            first, second = await _socket(host), await _socket(friend)
            invited = await _invite(first, "israelis_holdem")
            url = invited["url"]
            html = [(await page(user, url)).content.decode() for user in (None, host, friend)]
            messages = [invited, await _say(second, action="accept", token=invited["token"]),
                        await first.receive_json_from()]
            for message in messages:
                self.assertLessEqual(set(message), {"type", "token", "url", "game_type", "time_control",
                                                    "seconds_left", "game_id", "color"})

            # Deal, so there are real hands to leak; then look at the link again.
            (game,) = await _games()
            players = {host.pk: host, friend.pk: friend}
            white = await _table(game.pk, players[game.white_id])
            black = await _table(game.pk, players[game.black_id])
            await white.send_json_to({"type": "draft_auto"})
            while True:  # wait for the deal itself, so the checks below have something to find
                message = await white.receive_json_from(timeout=10)
                if len(message.get("israelis", {}).get("hands", {}).get("w", [])) == 8:
                    break
            await _drain(white)
            await _drain(black)
            html += [(await page(user, url)).content.decode() for user in (None, late)]
            for text in html + [json.dumps(m) for m in messages]:
                for secret in secrets_:
                    self.assertNotIn(secret, text)

            watcher = await _table(game.pk, late)
            for state in [m for m in await _drain(watcher) if "israelis" in m]:
                self.assertEqual((state["israelis"]["hands"], state["fen"]), ({"w": [], "b": []}, ""))
            for comm in (first, second, white, black, watcher):
                await comm.disconnect()

        asyncio.run(run())
