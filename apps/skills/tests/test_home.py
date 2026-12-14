"""The home page entry points and plain words on the no-code pages."""
import re
from html import unescape
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.skills import fighters
from apps.skills.tests.test_arena import ArenaTestCase
from apps.skills.tests.test_fighters import loadout
from apps.skills.tests.test_views import visible_text

# Words a person who does not code should never meet on the no-code pages.
BANNED = re.compile(r"\b(endpoints?|repos?|repositor(?:y|ies)|json|hash(?:es)?|sha-?(?:1|256)?)\b", re.I)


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


class HomeBoardTests(TestCase):
    def test_the_home_board_is_the_historic_game_and_no_recorded_match_is_offered(self):
        cache.clear()
        response = self.client.get(reverse("core:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Historic game. Not a match on this site.")
        self.assertContains(response, 'id="heroBoard"')
        for gone in ("recordedMatch", "heroLoop", "Recorded match", "Berserker", "Fortress", "Squeezer", "Sparring Partner"):
            self.assertNotContains(response, gone)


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
