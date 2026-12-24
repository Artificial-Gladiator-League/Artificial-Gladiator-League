"""Consumer tests for "Playing against ShiRi": the user's fighter (faked here) plays ShiRi.

``_preflight`` (which fighter plays) and ``_call_model`` (one fighter move) are replaced with fakes, so
these tests are about the game loop, the clocks and the forfeits. The fighter choice has its own tests below.
"""
import asyncio
import random
import threading
import time
from contextlib import ExitStack
from unittest import mock

import chess
from channels.testing import WebsocketCommunicator
from django.test import SimpleTestCase, TestCase

from apps.games import breakthrough_engine as bt
from apps.games.shiri_consumer import (
    _INSTANT_SHIRI, ShiRiConsumer, _ModelCtx, _preflight, running_instant_shiri_game,
)
from apps.shiri import ShiRi

MOD = "apps.games.shiri_consumer"
FIGHTER = "fighter-stub"


class _User:
    is_authenticated = True
    is_guest = False
    pk = 77
    ai_name = "Zeta"
    username = "zeta"


class _FastConsumer(ShiRiConsumer):
    budget_override = 0.05
    move_pause = 0
    pace_scale = 0   # no artificial pace wait unless a test asks for it
    max_plies = 300


class _SlowShiRiConsumer(_FastConsumer):
    budget_override = 6  # long enough that any delay in handling Stop / disconnect is obvious


def _comm(consumer_cls=_FastConsumer, user=None):
    comm = WebsocketCommunicator(consumer_cls.as_asgi(), "/ws/shiri/")
    comm.scope["user"] = user or _User()
    return comm


def _random_legal(game_type, fen):
    if game_type == "breakthrough":
        return random.choice(bt.legal_moves(fen))
    return random.choice(list(chess.Board(fen).legal_moves)).uci()


class _Patches:
    """Patch what the consumer reaches out to; ``model`` replaces the fighter's move."""

    def __init__(self, model=None, refusal=None):
        self.calls = []
        self.requested = []
        self._model = model
        self._refusal = refusal
        self.stack = ExitStack()

    def _fake_preflight(self, user, game_type, requested=None):
        self.requested.append((game_type, requested))
        if self._refusal is not None:
            return self._refusal
        return {"ok": True, "ctx": _ModelCtx(user.pk, FIGHTER, "Zeta", False)}

    def _fake_model(self, ctx, game_type, fen, player, ply=0):
        self.calls.append({"user_id": ctx.user_id, "game_type": game_type, "fen": fen, "player": player,
                           "fighter": ctx.fighter, "ply": ply})
        if self._model is not None:
            return self._model(game_type, fen), False
        return _random_legal(game_type, fen), False

    def __enter__(self):
        self.stack.enter_context(mock.patch(f"{MOD}._preflight", side_effect=self._fake_preflight))
        self.stack.enter_context(mock.patch(f"{MOD}._call_model", side_effect=self._fake_model))
        return self

    def __exit__(self, *exc):
        self.stack.close()


async def _until(comm, pred, timeout=30):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        msg = await comm.receive_json_from(timeout=max(0.1, end - loop.time()))
        if pred(msg):
            return msg


def _is_state(**want):
    def pred(msg):
        return msg["type"] == "game_state" and all(msg.get(k) == v for k, v in want.items())
    return pred


async def _first_state(comm, timeout=30):
    return await _until(comm, lambda m: m["type"] == "game_state", timeout)


async def _finished(comm, timeout=60):
    return await _until(comm, lambda m: m["type"] == "game_state" and m["status"] != "ongoing", timeout)


async def _start(comm, game_type="chess", color="white", thinking=3, **extra):
    await comm.send_json_to({"type": "new_game", "game_type": game_type, "color": color, "thinking": thinking, **extra})


