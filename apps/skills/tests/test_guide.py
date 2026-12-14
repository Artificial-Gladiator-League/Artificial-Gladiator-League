"""The no-code guide page: /skills/guide/, its example file, and the links that lead to it."""
import html
import json
import re
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse

from apps.skills import conf, guide, registry
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_home import BANNED
from apps.skills.validation import parse_loadout_text, validate_loadout
from apps.users import guest_middleware

GUIDE = "/skills/guide/"
EXAMPLE_FILE = Path(settings.BASE_DIR) / "static" / "skills" / "examples" / "queen-hunter-chess.json"


def main_html(response) -> str:
    page = response.content.decode()
    return page[page.index("<main"):page.index("</main>")]


def plain(page: str) -> str:
    page = re.sub(r"<(script|style).*?</\1>", " ", page, flags=re.S)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))


def upload_section(page: str) -> str:
    start = page.index('id="way-upload"')
    return page[start:page.index("</section>", start)]


class GuideTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()

    def page(self, client=None, **settings_changes) -> str:
        with override_settings(**settings_changes):
            return main_html((client or self.client).get(GUIDE))


class GuideLoadsTests(GuideTestCase):
    def test_it_loads_for_a_visitor_and_for_a_signed_in_user(self):
        self.assertEqual(self.client.get(GUIDE).status_code, 200)
        self.assertContains(self.client.get(GUIDE), "How to build a fighter with skills (no code)")
        signed_in = Client()
        signed_in.force_login(self.owner)
        self.assertContains(signed_in.get(GUIDE), "Save fighter")

    @override_settings(GUEST_MODE_ENABLED=True)
    def test_it_loads_for_a_guest_account(self):
        from apps.users.instant import _create_instant_guest
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):
            account = _create_instant_guest()
        client = Client()
        client.force_login(account)
        self.assertEqual(client.get(GUIDE).status_code, 200)

    def test_both_guest_allow_lists_include_it(self):
        for allowed in (guest_middleware.GUEST_ALLOWED_VIEWS, guest_middleware.INSTANT_ALLOWED_VIEWS):
            self.assertEqual(allowed["skills:guide"], guest_middleware.GET)

    def test_every_link_on_the_page_works(self):
        client = Client()
        client.force_login(self.owner)
        links = set(re.findall(r'href="(/[^"#]*)', main_html(client.get(GUIDE))))
        self.assertIn(reverse("skills:new"), links)
        self.assertIn(reverse("core:how_to_upload"), links)
        for link in links:
            if link.startswith(settings.STATIC_URL):
                self.assertTrue(finders.find(link[len(settings.STATIC_URL):]), link)
            else:
                self.assertEqual(client.get(link).status_code, 200, link)

    def test_with_no_game_open_the_page_still_loads_and_offers_no_builder_link(self):
        page = self.page(SKILLS_ENABLED_GAMES=[])
        self.assertIn("No games are open for skills right now", page)
        self.assertNotIn(reverse("skills:new"), page)


class LinksToTheGuideTests(GuideTestCase):
    def test_pages_link_to_the_guide(self):
        url = reverse("skills:guide")
        self.give_name(self.owner, "Gladiator Owl")     # a real account without a name is sent to choose one first
        signed_in = Client()
        signed_in.force_login(self.owner)
        pages = {
            "how it works": reverse("core:how_it_works"),
            "how to upload": reverse("core:how_to_upload"),
            "builder": reverse("skills:new"),
            "my fighters": reverse("skills:list"),
            "profile tab": reverse("users:profile") + "?tab=fighters",
        }
        for name, path in pages.items():
            self.assertIn(f'href="{url}"', signed_in.get(path).content.decode(), name)

    def test_the_two_core_pages_have_the_pointer_box(self):
        for name in ("core:how_it_works", "core:how_to_upload"):
            page = self.client.get(reverse(name)).content.decode()
            self.assertRegex(page, r"Don't want to code\?</span>\s*<p><a href=\"/skills/guide/\">Build a fighter with skills</a>")

    def test_the_home_no_code_path_and_both_menus_link_to_it(self):
        page = self.client.get(reverse("core:home")).content.decode()
        start = page.index('id="howNoCode"')
        self.assertIn(f'href="{reverse("skills:guide")}"', page[start:page.index("</section>", start)])
        self.assertEqual(page.count(f'href="{reverse("skills:guide")}" class="nav-link'), 1)      # desktop menu
        self.assertEqual(page.count(f'href="{reverse("skills:guide")}" class="block nav-link'), 1)  # phone menu


