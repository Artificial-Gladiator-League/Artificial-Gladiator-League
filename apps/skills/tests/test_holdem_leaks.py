"""Israelis Hold'em: no payload, response or page may show a tile before the game has played it.

Everything a browser can be sent about a Hold'em match is scanned: the replay payloads (with and without
frames), the status response in every state, the fight page for the owner and for strangers, and the
scripts and templates of the skills pages. The scanner is also checked on payloads that DO leak, so it
cannot pass by looking at the wrong thing.
"""
import json
import re
from pathlib import Path

from django.test import Client

from apps.games import israelis_holdem_engine as holdem
from apps.skills import replay
from apps.skills.models import SkillMatch
from apps.skills.service import fighter_snapshot, run_match_now
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests import samples

GAME = "israelis_holdem"
ALL_TILES = [f"{x}{y}" for x in range(7) for y in range(x, 7)]
PROJECT = Path(__file__).resolve().parents[3]
Status = SkillMatch.Status

# Names and shapes that only exist on the server side of a Hold'em game.
STRUCTURAL = [
    (r"private_events", "private_events"),
    (r"current_fen", "current_fen"),
    (r"move_list", "move_list"),
    (r"draft_log", "draft_log"),
    (r"""["']pool["']\s*:""", "pool"),
    (r"""["']locks["']\s*:""", "locks"),
    (r"""["']seed["']\s*:""", "seed"),
    (r"israelis_holdem\s+[wb]\s+\{", "raw game state"),
    (r"""\bd:[wb]:\d\d?\b""", "deal event"),
    (r"""data-tile\s*=\s*["']?\d\d""", "tile markup"),
    (r"""["']hands["']\s*:\s*\{[^}]*\[\s*["']?\d""", "a hand with tiles in it"),
]
FORBIDDEN_KEYS = {"private_events", "draft_log", "pool", "locks", "seed", "current_fen", "move_list", "loadout"}


def tile_forms(tile):
    a, b = tile
    return [f'"{tile}"', f"'{tile}'", f'"{a}-{b}"', f'"{a},{b}"', f"[{a},{b}]", f"[{a}, {b}]",
            f"({a},{b})", f"({a}, {b})", f'data-tile="{tile}"']


def structural_leaks(text, where):
    return [f"{where}: {name}" for pattern, name in STRUCTURAL if re.search(pattern, text)]