class ShiRiTimeControlTests(SimpleTestCase):
    def test_lobby_options_are_accepted_and_clocks_get_the_increment(self):
        async def run():
            with _Patches():
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "white", base_minutes=1, increment=5, model_thinking=8)
                first = await _first_state(comm)
                self.assertEqual((first["base_minutes"], first["increment"], first["model_thinking"], first["thinking"]),
                                 (1, 5, 8, 3))
                self.assertEqual((first["white_time"], first["black_time"]), (60, 60))
                # three moves each: every move adds the 5 s increment, only real thinking time is charged
                state = await _until(comm, lambda m: m["type"] == "game_state" and m["status"] == "ongoing"
                                     and len(m["moves"]) == 6)
                await comm.disconnect()
            for side in ("white_time", "black_time"):
                self.assertGreater(state[side], 74, side)
                self.assertLessEqual(state[side], 75, side)

        asyncio.run(run())

    def test_values_outside_the_lobby_options_fall_back_to_the_lobby_defaults(self):
        async def run():
            with _Patches():
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "white", thinking=6, base_minutes=7, increment=4, model_thinking=4)
                first = await _first_state(comm)
                await comm.disconnect()
            self.assertEqual((first["base_minutes"], first["increment"], first["model_thinking"], first["thinking"]),
                             (3, 1, 5, 5))
            self.assertEqual(first["white_time"], 180)

        asyncio.run(run())

    def test_models_ai_thinking_time_is_a_pace_and_its_clock_keeps_running(self):
        class Paced(_FastConsumer):
            pace_scale = 1 / 3   # model_thinking=3 -> a 1 s wait

        async def run():
            with _Patches():
                comm = _comm(Paced)
                await comm.connect()
                await _start(comm, "chess", "black", base_minutes=3, increment=0, model_thinking=3)
                await _until(comm, _is_state(thinking_side="model", clock_active="white"))
                t = time.perf_counter()
                state = await _until(comm, lambda m: m["type"] == "game_state" and len(m["moves"]) == 1)
                waited = time.perf_counter() - t
                await comm.disconnect()
            self.assertGreaterEqual(waited, 0.9)             # the instant answer was held back to the pace
            self.assertTrue(178.8 < state["white_time"] < 179.2, state["white_time"])  # ...and it cost the model that time
            self.assertEqual((state["clock_active"], state["thinking_side"]), ("black", "shiri"))  # ShiRi's clock starts at once

        asyncio.run(run())

    def test_exactly_one_clock_runs_and_the_hand_over_has_no_gap(self):
        class Paced(_FastConsumer):
            pace_scale = 1 / 15   # model_thinking=3 -> 0.2 s
            move_pause = 0.1

        async def run():
            with _Patches():
                comm = _comm(Paced)
                await comm.connect()
                await _start(comm, "chess", "white", base_minutes=3, increment=0, model_thinking=3)
                first = await _until(comm, _is_state(status="ongoing", thinking_side="shiri"))
                t0 = time.perf_counter()
                seen, last = [first], first
                while len(last["moves"]) < 6:
                    last = await _until(comm, lambda m: m["type"] == "game_state")
                    seen.append(last)
                wall = time.perf_counter() - t0
                await comm.disconnect()
            # every state of a running game names exactly one running clock: whoever is to move
            for s in seen:
                self.assertEqual(s["status"], "ongoing")
                self.assertEqual(s["clock_active"], s["turn"], s)
                self.assertEqual(s["thinking_side"], "shiri" if s["turn"] == s["shiri_color"] else "model")
            # no gap and no overlap: the two clocks together lost exactly the real time that passed
            lost = 2 * 180 - last["white_time"] - last["black_time"]
            self.assertLess(abs(lost - wall), 0.3, (lost, wall))
            self.assertGreater(lost, 6 * 0.1)   # each of the 6 moves took at least the minimum turn time

        asyncio.run(run())

    def test_model_that_runs_out_of_time_loses_on_time(self):
        class TinyClock(_FastConsumer):
            clock_scale = 0.05   # 1 minute -> 3 seconds

        def slow(game_type, fen):
            time.sleep(1.6)
            return _random_legal(game_type, fen)

        async def run():
            with _Patches(model=slow):
                comm = _comm(TinyClock)
                await comm.connect()
                await _start(comm, "chess", "black", base_minutes=1, increment=0)
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual((final["status"], final["result"], final["reason"]), ("finished", "0-1", "timeout"))
            self.assertIn("ran out of time", final["message"])
            self.assertEqual(final["white_time"], 0)

        asyncio.run(run())


