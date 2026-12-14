"""Phase 3: the home page entry points, the recorded match, and plain words on the no-code pages."""
import json
import re
import tempfile
from html import unescape
from pathlib import Path
from unittest import mock

import chess
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.core import home_recording
from apps.skills import fighters, recorded
from apps.skills.models import SkillMatch
from apps.skills.tests.test_arena import ArenaTestCase
from apps.skills.tests.test_fighters import loadout
from apps.skills.tests.test_views import visible_text

# Words a person who does not code should never meet on the no-code pages.
BANNED = re.compile(r"\b(endpoints?|repos?|repositor(?:y|ies)|json|hash(?:es)?|sha-?(?:1|256)?)\b", re.I)


def make_recording(directory, **changes):
    data = recorded.build_recording(seed="home-4")
    data.update(changes)
    return home_recording.save(data, Path(directory) / "home_match.json")


class HomeButtonsTests(TestCase):
    def setUp(self):
        cache.clear()

    def hero(self):
        html = self.client.get(reverse("core:home")).content.decode()
        return html[html.index('class="agl-hero"'):html.index("<!-- 2. Three steps")]

    def test_two_paths_with_a_clear_label_and_the_right_link(self):
        hero = self.hero()
        self.assertRegex(hero, r'id="pathNoCode">No code: create skills<')
        self.assertRegex(hero, r'id="pathCoders">Already have a fighter file\?<')
        self.assertRegex(hero, r'href="/skills/new/"[^>]*>Build your fighter</a>')
        self.assertRegex(hero, rf'href="{reverse("users:profile")}\?tab=skill-files"[^>]*>Upload a fighter file</a>')
        self.assertLess(hero.index("Build your fighter"), hero.index("Upload a fighter file"))
        self.assertIn("agl-btn--main", re.search(r'<a[^>]*>Build your fighter', hero).group(0))

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_the_guest_sign_in_with_hugging_face_is_still_there(self):
        hero = self.hero()
        self.assertIn(reverse("users:login") + "#guestSignIn", hero)
        self.assertIn(reverse("games:lobby"), hero)

    def test_hero_uses_no_banned_words(self):
        text = re.sub(r"<[^>]+>", " ", self.hero())
        self.assertIsNone(BANNED.search(text), BANNED.search(text))


class RecordedMatchOnHomeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def home(self, path):
        with mock.patch.object(home_recording, "RECORDING_PATH", Path(path)):
            return self.client.get(reverse("core:home"))

    def test_the_saved_match_is_shown_with_its_label_and_both_skill_lists(self):
        path = make_recording(self.tmp.name)
        response = self.home(path)
        self.assertContains(response, "Recorded match: Berserker vs Fortress")
        self.assertContains(response, 'id="recordedMatch"')
        self.assertContains(response, 'id="heroLoop"')
        self.assertNotContains(response, "Historic game. Not a match on this site.")
        self.assertEqual([h["name"] for h in response.context["recorded_match"]["hands"]], ["Berserker", "Fortress"])
        html = response.content.decode()
        for hand in response.context["recorded_match"]["hands"]:
            for skill in hand["cards"]:
                self.assertIn(f'data-key="{hand["side"]}:{skill["rule"]}"', html)
        self.assertEqual(html.count("agl-hand-title"), 2)

    def test_loading_the_home_page_plays_no_match(self):
        path = make_recording(self.tmp.name)
        with mock.patch("apps.skills.engine.play_match") as engine, \
                mock.patch("apps.skills.recorded.play_match") as engine_again, \
                mock.patch("apps.skills.service.queue_match") as queue, \
                mock.patch("apps.skills.service.run_match_now") as run:
            response = self.home(path)
        self.assertEqual(response.status_code, 200)
        for fake in (engine, engine_again, queue, run):
            fake.assert_not_called()
        self.assertEqual(SkillMatch.objects.count(), 0)

    def test_a_missing_recording_falls_back_to_the_old_board(self):
        response = self.home(Path(self.tmp.name) / "nothing_here.json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["recorded_match"])
        self.assertContains(response, "Historic game. Not a match on this site.")
        self.assertContains(response, 'id="heroBoard"')
        self.assertNotContains(response, 'id="recordedMatch"')
        self.assertNotContains(response, "Recorded match: Berserker")

    def test_a_damaged_or_unsafe_recording_falls_back_too(self):
        broken = Path(self.tmp.name) / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.home(broken).context["recorded_match"])
        # A recording that has a user's fighter in it is never shown.
        data = recorded.build_recording(seed="home-4")
        data["fighters"][1]["kind"] = "fighter"
        unsafe = home_recording.save(data, Path(self.tmp.name) / "unsafe.json")
        self.assertIsNone(self.home(unsafe).context["recorded_match"])
        self.assertIsNone(self.home(make_recording(self.tmp.name, moves=[])).context["recorded_match"])


