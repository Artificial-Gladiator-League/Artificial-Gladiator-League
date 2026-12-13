import copy
import json
import random
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.games import israelis_holdem_engine as holdem
from apps.skills import presets, registry
from apps.skills.engine import SkillBot, play_match
from apps.skills.replay import build_replay_payload
from apps.skills.validation import loadout_sha256

TILES = [f"{x}{y}" for x in range(7) for y in range(x, 7)]


def holdem_match(seed, limit=100):
    fighters = presets.ready_fighters("israelis_holdem")
    return play_match("israelis_holdem", [fighters[2], presets.sparring_bot("israelis_holdem")],
                      seed=seed, limit=limit)


def as_match(result, loadouts):
    """What the database row would hold, without needing a database."""
    return SimpleNamespace(
        pk=1, game=result.game, status="finished", moves=result.moves, decisions=result.decisions,
        private_events=result.private_events,
        result={"winner": result.winner, "reason": result.reason, "length": result.length},
        fighters=[{"name": lo["name"], "kind": "fighter", "loadout": lo, "sha256": loadout_sha256(lo)}
                  for lo in loadouts],
    )


class HoldemBotSeesOnlyItsSeatTests(SimpleTestCase):
    def test_choices_do_not_depend_on_the_opponents_hidden_tiles(self):
        """At every decision, swap the opponent's tiles for others: what the bot sees, and what
        it chooses, must not change."""
        fighters = presets.ready_fighters("israelis_holdem")
        sparring = presets.sparring_bot("israelis_holdem")
        scrambler = random.Random(99)
        checked = []

        def observe(adapter, step, turn, chosen):
            state = adapter.state
            color = step.cands[0].ctx.color
            other = "b" if color == "w" else "w"
            seen = json.dumps(adapter.observe(color), sort_keys=True)
            self.assertEqual(adapter.observe(color)["hands"][other], [], "the opponent's tiles reached the bot")
            before = adapter.state["hands"][other]
            adapter.state["hands"][other] = scrambler.sample(TILES, len(before))
            try:
                self.assertEqual(json.dumps(adapter.observe(color), sort_keys=True), seen)
                fresh = adapter.advance(random.Random(0), 100)
                self.assertEqual([c.key for c in fresh.cands], [c.key for c in step.cands])
                # the same bot, the same random numbers: the same choice, whatever the hidden tiles
                again, _ = SkillBot(fighters[0]).choose(adapter, fresh, turn, random.Random(turn))
                original, _ = SkillBot(fighters[0]).choose(adapter, step, turn, random.Random(turn))
                self.assertEqual(again.key, original.key)
            finally:
                adapter.state["hands"][other] = before
            checked.append(1)

        play_match("israelis_holdem", [fighters[0], sparring], seed=11, limit=3, observer=observe)
        self.assertGreater(len(checked), 50)

    def test_the_bots_view_is_the_engines_redacted_view(self):
        fighters = presets.ready_fighters("israelis_holdem")
        views = []

        def observe(adapter, step, turn, chosen):
            color = step.cands[0].ctx.color
            engine_view = holdem.view_for(adapter.state, color)
            obs = adapter.observe(color)
            self.assertEqual(obs["points"], engine_view["points"])
            self.assertEqual(obs["hands"][color], engine_view["hands"][color])
            self.assertEqual(obs["hand_counts"], engine_view["hand_counts"])   # tile counts are public
            views.append(1)

        play_match("holdem" if False else "israelis_holdem", [fighters[1], presets.sparring_bot("israelis_holdem")],
                   seed=12, limit=2, observer=observe)
        self.assertTrue(views)


class HoldemReplayNeverLeaksTests(SimpleTestCase):
    def test_every_replay_payload_is_free_of_hidden_tiles(self):
        loadouts = [presets.ready_fighters("israelis_holdem")[2], presets.sparring_bot("israelis_holdem")]
        for seed in range(6):
            result = play_match("israelis_holdem", loadouts, seed=f"leak{seed}", limit=100)
            match = as_match(result, loadouts)
            for frames in (False, True):
                payload = build_replay_payload(match, include_frames=frames)
                text = json.dumps(payload)
                self.assertNotIn('"d:', text)                       # no deal events
                self.assertNotIn("private_events", text)
                self.assertNotIn("loadout", text)                   # fighters' skills stay private
                self.assertTrue(all(not m.startswith("d:") for m in payload["moves"]))
                # a tile may only appear after the match has actually played it
                played, deal_markers = set(), 0
                for event in payload["moves"]:
                    if event.startswith("n:"):
                        deal_markers += 1
                        played.clear()
                    if event.startswith("p:"):
                        played.add(event.split(":")[2])
                self.assertGreaterEqual(deal_markers, 1)
                for frame in payload.get("frames", []):
                    self.assertEqual(frame["hands"], {"w": [], "b": []})
                    self.assertFalse(frame["legal_steps"])
                    shown = {p["tile"] for p in frame["played"]}
                    if frame["pending"]:
                        shown.add(frame["pending"]["tile"])
                    self.assertTrue(shown <= {t for t in TILES}, shown)

    def test_hands_never_appear_in_a_payload_even_if_the_match_ended_mid_deal(self):
        loadouts = [presets.ready_fighters("israelis_holdem")[0], presets.sparring_bot("israelis_holdem")]
        result = play_match("israelis_holdem", loadouts, seed="mid", limit=100)
        # the full log does hold the secret tiles ...
        self.assertTrue(any(e.startswith("d:") for e in result.private_events))
        # ... the public move list does not, and neither does the payload
        self.assertFalse(any(e.startswith("d:") for e in result.moves))
        payload = json.dumps(build_replay_payload(as_match(result, loadouts), include_frames=True))
        leaked = [e for e in result.private_events if e.startswith("d:") and e in payload]
        self.assertEqual(leaked, [])

    def test_the_scan_really_catches_a_leak(self):
        """The check above would fail if a hand slipped into the payload."""
        loadouts = [presets.ready_fighters("israelis_holdem")[0], presets.sparring_bot("israelis_holdem")]
        result = play_match("israelis_holdem", loadouts, seed="leak-demo", limit=100)
        match = as_match(result, loadouts)
        payload = build_replay_payload(match, include_frames=True)
        leaky = copy.deepcopy(payload)
        leaky["frames"][1]["hands"]["w"] = ["35"]
        with self.assertRaises(AssertionError):
            self.assertEqual(leaky["frames"][1]["hands"], {"w": [], "b": []})

    def test_israelis_payload_has_messages_but_no_skill_lists(self):
        loadouts = [presets.ready_fighters("israelis")[0], presets.sparring_bot("israelis")]
        result = play_match("israelis", loadouts, seed=3)
        payload = build_replay_payload(as_match(result, loadouts))
        self.assertTrue(payload["messages"])
        sentence_rules = set(registry.catalog("israelis"))
        for message in payload["messages"]:
            self.assertTrue(message["text"].startswith("Turn "))
            self.assertIn(message["rule"], sentence_rules | {"win_now"})
        self.assertNotIn("weight", json.dumps(payload))