class ShiRiVsModelTests(SimpleTestCase):
    def test_anonymous_is_refused(self):
        async def run():
            comm = _comm()
            comm.scope["user"] = mock.Mock(is_authenticated=False)
            connected, _ = await comm.connect()
            self.assertFalse(connected)

        asyncio.run(run())

    def test_breakthrough_game_runs_to_the_end_with_the_users_own_model(self):
        async def run():
            with _Patches() as p:
                comm = _comm()
                await comm.connect()
                await _start(comm, "breakthrough", "white")
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual(final["status"], "finished")
            self.assertIn(final["result"], ("1-0", "0-1"))  # no draws in Breakthrough
            self.assertIn(final["reason"], ("breakthrough", "elimination", "no_moves"))
            self.assertEqual((final["model_color"], final["shiri_color"], final["model_name"]), ("black", "white", "Zeta"))
            # the fighter only ever ran as the user's own fighter, the version pinned for the game
            self.assertTrue(p.calls)
            self.assertEqual({(c["user_id"], c["game_type"], c["fighter"]) for c in p.calls},
                             {(77, "breakthrough", FIGHTER)})
            # FEN / move formats in both directions: replay the final move list with the site's engine
            fen = bt.STARTING_FEN
            seen = {}
            for i, uci in enumerate(final["moves"]):
                self.assertTrue(bt.is_legal_move(fen, uci), (i, uci))
                grid, turn = bt._fen_to_grid(fen)
                fr, fc = bt._sq_to_coords(uci[:2])
                tr, tc = bt._sq_to_coords(uci[2:])
                grid[tr][tc], grid[fr][fc] = grid[fr][fc], bt.EMPTY
                fen = bt._grid_to_fen(grid, bt._opponent_turn(turn))
                seen[fen] = i
            replay_fens = {bt.STARTING_FEN} | set(seen)
            for c in p.calls:
                self.assertIn(c["fen"], replay_fens)
                self.assertEqual(c["player"], c["fen"].split()[-1])
                self.assertEqual(c["player"], "b")  # the model plays black

        asyncio.run(run())

    def test_chess_fens_are_standard_and_game_is_drawn_at_max_length(self):
        class Short(_FastConsumer):
            max_plies = 10

        async def run():
            with _Patches() as p:
                comm = _comm(Short)
                await comm.connect()
                await _start(comm, "chess", "black")  # ShiRi black -> the model opens
                final = await _finished(comm)
                await comm.disconnect()
            if final["reason"] == "max_length":
                self.assertEqual((final["status"], final["result"]), ("finished", "1/2-1/2"))
                self.assertEqual(len(final["moves"]), 10)
            self.assertEqual(final["model_color"], "white")
            board = chess.Board()
            fens = {board.fen()}
            for uci in final["moves"]:
                board.push_uci(uci)
                fens.add(board.fen())
            self.assertTrue(p.calls)
            for c in p.calls:
                self.assertEqual(chess.Board(c["fen"]).fen(), c["fen"])  # canonical python-chess FEN
                self.assertIn(c["fen"], fens)
                self.assertEqual(c["player"], "w")

        asyncio.run(run())

    def test_illegal_move_forfeits_and_page_says_why(self):
        async def run():
            with _Patches(model=lambda g, fen: "e2e5") as p:
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "black")
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual((final["status"], final["result"], final["reason"]),
                             ("finished", "0-1", "forfeit_illegal_move"))
            self.assertIn("Zeta forfeited", final["message"])
            self.assertIn("e2e5", final["message"])
            self.assertEqual(final["moves"], [])  # no random replacement move was played
            self.assertEqual(len(p.calls), 1)

        asyncio.run(run())

    def test_bare_promotion_without_piece_letter_is_illegal_like_on_the_site(self):
        async def run():
            # a legal-looking pawn move that is not legal without a promotion piece must forfeit
            with _Patches(model=lambda g, fen: "e7e8") as p:
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "black")
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual(final["reason"], "forfeit_illegal_move")

        asyncio.run(run())

    def test_model_returning_none_forfeits(self):
        async def run():
            with _Patches(model=lambda g, fen: None):
                comm = _comm()
                await comm.connect()
                await _start(comm, "breakthrough", "black")
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual((final["status"], final["result"], final["reason"]),
                             ("finished", "0-1", "forfeit_no_move"))
            self.assertIn("no move", final["message"])

        asyncio.run(run())

    def test_model_timeout_forfeits(self):
        def slow(game_type, fen):
            time.sleep(1.5)
            return _random_legal(game_type, fen)

        async def run():
            with _Patches(model=slow), mock.patch(f"{MOD}._FIGHTER_TIMEOUT", 0.3):
                comm = _comm(_FastConsumer)
                await comm.connect()
                await _start(comm, "chess", "black")
                final = await _finished(comm)
                await comm.disconnect()
            self.assertEqual((final["result"], final["reason"]), ("0-1", "forfeit_timeout"))

        asyncio.run(run())

    def test_a_refused_start_names_the_problem_and_does_not_start(self):
        refusal = {"ok": False, "code": "no_fighter", "message": "You need a fighter to play Chess.",
                   "builder_url": "/skills/new/?game=chess", "upload_url": "/users/profile/?tab=skill-files"}

        async def run():
            with _Patches(refusal=refusal) as p:
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "white")
                msg = await _until(comm, lambda m: m["type"] == "start_refused")
                self.assertEqual((msg["code"], msg["builder_url"], msg["upload_url"]),
                                 ("no_fighter", "/skills/new/?game=chess", "/users/profile/?tab=skill-files"))
                self.assertTrue(await comm.receive_nothing(timeout=0.5))
                await comm.disconnect()
            self.assertEqual(p.calls, [])

        asyncio.run(run())

    def test_the_chosen_fighter_is_sent_to_the_server_check(self):
        async def run():
            with _Patches() as p:
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "white", fighter="file")
                await _first_state(comm)
                await comm.disconnect()
            self.assertEqual(p.requested, [("chess", "file")])

        asyncio.run(run())

    def test_stop_while_the_model_is_thinking(self):
        release = threading.Event()

        def blocked(game_type, fen):
            release.wait(10)
            return _random_legal(game_type, fen)

        async def run():
            with _Patches(model=blocked):
                comm = _comm()
                await comm.connect()
                await _start(comm, "chess", "black")  # the model moves first
                await _until(comm, _is_state(thinking_side="model"))
                t = time.perf_counter()
                await comm.send_json_to({"type": "stop"})
                final = await _until(comm, _is_state(status="stopped"), timeout=3)
                self.assertLess(time.perf_counter() - t, 2)
                self.assertEqual((final["result"], final["reason"]), (None, "stopped"))
                release.set()  # the late model answer must be discarded
                self.assertTrue(await comm.receive_nothing(timeout=1.0))
                await comm.disconnect()

        asyncio.run(run())

    def test_stop_while_shiri_is_thinking(self):
        async def run():
            with _Patches() as p:
                comm = _comm(_SlowShiRiConsumer)
                await comm.connect()
                await _start(comm, "chess", "white")  # ShiRi moves first and thinks for 6 s
                await _until(comm, _is_state(thinking_side="shiri"))
                t = time.perf_counter()
                await comm.send_json_to({"type": "stop"})
                final = await _until(comm, _is_state(status="stopped"), timeout=3)
                self.assertLess(time.perf_counter() - t, 2)
                self.assertEqual(final["moves"], [])
                self.assertTrue(await comm.receive_nothing(timeout=1.0))  # ShiRi's late move is discarded
                await comm.disconnect()
            self.assertEqual(p.calls, [])

        asyncio.run(run())

    def test_new_game_replaces_the_running_game_and_resets_shiri(self):
        async def run():
            with _Patches() as p:
                comm = _comm(_SlowShiRiConsumer)
                await comm.connect()
                await _start(comm, "chess", "white")
                await _until(comm, _is_state(thinking_side="shiri"))
                t = time.perf_counter()
                await _start(comm, "breakthrough", "white", 5)
                state = await _until(comm, _is_state(game_type="breakthrough"), timeout=5)
                self.assertLess(time.perf_counter() - t, 3)
                self.assertEqual((state["moves"], state["thinking"]), ([], 5))
                await comm.disconnect()

        asyncio.run(run())

    def test_disconnect_mid_game_aborts_shiri_and_closes_it(self):
        async def run():
            with _Patches(), \
                    mock.patch.object(ShiRi, "abort", autospec=True, side_effect=ShiRi.abort) as abort, \
                    mock.patch.object(ShiRi, "close", autospec=True, side_effect=ShiRi.close) as close:
                comm = _comm(_SlowShiRiConsumer)
                await comm.connect()
                await _start(comm, "chess", "white")
                await _until(comm, _is_state(thinking_side="shiri"))
                t = time.perf_counter()
                await comm.disconnect()
                self.assertLess(time.perf_counter() - t, 3)
                abort.assert_called()
                close.assert_called_once()

        asyncio.run(run())