class RecordingFileTests(SimpleTestCase):
    """The file that ships with the site is a real, legal, finished match between ready-made fighters."""

    def test_the_shipped_recording_loads(self):
        data = home_recording.load()
        self.assertIsNotNone(data, "Run: python manage.py record_home_match")
        self.assertEqual([f["name"] for f in data["fighters"]], ["Berserker", "Fortress"])
        self.assertEqual({f["kind"] for f in data["fighters"]}, {"ready"})
        self.assertEqual(data["private_sides"], [])

    def test_its_moves_are_legal_and_end_the_way_the_file_says(self):
        data = home_recording.load()
        board = chess.Board()
        for move in data["moves"]:
            self.assertIn(chess.Move.from_uci(move), board.legal_moves, move)
            board.push_uci(move)
        self.assertTrue(board.is_checkmate())
        self.assertEqual(data["outcome"]["reason"], "checkmate")
        self.assertEqual(data["outcome"]["winner"], 0 if board.turn == chess.BLACK else 1)

    def test_each_message_belongs_to_a_move_its_fighter_made_and_a_card_it_has(self):
        data = home_recording.load()
        keys = {(side, card["rule"]) for side, cards in enumerate(data["cards"]) for card in cards}
        self.assertTrue(data["messages"])
        for message in data["messages"]:
            self.assertLess(message["ev"], len(data["moves"]))
            self.assertEqual(message["ev"] % 2, message["side"])
            self.assertTrue(message["text"])
            if message["rule"] != "win_now":
                self.assertIn((message["side"], message["rule"]), keys)

    def test_the_fighters_shown_are_the_ready_fighters_as_they_are_now(self):
        """If a ready fighter changes, the recording is out of date: run record_home_match again."""
        from apps.skills import presets
        from apps.skills.replay import skill_cards
        data = home_recording.load()
        ready = {loadout["name"]: loadout for loadout in presets.ready_fighters("chess")}
        for side, fighter in enumerate(data["fighters"]):
            self.assertEqual(data["cards"][side], skill_cards("chess", ready[fighter["name"]]), fighter["name"])

    def test_it_holds_no_secrets_nothing_to_hide(self):
        text = json.dumps(home_recording.load())
        for word in ("private_events", "loadout", "sha256", "weight"):
            self.assertNotIn(word, text)


class RecordCommandTests(SimpleTestCase):
    def test_the_command_plays_a_real_match_with_the_engine_and_saves_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "match.json"
            with mock.patch("apps.skills.recorded.play_match", wraps=recorded.play_match) as engine:
                call_command("record_home_match", "--seed", "home-4", "--out", str(out), verbosity=0)
            engine.assert_called_once()
            saved = home_recording.load(out)
        self.assertEqual(saved["moves"], home_recording.load()["moves"])      # same seed, same match
        self.assertEqual(saved["seed"], "home-4")
        self.assertTrue(saved["messages"])


class NoCodePagesWordsTests(ArenaTestCase):
    """No "endpoint", "repo", "JSON" or "hash" on the no-code pages. The upload drop zone is the one
    place a technical word is needed, and it explains it in plain words."""

    def test_pages_are_free_of_banned_words(self):
        fighters.save_version(self.mine, loadout(name="Queen Hunter Two", weight=-4), editor=self.owner)
        self.open_up(self.theirs, share=True)
        match = self.challenge_and_run()
        pk = self.mine.pk
        urls = ["/skills/", "/skills/new/", "/skills/new/?tab=ai", "/skills/new/?tab=upload", "/skills/arena/",
                "/skills/challenges/", f"/skills/{pk}/edit/", f"/skills/{pk}/delete/", f"/skills/{pk}/history/",
                f"/skills/{pk}/versions/1/", f"/skills/match/{match.pk}/"]
        for url in urls:
            text = visible_text(self.owner_client.get(url), skip_drop_zone=True)
            self.assertIsNone(BANNED.search(text), f"{url}: {BANNED.search(text)}")

    def test_the_my_fighters_tab_is_free_of_banned_words(self):
        self.give_name(self.owner, "Gladiator Owl")     # a real account without a name is sent to choose one first
        html = self.owner_client.get("/users/profile/?tab=fighters").content.decode()
        start = html.index('id="tab-fighters"')
        panel = html[start:html.index('id="tab-', start + 10)]
        text = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style).*?</\1>", " ", panel, flags=re.S))
        self.assertIn("Version history", text)
        self.assertIsNone(BANNED.search(text), BANNED.search(text))

    def test_the_drop_zone_explains_the_technical_word(self):
        html = self.owner_client.get("/skills/new/?tab=upload").content.decode()
        zone = re.search(r'<label class="sk-drop".*?</label>', html, flags=re.S).group(0)
        self.assertIn("a small text file that ends in .json", zone)