def walk(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from walk(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from walk(item, path + (index,))
    else:
        yield path, value


def json_leaks(payload, where):
    """Leaks in any JSON the browser gets: server-only fields, deal events, hands with tiles."""
    found = []
    for path, leaf in walk(payload):
        keys = {part for part in path if isinstance(part, str)}
        if keys & FORBIDDEN_KEYS:
            found.append(f"{where}: field {sorted(keys & FORBIDDEN_KEYS)} at {path}")
        if isinstance(leaf, str) and re.match(r"^d:[wb]:\d\d?$", leaf):
            found.append(f"{where}: deal event {leaf}")
    for index, hand in enumerate(_hands(payload)):
        if any(hand.values()):
            found.append(f"{where}: hands {hand} in frame {index}")
    return found


def _inner(payload):
    """A status response wraps the replay payload: {"state": "done", "replay": {...}}."""
    return payload.get("replay", payload) if isinstance(payload, dict) else payload


def _hands(payload):
    return [frame["hands"] for frame in _inner(payload).get("frames", []) if "hands" in frame]


def frame_leaks(payload, where):
    """Frame k is the board after k public events. It may show a tile only if that tile has been played
    in the current deal by then, and no tile that has not been played may appear anywhere in it."""
    payload = _inner(payload)
    frames = payload.get("frames") or []
    moves = payload.get("moves", [])
    played = set()
    found = []
    for k, frame in enumerate(frames):
        if k > 0:
            kind, *rest = moves[k - 1].split(":")
            if kind == "n":
                played = set()
            elif kind == "p":
                played.add(rest[1])
        shown = {entry["tile"] for entry in frame["played"]}
        if frame["pending"]:
            shown.add(frame["pending"]["tile"])
        for tile in sorted(shown - played):
            found.append(f"{where}: frame {k} shows tile {tile} before it was played")
        text = json.dumps(frame)
        for tile in ALL_TILES:
            if tile not in played and any(form in text for form in tile_forms(tile)):
                found.append(f"{where}: frame {k} contains the unplayed tile {tile}")
    return found


def payload_leaks(payload, where):
    return json_leaks(payload, where) + frame_leaks(payload, where) + structural_leaks(json.dumps(payload), where)


class HoldemNeverRevealsTilesTests(SkillsTestCase):
    def setUp(self):
        self.client.force_login(self.owner)

    def match(self, seed, status=Status.QUEUED, play=False):
        ready = samples.fighters(GAME)
        sides = [fighter_snapshot(ready[seed % 3]), fighter_snapshot(samples.opponent(GAME), "sparring")]
        match = SkillMatch.objects.create(owner=self.owner, game=GAME, status=status, seed=f"leak{seed}",
                                          fighters=sides, error="Traceback: secret detail")
        return run_match_now(match.pk) if play else match

    def everything_a_browser_can_get(self, match):
        """(label, kind, text or payload) for every response about this match, for every kind of viewer."""
        out = []
        stranger, anonymous = Client(), Client()
        stranger.force_login(self.other)
        for who, client in (("owner", self.client), ("stranger", stranger), ("anonymous", anonymous)):
            page = client.get(f"/skills/match/{match.pk}/")
            out.append((f"{who} page", "text", page.content.decode()))
            status = client.get(f"/skills/match/{match.pk}/status/")
            out.append((f"{who} status ({status.status_code})", "text", status.content.decode()))
            if status.status_code == 200:
                out.append((f"{who} status", "json", status.json()))
        return out

    def scan(self, items):
        found = []
        for label, kind, content in items:
            if kind == "json":
                found += payload_leaks(content, label)
            else:
                found += structural_leaks(content, label)
        return found

    def test_a_finished_match_shows_a_tile_only_once_it_was_played(self):
        for seed in range(6):
            match = self.match(seed, play=True)
            self.assertEqual(match.status, Status.FINISHED)
            self.assertTrue(any(e.startswith("d:") for e in match.private_events))     # there are secrets to protect
            items = self.everything_a_browser_can_get(match)
            for frames in (False, True):
                payload = replay.build_replay_payload(match, include_frames=frames)
                items.append((f"replay payload frames={frames}", "json", payload))
            items.append(("fight payload", "json", replay.fight_payload(match, self.owner)))
            items.append(("fight payload for nobody", "json", replay.fight_payload(match, None)))
            self.assertEqual(self.scan(items), [], f"seed {seed}")
            self.assertEqual(len(items[-3][2]["frames"]), len(match.moves) + 1)        # the frames were really checked

    def test_a_match_that_is_not_finished_shows_no_moves_and_no_tiles(self):
        for status in (Status.QUEUED, Status.RUNNING, Status.FAILED, Status.TIMED_OUT):
            match = self.match(1, status=status)
            items = self.everything_a_browser_can_get(match)
            self.assertEqual(self.scan(items), [], status)
            body = self.client.get(f"/skills/match/{match.pk}/status/").json()
            self.assertEqual(set(body), {"state"}, status)             # no moves, no payload at all
            self.assertNotIn("secret detail", json.dumps(body))

    def test_the_scripts_and_templates_cannot_ask_for_hidden_information(self):
        files = list((PROJECT / "static" / "js").glob("skills_*.js")) + list((PROJECT / "templates" / "skills").glob("*.html"))
        self.assertGreater(len(files), 8)
        found = []
        for path in files:
            found += structural_leaks(path.read_text(encoding="utf-8"), path.name)
        self.assertEqual(found, [])

    def test_the_scanner_catches_every_kind_of_leak(self):
        """The checks above would fail if a hand, a deal or an unplayed tile slipped into a payload."""
        match = self.match(2, play=True)
        good = replay.build_replay_payload(match, include_frames=True)
        self.assertEqual(payload_leaks(good, "good"), [])
        import copy

        def broken(change):
            bad = copy.deepcopy(good)
            change(bad)
            return payload_leaks(bad, "bad")

        index = next(i for i, e in enumerate(good["moves"]) if e.startswith("p:"))        # first tile played
        first_tile = good["moves"][index].split(":")[2]
        self.assertTrue(broken(lambda p: p["frames"][1].update(hands={"w": ["35"], "b": []})))
        self.assertTrue(broken(lambda p: p["moves"].insert(0, "d:w:35")))
        self.assertTrue(broken(lambda p: p.update(private_events=["d:w:35"])))
        self.assertTrue(broken(lambda p: p["frames"][0].update(
            played=[{"player": "w", "tile": first_tile}])))                                # shown before it was played
        self.assertTrue(broken(lambda p: p["frames"][0].update(note=f"[{first_tile[0]},{first_tile[1]}]")))
        self.assertTrue(structural_leaks('<li data-tile="35">', "page"))
        self.assertTrue(structural_leaks('{"hands": {"w": ["35"], "b": []}}', "text"))
        self.assertTrue(structural_leaks("israelis_holdem w {\"v\":1}", "text"))