class _InstantUser(_User):
    pk = 88
    username = "guest_abc"
    is_guest = True
    is_instant_guest = True


class _SlowClockConsumer(_FastConsumer):
    clock_scale = 0.002  # 10 real minutes -> about 1.2 s, so a game left alone runs out of time quickly


class InstantShiriResumeTests(SimpleTestCase):
    """An instant guest's Israelis game against ShiRi survives the socket closing and is resumed."""

    def setUp(self):
        _INSTANT_SHIRI.clear()
        self.addCleanup(_INSTANT_SHIRI.clear)

    def test_left_game_keeps_running_and_the_next_connection_continues_it(self):
        async def run():
            user = _InstantUser()
            first = _comm(_SlowShiRiConsumer, user)
            await first.connect()
            await _start(first, "israelis_holdem", "white")
            await _until(first, _is_state(status="ongoing"))
            self.assertEqual(running_instant_shiri_game(88), "israelis_holdem")
            await first.disconnect()  # closed tab / lost connection / navigated away
            self.assertEqual(running_instant_shiri_game(88), "israelis_holdem")

            second = _comm(_SlowShiRiConsumer, user)  # the nav link opens the page, which reconnects
            await second.connect()
            state = await _until(second, _is_state(status="ongoing"))
            self.assertEqual(state["game_type"], "israelis_holdem")
            owner = _INSTANT_SHIRI[88]
            token = owner.token
            await second.send_json_to({"type": "new_game", "auto": True, "game_type": "israelis", "color": "white"})
            await asyncio.sleep(0.3)
            self.assertEqual((owner.token, owner.game_type), (token, "israelis_holdem"))  # not restarted

            await second.send_json_to({"type": "stop"})
            await _until(second, _is_state(status="stopped"))
            self.assertIsNone(running_instant_shiri_game(88))  # the link disappears when the game ends
            await second.disconnect()
            self.assertNotIn(88, _INSTANT_SHIRI)

        asyncio.run(run())

    def test_game_left_alone_ends_on_time_and_is_released(self):
        async def run():
            comm = _comm(_SlowClockConsumer, _InstantUser())
            await comm.connect()
            await _start(comm, "israelis", "white")
            await _until(comm, _is_state(status="ongoing"))
            owner = _INSTANT_SHIRI[88]
            await comm.disconnect()
            for _ in range(150):
                if 88 not in _INSTANT_SHIRI:
                    break
                await asyncio.sleep(0.1)
            self.assertNotIn(88, _INSTANT_SHIRI)
            self.assertIsNone(running_instant_shiri_game(88))
            self.assertEqual(owner.status, "finished")

        asyncio.run(run())

    def test_registered_users_game_still_ends_with_the_socket(self):
        async def run():
            with _Patches():
                comm = _comm(_SlowShiRiConsumer)
                await comm.connect()
                await _start(comm, "chess", "white")
                await _until(comm, _is_state(thinking_side="shiri"))
                await comm.disconnect()
                self.assertIsNone(running_instant_shiri_game(77))

        asyncio.run(run())