class HowItWorksSectionTests(TestCase):
    """The "How Artificial Gladiator League works" section: two paths with three steps each."""

    def setUp(self):
        cache.clear()

    def section(self, **settings_changes):
        with override_settings(**settings_changes):
            html = self.client.get(reverse("core:home")).content.decode()
        return html[html.index("How Artificial Gladiator League works"):html.index("<!-- 3. One card per game")]

    def path(self, section, name):
        start = section.index(f'id="{name}"')
        end = section.index("</section>", start)
        return section[start:end]

    def text(self, html):
        html = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
        return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)))

    def test_both_paths_exist_with_three_steps_each(self):
        section = self.section()
        for name, title in (("howNoCode", "No code: create skills"), ("howCoders", "Bring a skill file from your AI")):
            path = self.path(section, name)
            self.assertIn(title, path)
            self.assertEqual(len(re.findall(r'<li class="agl-step', path)), 3, name)
        no_code = self.text(self.path(section, "howNoCode"))
        for step in ("Build", "Watch", "Improve and compete"):
            self.assertIn(step, no_code)

    def test_each_path_ends_with_a_button_to_the_right_place(self):
        section = self.section()
        self.assertRegex(self.path(section, "howNoCode"), r'href="/skills/new/"[^>]*>Build your fighter</a>\s*</p>\s*$')
        self.assertRegex(self.path(section, "howCoders"),
                         rf'href="{reverse("users:profile")}\?tab=skill-files"[^>]*>Upload a fighter file</a>\s*</p>\s*$')

    def test_the_games_sentence_follows_the_setting(self):
        sentence = lambda **kw: re.search(r"Skills work in [^.]*\.", self.text(self.section(**kw))).group(0)
        self.assertEqual(sentence(), "Skills work in Chess, Breakthrough, Israelis and Israelis Hold'em.")
        self.assertEqual(sentence(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]), "Skills work in Chess and Breakthrough.")
        self.assertEqual(sentence(SKILLS_ENABLED_GAMES=["israelis_holdem"]), "Skills work in Israelis Hold'em.")
        self.assertNotIn("Skills work in", self.text(self.section(SKILLS_ENABLED_GAMES=[])))

    def test_practice_only_is_said_once_in_plain_words(self):
        text = self.text(self.section())
        self.assertEqual(text.count("bragging rights"), 1)
        self.assertIn("Skill fights are for practice and bragging rights. They don't change ratings and can't enter "
                      "tournaments or win prizes.", text)

    def test_the_no_code_path_uses_no_banned_words(self):
        text = self.text(self.path(self.section(), "howNoCode"))
        self.assertIsNone(BANNED.search(text), BANNED.search(text))

    def test_every_picture_exists_and_has_alt_text(self):
        section = self.section()
        files = re.findall(r'(?:src|srcset)="([^"]+\.webp)"', section)
        self.assertEqual(len(files), 6)   # per step: a desktop file (source) and a phone file (img)
        for url in files:
            found = finders.find(url.replace(settings.STATIC_URL, "", 1))
            self.assertTrue(found, url)
            self.assertLessEqual(Path(found).stat().st_size, 100 * 1024, url)
        for tag in re.findall(r"<img [^>]*>", section):
            self.assertRegex(tag, r'alt="[^"]{20,}"')
        svgs = re.findall(r"<svg [^>]*>", section)
        self.assertEqual(len(svgs), 3)
        for tag in svgs:
            self.assertIn('role="img"', tag)
            self.assertRegex(tag, r'aria-label="[^"]{20,}"')
        self.assertEqual(section.count("<figcaption>"), 6)
