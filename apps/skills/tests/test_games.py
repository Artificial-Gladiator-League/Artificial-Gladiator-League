"""Every enabled game, end to end: build, fight, replay, challenge. Plus the rule words, and that a game that
is switched off is not offered anywhere."""
import re
from unittest import mock

import chess
from django.conf import settings
from django.core.cache import cache
from django.test import Client, override_settings

from apps.games import breakthrough_engine as bt
from apps.skills import conf, registry, replay, views
from apps.skills.engine import play_match
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.service import queue_match, run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_fights import page_url, status_url
from apps.skills.tests.test_views import NEW, form, visible_text
from apps.skills.tests import samples

ALL_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]
CHALLENGE = "/skills/challenge/"
ARENA = "/skills/arena/"
Status = SkillMatch.Status

# What the page of each game must contain (and the others must not).
BOARD_MARKERS = {
    "chess": "chessground-container",
    "breakthrough": "fm-board-wrap--breakthrough",
    "israelis": "window.IsraelisUI = ",
    "israelis_holdem": "window.IsraelisHoldemUI = ",
}
# Words that belong to one game only. Rule sentences and instructions for another game must not use them.
CHESS_WORDS = re.compile(r"\b(queens?|pawns?|castl\w+|knights?|bishops?|rooks?|check|squares?|center)\b", re.I)
DICE_WORDS = re.compile(r"\b(checkers?|tiles?|doubles?|bar|points?|pips?|dice)\b", re.I)


class GameFlowTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.owner_client, self.other_client = Client(), Client()
        self.owner_client.force_login(self.owner)
        self.other_client.force_login(self.other)

    def build(self, client, game, name):
        """Save a fighter the way a person does: pick two skills for the game in the builder and save.
        Saving starts no fight, so one against a test opponent is queued here and played as the worker would.
        Returns (fighter, that fight)."""
        first, second = list(registry.catalog(game))[:2]
        # A saved fighter carries its owner's gladiator name, so the owner takes the name for this fighter,
        # then goes back to a plain one (an owner's name is shown next to every published fighter).
        user = self.owner if client is self.owner_client else self.other
        self.give_name(user, name)
        before = SkillMatch.objects.count()
        response = client.post(NEW, form(name, {first: 6, second: -3}, game))
        self.give_name(user, "Gladiator Owl" if user is self.owner else "Gladiator Fox")
        self.assertEqual(response.status_code, 302, response.content.decode()[:300])
        self.assertEqual(response["Location"], "/users/profile/?tab=fighters")
        self.assertEqual(SkillMatch.objects.count(), before)          # saving starts no fight
        fighter = SkillFighter.objects.get(name=name)
        return fighter, self.play(fighter)

    def play(self, fighter, opponent=None):
        """Queue a fight of a saved fighter against a test opponent and play it as the worker would."""
        version = fighter.versions.order_by("-number").first()
        pair = [version.loadout, opponent or samples.opponent(fighter.game)]
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                match = queue_match(fighter.owner, fighter.game, pair, fighter_ids=(fighter.pk, None))
        return run_match_now(match.pk)

    def post_and_run(self, client, url, data):
        """Post a fight or challenge, then play it as the worker would."""
        with mock.patch("apps.skills.tasks.run_skill_match.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                response = client.post(url, data)
        self.assertEqual(response.status_code, 302, (getattr(response, "context", None) and response.context.get("errors"),
                                                     list(SkillMatch.objects.values_list("pk", "game", "status", "owner_id"))))
        return run_match_now(SkillMatch.objects.latest("pk").pk)


class EveryEnabledGameTests(GameFlowTestCase):
    def test_the_shipped_settings_turn_all_four_games_on(self):
        self.assertEqual(settings.SKILLS_ENABLED_GAMES, ALL_GAMES)
        self.assertEqual(conf.enabled_games(), ALL_GAMES)
        self.assertLessEqual(set(conf.enabled_games()), set(views.REPLAY_GAMES))
        self.assertEqual([game for game, _ in registry.enabled_game_choices()], ALL_GAMES)

    def test_build_fight_replay_and_challenge_for_each_game(self):
        for game in ALL_GAMES:
            with self.subTest(game=game):
                mine, first = self.build(self.owner_client, game, f"{game} mine")
                theirs, _ = self.build(self.other_client, game, f"{game} theirs")
                self.assertEqual((mine.game, theirs.game), (game, game))
                self.assertEqual((first.game, first.status, first.fighters[1]["kind"]), (game, Status.FINISHED, "fighter"))
                self.check_the_replay(self.owner_client, first)          # build -> its first fight -> replay

                match = self.play(mine, samples.fighters(game)[1])
                self.assertEqual((match.game, match.status), (game, Status.FINISHED))
                self.check_the_replay(self.owner_client, match)

                from apps.skills import fighters
                fighters.set_sharing(theirs, "publish", user=self.other)
                fighters.set_sharing(theirs, "accept_on", user=self.other)
                challenge = self.post_and_run(self.owner_client, CHALLENGE, {"mine": mine.pk, "target": theirs.pk})
                self.assertEqual((challenge.game, challenge.status), (game, Status.FINISHED))
                self.assertTrue(challenge.record_applied)
                for client in (self.owner_client, self.other_client):          # both owners get the replay
                    self.check_the_replay(client, challenge)
                mine.refresh_from_db()
                theirs.refresh_from_db()
                self.assertEqual(mine.wins + mine.losses + mine.draws, 1)
                self.assertEqual(theirs.wins + theirs.losses + theirs.draws, 1)

    def check_the_replay(self, client, match):
        game = match.game
        page = client.get(page_url(match)).content.decode()
        self.assertIn(BOARD_MARKERS[game], page)
        for other, marker in BOARD_MARKERS.items():
            if other != game:
                self.assertNotIn(marker, page, f"{game} page carries the {other} board")
        self.assertIn(f'data-game="{game}"', page)

        body = client.get(status_url(match)).json()
        self.assertEqual(body["state"], "done")
        data = body["replay"]
        self.assertEqual(data["game"], game)
        moves = data["moves"]
        self.assertTrue(moves)
        getattr(self, f"check_{game}_moves")(data)
        self.assertEqual(len(data["cards"]), 2)
        self.assertTrue(data["cards"][data["you"] or 0])               # you always see your own skills
        self.assertIn(data["outcome"]["kind"], ("win", "loss", "draw"))
        self.assertTrue(data["outcome"]["detail"])
        for message in data["messages"]:
            self.assertLess(message["ev"], len(moves))
            self.assertTrue(message["text"].startswith("Turn "))
            row = moves[message["ev"]]
            if game in ("chess", "breakthrough"):
                self.assertEqual(message["ev"] % 2, message["side"])
            else:           # the message is on a move of the fighter that decided it
                self.assertEqual(row.split(":")[1], "wb"[message["side"]], row)

    def check_chess_moves(self, data):
        board = chess.Board()
        for move in data["moves"]:
            self.assertIn(chess.Move.from_uci(move), board.legal_moves, move)
            board.push_uci(move)

    def check_breakthrough_moves(self, data):
        fen = bt.STARTING_FEN
        for move in data["moves"]:
            self.assertIn(move, bt.legal_moves(fen))
            grid, turn = bt._fen_to_grid(fen)
            (fr, fc), (tr, tc) = bt._sq_to_coords(move[:2]), bt._sq_to_coords(move[2:])
            grid[tr][tc], grid[fr][fc] = grid[fr][fc], "."
            fen = bt._grid_to_fen(grid, bt.BLACK if turn == bt.WHITE else bt.WHITE)
        self.assertNotIn("frames", data)         # the browser works the board out from the moves

    def check_israelis_moves(self, data):
        frames = data["frames"]
        self.assertEqual(len(frames), len(data["moves"]) + 1)
        for frame in frames:
            for color, sign in (("w", 1), ("b", -1)):       # no checker is ever lost or made up
                on_board = sum(n * sign for n in frame["points"] if n * sign > 0)
                self.assertEqual(on_board + frame["bar"][color] + frame["off"][color], 15)
        self.assertFalse(any(move.startswith("d:") for move in data["moves"]))     # deals are one marker each
        self.assertTrue(data["moves"][0].startswith("n:"))
        self.assertEqual(sorted(frames[1]["hands"]), ["b", "w"])
        self.assertEqual(len(frames[1]["hands"]["w"]), 14)                      # Israelis hands are open

    def check_israelis_holdem_moves(self, data):
        frames = data["frames"]
        self.assertEqual(len(frames), len(data["moves"]) + 1)
        self.assertTrue(all(frame["hands"] == {"w": [], "b": []} for frame in frames))    # no tile is ever shown
        self.assertTrue(any(frame["hand_counts"]["w"] for frame in frames))              # only how many are left
        self.assertNotIn("private_events", str(data))


class IsraelisTurnTests(SkillsTestCase):
    def test_a_turn_is_a_tile_with_all_its_steps_not_every_single_step(self):
        for game in ("israelis", "israelis_holdem"):
            ready = samples.fighters(game)
            result = play_match(game, [ready[0], samples.opponent(game)], seed="turns")
            tiles = [0, 0]
            for decision in result.decisions:
                if "/" not in decision["move"]:
                    tiles[decision["side"]] += 1
                self.assertEqual(decision["turn"], tiles[decision["side"]], (game, decision))
            self.assertGreater(len(result.decisions), sum(tiles))          # there were steps, and they shared a turn

    def test_a_turn_limit_covers_every_step_of_the_tile(self):
        from apps.skills.tests.test_engine import fighter
        loadout = fighter("israelis", ("bear_off", 10, {"until_turn": 1}), ("hit_opponent", 3, {}))
        result = play_match("israelis", [loadout, samples.opponent("israelis")], seed="limit")
        mine = [d for d in result.decisions if d["side"] == 0]
        self.assertGreater(len([d for d in mine if d["turn"] == 1]), 1)      # the first tile has several steps
        for decision in mine:
            if decision["turn"] > 1 and decision["fired"]:
                self.assertNotEqual(decision["fired"]["rule"], "bear_off")


class RuleWordsTests(SkillsTestCase):
    """Rule sentences and the instructions for an AI must be about the game they belong to."""

    def sentences(self, game):
        out = []
        for card in registry.catalog(game).values():
            out.append(card.sentence)
            out += [option.sentence for option in card.options]
        return out

    def test_sentences_of_the_dice_games_say_nothing_about_chess_and_the_reverse(self):
        for game in ALL_GAMES:
            for text in self.sentences(game):
                if game in ("israelis", "israelis_holdem"):
                    self.assertIsNone(CHESS_WORDS.search(text), (game, text))
                else:
                    self.assertIsNone(DICE_WORDS.search(text), (game, text))
        for text in self.sentences("breakthrough"):
            self.assertNotRegex(text, r"(?i)\b(check|queen|king)")

    def test_instructions_for_each_game_list_its_own_rules_and_explain_a_turn_correctly(self):
        for game in ALL_GAMES:
            text = registry.ai_prompt(game)
            self.assertIn(f'"game": "{game}"', text)
            self.assertIn(registry.GAME_LABELS[game], text)
            for other in ALL_GAMES:
                for name in registry.catalog(other):
                    if name not in registry.catalog(game):
                        self.assertNotIn(f'"{name}"', text, (game, name))
            self.assertNotRegex(text, r"(?i)json|repo|endpoint|hash")
            if game.startswith("israelis"):
                self.assertIn("A turn is one tile together with all the checker steps it gives.", text)
            else:
                self.assertIn("A turn is one move.", text)

    def test_the_ai_tab_example_is_about_the_game(self):
        client = Client()
        for game in ALL_GAMES:
            page = client.get(f"{NEW}?game={game}&tab=ai").content.decode()
            self.assertIn(registry.AI_EXAMPLES[game], page)
        self.assertNotIn("pieces", registry.AI_EXAMPLES["israelis"])


class BannedWordsInEveryGameTests(GameFlowTestCase):
    """The no-code pages of every game use plain words (the upload drop zone is the one allowed exception)."""

    def test_pages_instructions_and_rule_sentences_of_every_game(self):
        from apps.skills.tests.test_home import BANNED
        for game in ALL_GAMES:
            with self.subTest(game=game):
                mine, first = self.build(self.owner_client, game, f"{game} mine")
                pk = mine.pk
                urls = [f"{NEW}?game={game}", f"{NEW}?game={game}&tab=ai", f"{NEW}?game={game}&tab=upload", "/skills/",
                        ARENA, "/skills/challenges/", f"/skills/{pk}/edit/", f"/skills/{pk}/delete/",
                        f"/skills/{pk}/history/", f"/skills/{pk}/versions/1/", page_url(first)]
                for url in urls:
                    text = visible_text(self.owner_client.get(url), skip_drop_zone=True)
                    self.assertIsNone(BANNED.search(text), f"{url}: {BANNED.search(text)}")
                instructions = self.owner_client.get(f"/skills/{game}/instructions.txt").content.decode()
                self.assertIsNone(BANNED.search(instructions), BANNED.search(instructions))
                for card in registry.catalog(game).values():
                    for sentence in [card.sentence] + [option.sentence for option in card.options]:
                        self.assertIsNone(BANNED.search(sentence), sentence)


class DisabledGamesTests(GameFlowTestCase):
    """A game that is switched off is not offered on any page, and its URLs answer 404."""

    LABELS = {"breakthrough": "Breakthrough", "israelis_holdem": "Hold'em"}

    def test_nothing_about_a_switched_off_game_is_offered(self):
        fighters = {game: self.build(self.owner_client, game, f"{game} mine")[0] for game in ALL_GAMES}
        theirs = {game: self.build(self.other_client, game, f"{game} theirs")[0] for game in ALL_GAMES}
        from apps.skills import fighters as fighter_api
        for fighter in theirs.values():
            fighter_api.set_sharing(fighter, "publish", user=self.other)
            fighter_api.set_sharing(fighter, "accept_on", user=self.other)
        match = self.play(fighters["breakthrough"])

        with override_settings(SKILLS_ENABLED_GAMES=["chess", "israelis"]):
            self.assertEqual([game for game, _ in registry.enabled_game_choices()], ["chess", "israelis"])
            pages = [NEW, f"{NEW}?tab=ai", f"{NEW}?tab=upload", "/skills/", ARENA, "/skills/challenges/"]
            for url in pages:
                text = visible_text(self.owner_client.get(url), skip_drop_zone=True)
                for game, label in self.LABELS.items():
                    self.assertNotIn(label, text, f"{url} offers {game}")
                    self.assertNotIn(f"{game} mine", text, url)
                    self.assertNotIn(f"{game} theirs", text, url)
            profile = self.owner_client.get("/users/profile/?tab=fighters").content.decode()
            self.assertNotIn("breakthrough mine", profile)
            self.assertIn("chess mine", profile)

            for game in self.LABELS:
                self.assertEqual(self.owner_client.get(f"/skills/{game}/instructions.txt").status_code, 404)
                self.assertEqual(self.owner_client.get(f"/skills/{fighters[game].pk}/edit/").status_code, 404)
                before = SkillMatch.objects.count()
                refused = self.owner_client.post(CHALLENGE, {"mine": fighters[game].pk, "target": theirs[game].pk})
                self.assertIn(refused.status_code, (400, 404))
                self.assertEqual(SkillMatch.objects.count(), before)
            self.assertEqual(self.owner_client.get(page_url(match)).status_code, 404)
            self.assertEqual(self.owner_client.get(status_url(match)).status_code, 404)
            # A challenge to a game that is on still works.
            self.post_and_run(self.owner_client, CHALLENGE, {"mine": fighters["israelis"].pk, "target": theirs["israelis"].pk})

    def test_the_fight_page_only_serves_games_it_can_replay(self):
        self.assertEqual(set(views.REPLAY_GAMES), set(ALL_GAMES))
        self.assertTrue(set(registry.GAMES) <= set(views.REPLAY_GAMES))


class FoldedDealsTests(SkillsTestCase):
    def test_each_israelis_deal_is_one_marker_and_every_event_knows_its_row(self):
        ready = samples.fighters("israelis")
        result = play_match("israelis", [ready[0], samples.opponent("israelis")], seed="rows")
        events = result.moves
        moves, frames, where = replay.israelis_replay(events)
        deals = sum(1 for i, e in enumerate(events) if e.startswith("d:") and (i == 0 or not events[i - 1].startswith("d:")))
        self.assertEqual(len(moves), len([e for e in events if not e.startswith("d:")]) + deals)
        self.assertEqual(len(frames), len(moves) + 1)
        self.assertEqual(len(where), len(events))
        for i, event in enumerate(events):
            if event.startswith("d:"):
                self.assertTrue(moves[where[i]].startswith("n:"))
            else:
                self.assertEqual(moves[where[i]], event)