class InstantShiriIshkukaTests(SimpleTestCase):
    def setUp(self):
        _INSTANT_SHIRI.clear()
        self.addCleanup(_INSTANT_SHIRI.clear)

    def test_instant_guest_plays_ishkuka_against_shiri(self):
        async def run():
            user = _InstantUser()
            comm = _comm(user=user)
            await comm.connect()
            await _start(comm, "ishkuka", "black")
            state = await _until(comm, _is_state(game_type="ishkuka", status="ongoing", turn="white"))
            self.assertEqual((state["clock_active"], state["human_color"]), ("white", "white"))
            self.assertIn("d4d6", state["ishkuka"]["moves"])
            await comm.send_json_to({"type": "ishkuka_move", "move": "a1a12"})
            self.assertEqual((await _until(comm, lambda m: m["type"] == "error"))["message"], "Illegal move.")
            await comm.send_json_to({"type": "ishkuka_move", "move": "d4d6"})
            reply = await _until(comm, lambda m: m["type"] == "game_state" and len(m["moves"]) == 2)
            self.assertEqual((reply["moves"][0], reply["turn"]), ("d4d6", "white"))
            self.assertEqual(running_instant_shiri_game(88), "ishkuka")  # survives leaving, like the others
            await comm.send_json_to({"type": "stop"})
            await _until(comm, _is_state(status="stopped"))
            await comm.disconnect()

        asyncio.run(run())

    def test_registered_users_cannot_start_ishkuka(self):
        async def run():
            with _Patches():
                comm = _comm()
                await comm.connect()
                await _start(comm, "ishkuka", "black")
                self.assertEqual((await _first_state(comm))["game_type"], "chess")
                await comm.disconnect()

        asyncio.run(run())