class GuideWordsTests(GuideTestCase):
    def test_no_hard_words_outside_the_upload_section(self):
        page = self.page()
        outside = page.replace(upload_section(page), " ")
        self.assertIsNone(BANNED.search(plain(outside)), BANNED.search(plain(outside)))

    def test_inside_the_upload_section_only_json_is_allowed_and_it_is_explained(self):
        section = plain(upload_section(self.page()))
        self.assertIsNone(re.search(r"\b(endpoints?|repos?|hash(?:es)?|sha-?\d*)\b", section, re.I))
        self.assertIn("JSON (say", section)

    def test_practice_only_is_said_in_plain_words(self):
        text = plain(self.page())
        self.assertIn("Skill fights are for practice and bragging rights. They don't change ratings and can't enter "
                      "tournaments or win prizes.", text)


class GuideFollowsTheCodeTests(GuideTestCase):
    def test_games_sentence_follows_the_setting(self):
        sentence = lambda **kw: re.search(r"Skills work in [^.]*\.", plain(self.page(**kw))).group(0)
        self.assertEqual(sentence(), "Skills work in Chess, Breakthrough, Israelis and Israelis Hold'em.")
        self.assertEqual(sentence(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]), "Skills work in Chess and Breakthrough.")
        self.assertEqual(sentence(SKILLS_ENABLED_GAMES=["israelis_holdem"]), "Skills work in Israelis Hold'em.")
        self.assertNotIn("Skills work in", plain(self.page(SKILLS_ENABLED_GAMES=[])))

    def test_limits_are_read_from_the_settings_and_validator(self):
        text = plain(self.page(SKILLS_MAX_FILE_BYTES=2048))
        self.assertIn("under 2 KB", text)
        self.assertNotIn("under 4 KB", text)
        text = plain(self.page())
        self.assertIn(f"from {conf.MIN_WEIGHT} to {conf.MAX_WEIGHT}", text)
        self.assertIn(f"{conf.MIN_SKILLS} to {conf.MAX_SKILLS} skills", text)

    def test_every_rule_of_an_open_game_is_listed(self):
        page = self.page(SKILLS_ENABLED_GAMES=["breakthrough"])
        for name in registry.catalog("breakthrough"):
            self.assertIn(f"<code>{name}</code>", page)
        self.assertNotIn("<code>capture_value</code>", page)

    def test_every_error_message_is_the_one_the_validator_gives(self):
        rows = guide.error_rows()
        self.assertEqual(len(rows), len(guide._BROKEN_FILES))        # no sample quietly passed the validator
        self.assertEqual(len({row["message"] for row in rows}), len(rows))
        page = html.unescape(self.page())
        for row in rows:
            self.assertIn(row["message"], page)
            self.assertIsNone(re.search(r"\b(endpoints?|repos?|hash(?:es)?)\b", row["message"], re.I), row["message"])
        self.assertIn(f"A fighter is under {conf.max_file_bytes() // 1024} KB", page)


class ExampleFileTests(GuideTestCase):
    def test_the_download_passes_the_real_validation(self):
        loadout = parse_loadout_text(EXAMPLE_FILE.read_bytes())
        self.assertEqual(loadout["name"], "Queen Hunter")
        self.assertEqual(loadout["game"], "chess")

    def test_the_download_is_the_example_shown_on_the_page(self):
        self.assertEqual(json.loads(EXAMPLE_FILE.read_text(encoding="utf-8")), guide.QUEEN_HUNTER)

    def test_every_example_shown_on_the_page_passes_the_real_validation(self):
        page = self.page()
        blocks = re.findall(r'<pre[^>]*id="example-[^"]+"[^>]*><code>(.*?)</code></pre>', page, flags=re.S)
        self.assertEqual(len(blocks), len(guide.examples_for_enabled_games()))
        self.assertGreaterEqual(len(blocks), 1)
        for block in blocks:
            text = html.unescape(block)
            self.assertEqual(validate_loadout(json.loads(text))["name"], "Queen Hunter")
            self.assertEqual(parse_loadout_text(text)["game"], "chess")

    def test_every_example_in_the_code_passes_the_real_validation(self):
        for game, loadout in guide.EXAMPLES.items():
            self.assertEqual(validate_loadout(loadout)["game"], game)
            self.assertTrue(finders.find(guide.EXAMPLE_FILES[game]), game)

    def test_the_example_is_hidden_when_its_game_is_closed(self):
        page = self.page(SKILLS_ENABLED_GAMES=["breakthrough"])
        self.assertNotIn('id="example-chess"', page)
        self.assertIn("which is not open right now", page)