class IsraelisDealClockTests(SimpleTestCase):
    def _consumer(self, game_type):
        from apps.games import israelis_engine as isr_engine
        from apps.games import israelis_holdem_engine as holdem_engine

        consumer = ShiRiConsumer.__new__(ShiRiConsumer)
        consumer.game_type = game_type
        consumer.isr = (holdem_engine if game_type == "israelis_holdem" else isr_engine).new_state()
        consumer._isr_dealt_round = 0
        consumer.clock_color = None
        consumer.turn_started = None
        return consumer

    def test_clock_starts_after_the_deal_is_shown(self):
        from apps.games import israelis_engine as isr_engine

        consumer = self._consumer("israelis")
        isr_engine.draft_auto(consumer.isr)
        consumer._start_clock(0, at=time.monotonic())
        self.assertAlmostEqual(consumer._until_clock_start(), isr_engine.deal_animation_seconds(consumer.isr), delta=0.1)
        self.assertEqual(consumer._spent(), 0.0)
        consumer._start_clock(1, at=time.monotonic())  # same deal: no second wait
        self.assertEqual(consumer._until_clock_start(), 0.0)

    def test_holdem_clock_starts_at_once(self):
        from apps.games import israelis_holdem_engine as holdem_engine

        consumer = self._consumer("israelis_holdem")
        holdem_engine.draft_auto(consumer.isr)
        consumer._start_clock(0, at=time.monotonic())
        self.assertEqual(consumer._until_clock_start(), 0.0)

class PreflightTests(TestCase):
    """Which of the user's fighters plays ShiRi: checked on the server, from the user's own slots."""

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model
        cls.user = get_user_model().objects.create_user("zeta", password="pw")
        cls.other = get_user_model().objects.create_user("omega", password="pw")

    def test_no_fighter_refuses_with_links_to_the_builder_and_the_upload(self):
        result = _preflight(self.user, "breakthrough", None)
        self.assertEqual((result["ok"], result["code"]), (False, "no_fighter"))
        self.assertIn("Breakthrough", result["message"])
        self.assertIn("/skills/new/?game=breakthrough", result["builder_url"])
        self.assertIn("tab=skill-files", result["upload_url"])

    def test_one_fighter_is_used_and_two_need_a_choice(self):
        from apps.skills.testing import give_fighter

        built = give_fighter(self.user, "chess", "built")
        result = _preflight(self.user, "chess", None)
        self.assertEqual((result["ok"], result["ctx"].fighter), (True, built))
        file = give_fighter(self.user, "chess", "file")
        self.assertEqual(_preflight(self.user, "chess", None)["code"], "choose_fighter")
        self.assertEqual(_preflight(self.user, "chess", "file")["ctx"].fighter, file)
        self.assertEqual(_preflight(self.user, "chess", "built")["ctx"].fighter, built)

    def test_a_fighter_of_someone_else_or_another_game_is_never_picked(self):
        from apps.skills.testing import give_fighter

        give_fighter(self.other, "chess", "built")
        self.assertEqual(_preflight(self.user, "chess", "built")["code"], "no_fighter")
        give_fighter(self.user, "chess", "built")
        self.assertEqual(_preflight(self.user, "chess", "file")["code"], "bad_fighter")
        self.assertEqual(_preflight(self.user, "breakthrough", "built")["code"], "no_fighter")

    def test_the_version_is_the_newest_at_the_moment_the_game_starts(self):
        from apps.skills import fighters
        from apps.skills.testing import fighter_loadout, give_fighter

        give_fighter(self.user, "chess", "built")
        fighter = fighters.slot_fighter(self.user, "chess")
        before = _preflight(self.user, "chess", None)["ctx"].fighter
        fighters.save_version(fighter, fighter_loadout("chess", self.user.ai_name, weight=1), editor=self.user)
        after = _preflight(self.user, "chess", None)["ctx"].fighter
        self.assertEqual((before.number, after.number), (1, 2))   # a running game keeps `before`


class IsraelisFighterTurnTests(SimpleTestCase):
    def test_the_fighter_plays_a_whole_turn_and_done_is_pressed_after_the_pace_wait(self):
        from apps.games import israelis_engine as E

        calls = []

        def fake_turn(ctx, game_type, state):
            calls.append((ctx.fighter, game_type))
            s = E.copy_state(state)
            actions = []
            color = s["turn"]
            turns0 = s["turns"]
            while not s["result"] and s["phase"] == "play" and s["turns"] == turns0:
                kind = E.decision(s)
                act = ("done", {}) if kind == E.DECISION_DONE else E.answer_to_action(s, E.legal_answers(s)[0])
                E.perform(s, color, act[0], act[1])
                actions.append(act)
            return actions

        async def run():
            with mock.patch(f"{MOD}._preflight", side_effect=lambda u, g, r=None: {
                    "ok": True, "ctx": _ModelCtx(u.pk, FIGHTER, "Zeta", False)}), \
                    mock.patch(f"{MOD}._call_turn", side_effect=fake_turn):
                comm = _comm(_FastConsumer)
                await comm.connect()
                await _start(comm, "israelis", "black", player="model")
                state = await _until(comm, lambda m: m["type"] == "game_state" and m.get("israelis_player") == "model"
                                     and m["status"] == "ongoing" and len(calls) >= 2, timeout=30)
                await comm.disconnect()
            self.assertTrue(calls)
            self.assertEqual({c for c in calls}, {(FIGHTER, "israelis")})

        asyncio.run(run())
