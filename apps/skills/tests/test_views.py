import json
import re

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse

from apps.skills import aiparse, builder, conf, fighters
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.tests.test_fighters import SkillsTestCase, loadout
from apps.skills.validation import SkillValidationError

NEW = "/skills/new/"
LIST = "/skills/"
CHESS_FIGHTER = {"format_version": 1, "game": "chess", "name": "Queen Hunter",
                 "skills": [{"rule": "capture_value", "weight": 5}, {"rule": "give_check", "weight": -2}]}


def form(name="Gladiator Owl", skills=None, game="chess", **extra):
    skills = {"capture_value": 7} if skills is None else skills
    data = {"game": game, "name": name, "skill": list(skills)}
    data.update({f"w__{rule}": weight for rule, weight in skills.items()})
    data.update(extra)
    return data


def visible_text(response, skip_drop_zone=False):
    """The words a person reads inside <main> (no tags, attributes or scripts)."""
    html = response.content.decode()
    html = html[html.index("<main"):html.index("</main>")]
    html = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
    if skip_drop_zone:
        html = re.sub(r'<label class="sk-drop".*?</label>', " ", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


class ViewTestCase(SkillsTestCase):
    def setUp(self):
        cache.clear()
        # Saved fighters always carry their owner's gladiator name, so the builder forms below use it.
        self.give_name(self.owner, "Gladiator Owl")
        self.give_name(self.other, "Gladiator Fox")

    def sign_in(self, user=None):
        self.client.force_login(user or self.owner)

    def make(self, name="Queen Hunter", owner=None):
        fighter, _ = fighters.create_fighter(owner or self.owner, loadout(name=name))
        return fighter


class PagesTests(ViewTestCase):
    def test_builder_opens_for_a_visitor_but_saving_needs_an_account(self):
        response = self.client.get(NEW)
        self.assertContains(response, "Sign in to save")
        self.assertNotContains(response, "Save fighter")

    def test_my_fighters_needs_a_login(self):
        self.assertEqual(self.client.get(LIST).status_code, 302)

    def test_pages_use_no_json_wording_outside_the_upload_drop_zone(self):
        self.sign_in()
        fighter = self.make()
        for url in (NEW, f"{NEW}?tab=ai", f"{NEW}?tab=upload", LIST, f"/skills/{fighter.pk}/edit/",
                    f"/skills/{fighter.pk}/delete/"):
            text = visible_text(self.client.get(url), skip_drop_zone=True)
            self.assertNotIn("json", text.lower(), url)
            self.assertNotIn("capture_value", text, url)

    def test_builder_has_a_slider_from_minus_10_to_10_and_a_plain_sentence_per_rule(self):
        response = self.client.get(NEW)
        self.assertContains(response, 'min="-10" max="10"')
        self.assertContains(response, "Take valuable pieces.")

    def test_copy_instructions_come_from_the_registry(self):
        response = self.client.get(reverse("skills:instructions", args=["chess"]))
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        text = response.content.decode()
        self.assertIn("capture_value", text)
        self.assertIn("Reply with ONLY that text", text)
        self.assertNotIn("json", text.lower())
        self.assertIn(str(conf.MAX_SKILLS), text)

    def test_names_are_escaped_on_every_page_and_message(self):
        self.sign_in()
        fighter = self.make()
        SkillFighter.objects.filter(pk=fighter.pk).update(name="<script>alert(1)</script>")
        for url in (LIST, f"/skills/{fighter.pk}/delete/"):
            body = self.client.get(url).content.decode()
            self.assertNotIn("<script>alert(1)</script>", body, url)
            self.assertIn("&lt;script&gt;alert(1)", body, url)
        body = self.client.post(f"/skills/{fighter.pk}/delete/", follow=True).content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("Deleted &lt;script&gt;", body)


class SaveAndEditTests(ViewTestCase):
    def test_saving_without_an_account_goes_to_login_and_saves_nothing(self):
        response = self.client.post(NEW, form())
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login/", response["Location"])
        self.assertEqual(SkillFighter.objects.count(), 0)

    def test_saving_creates_a_fighter_with_the_chosen_options(self):
        self.sign_in()
        response = self.client.post(NEW, form(skills={"capture_value": 7, "trade_when_ahead": -3},
                                              o__trade_when_ahead__margin="4", o__capture_value__until_turn="30"))
        fighter = SkillFighter.objects.get()
        # A new fighter goes straight into its first fight, against the sparring bot.
        match = SkillMatch.objects.get()
        self.assertRedirects(response, f"/skills/match/{match.pk}/", fetch_redirect_response=False)
        self.assertEqual((match.owner, [s["kind"] for s in match.fighters], match.fighters[0]["fighter_id"]),
                         (self.owner, ["fighter", "sparring"], fighter.pk))
        page = self.client.get(f"/skills/match/{match.pk}/")
        self.assertContains(page, "Change a skill")
        self.assertContains(page, "Fight someone else")
        self.assertContains(page, f"/skills/#fighter-{fighter.pk}")
        skills = {s["rule"]: s for s in fighter.versions.get().loadout["skills"]}
        self.assertEqual(skills["capture_value"]["weight"], 7)
        self.assertIs(skills["capture_value"]["safe_only"], False)   # box left unticked
        self.assertEqual(skills["capture_value"]["until_turn"], 30)
        self.assertEqual((skills["trade_when_ahead"]["weight"], skills["trade_when_ahead"]["margin"]), (-3, 4))
        self.assertContains(self.client.get(LIST), "Gladiator Owl")

    def test_problems_are_explained_in_plain_sentences_and_nothing_is_saved(self):
        self.sign_in()
        response = self.client.post(NEW, form(name="x", skills={"trade_when_ahead": 5},
                                              o__trade_when_ahead__margin="99"))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "I count as ahead when I lead by this many pawns.&quot; needs a whole number from 1 to 20",
                            status_code=400)
        self.assertContains(response, "The name in this file is &quot;x&quot; but your gladiator is &quot;Gladiator Owl&quot;",
                            status_code=400)
        self.assertEqual(SkillFighter.objects.count(), 0)

    def test_picking_no_skills_is_refused(self):
        self.sign_in()
        response = self.client.post(NEW, form(skills={}))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Use between 1 and 5 skills", status_code=400)

    def test_edit_opens_the_latest_version_and_saving_makes_a_new_one(self):
        self.sign_in()
        fighter = self.make()
        fighters.save_version(fighter, loadout(name="Queen Hunter", weight=3), editor=self.owner)
        page = self.client.get(f"/skills/{fighter.pk}/edit/")
        self.assertContains(page, "version 2")
        self.assertContains(page, 'value="3"')
        response = self.client.post(f"/skills/{fighter.pk}/edit/", form(skills={"capture_value": 9}))
        self.assertRedirects(response, LIST)
        fighter.refresh_from_db()
        self.assertEqual(fighter.name, "Gladiator Owl")      # a new version always takes the gladiator name
        self.assertEqual([v.number for v in fighter.versions.all()], [1, 2, 3])
        self.assertEqual(fighter.versions.get(number=1).loadout["name"], "Queen Hunter")   # history is not rewritten

    def test_other_users_cannot_edit_or_delete(self):
        fighter = self.make()
        self.sign_in(self.other)
        for url in (f"/skills/{fighter.pk}/edit/", f"/skills/{fighter.pk}/delete/"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/edit/", form(name="Stolen")).status_code, 404)
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/delete/").status_code, 404)
        fighter.refresh_from_db()
        self.assertEqual((fighter.name, fighter.is_deleted, fighter.versions.count()), ("Queen Hunter", False, 1))

    def test_visitors_cannot_edit_or_delete(self):
        fighter = self.make()
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/delete/").status_code, 302)
        self.assertEqual(self.client.get(f"/skills/{fighter.pk}/edit/").status_code, 302)
        fighter.refresh_from_db()
        self.assertFalse(fighter.is_deleted)

    def test_delete_asks_first_and_then_soft_deletes(self):
        self.sign_in()
        fighter = self.make()
        confirm = self.client.get(f"/skills/{fighter.pk}/delete/")
        self.assertContains(confirm, "Delete Queen Hunter?")
        fighter.refresh_from_db()
        self.assertFalse(fighter.is_deleted)
        self.assertRedirects(self.client.post(f"/skills/{fighter.pk}/delete/"), LIST)
        fighter.refresh_from_db()
        self.assertTrue(fighter.is_deleted)
        self.assertEqual(fighter.versions.count(), 1)
        self.assertNotContains(self.client.get(LIST), "Queen Hunter")
        self.assertEqual(self.client.get(f"/skills/{fighter.pk}/edit/").status_code, 404)

    def test_every_form_needs_its_csrf_token(self):
        fighter = self.make()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        for url in (NEW, "/skills/ai/", "/skills/upload/", f"/skills/{fighter.pk}/edit/", f"/skills/{fighter.pk}/delete/"):
            self.assertEqual(strict.post(url, form()).status_code, 403, url)
        self.assertEqual(SkillFighter.objects.count(), 1)
        self.assertFalse(SkillFighter.objects.get().is_deleted)
        for url in (NEW, f"/skills/{fighter.pk}/edit/", f"/skills/{fighter.pk}/delete/"):
            self.assertContains(strict.get(url), "csrfmiddlewaretoken", msg_prefix=url)
        self.assertContains(strict.get(f"{NEW}?tab=ai"), 'action="/skills/ai/"')


@override_settings(SKILLS_ENABLED_GAMES=["chess"])      # these tests need games that are switched off
class DisabledGameTests(ViewTestCase):
    def test_a_disabled_game_is_refused_everywhere(self):
        self.sign_in()
        self.assertRedirects(self.client.get(f"{NEW}?game=breakthrough"), NEW)
        response = self.client.post(NEW, form(game="breakthrough", skills={"advance": 5}))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "This game is not open yet", status_code=400)
        self.assertEqual(SkillFighter.objects.count(), 0)
        self.assertEqual(self.client.get(reverse("skills:instructions", args=["breakthrough"])).status_code, 404)
        answer = json.dumps({**CHESS_FIGHTER, "name": "Gladiator Owl", "game": "breakthrough",
                             "skills": [{"rule": "advance", "weight": 4}]})
        self.assertEqual(self.client.post("/skills/ai/", {"game": "chess", "answer": answer}).status_code, 400)
        upload = SimpleUploadedFile("f.json", answer.encode(), content_type="application/json")
        self.assertContains(self.client.post("/skills/upload/", {"file": upload}),
                            "This game is not open yet", status_code=400)

    def test_a_fighter_whose_game_was_switched_off_cannot_be_edited_or_deleted(self):
        self.sign_in()
        with override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"]):
            fighter, _ = fighters.create_fighter(self.owner, loadout(game="breakthrough"))
        self.assertEqual(self.client.get(f"/skills/{fighter.pk}/edit/").status_code, 404)
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/delete/").status_code, 404)

    @override_settings(SKILLS_ENABLED_GAMES=["chess", "breakthrough"])
    def test_an_enabled_game_shows_its_own_rules(self):
        page = self.client.get(f"{NEW}?game=breakthrough")
        self.assertContains(page, "Breakthrough")


class RateLimitTests(ViewTestCase):
    @override_settings(SKILLS_RATE_LIMITS={"save": "2/h"})
    def test_saves_are_limited_per_user(self):
        self.sign_in()
        for _ in range(2):
            self.assertEqual(self.client.post(NEW, form()).status_code, 302)
        blocked = self.client.post(NEW, form())
        self.assertContains(blocked, "You are saving too quickly", status_code=429)
        self.assertEqual(SkillFighter.objects.count(), 2)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(NEW, form(name="Gladiator Fox")).status_code, 302)

    @override_settings(SKILLS_RATE_LIMITS={"upload": "2/h"})
    def test_uploads_are_limited_per_ip_for_visitors(self):
        def upload(ip):
            file = SimpleUploadedFile("f.json", json.dumps(CHESS_FIGHTER).encode())
            return self.client.post("/skills/upload/", {"file": file}, REMOTE_ADDR=ip)
        self.assertEqual([upload("10.0.0.1").status_code for _ in range(2)], [200, 200])
        self.assertContains(upload("10.0.0.1"), "uploaded a lot of files", status_code=429)
        self.assertEqual(upload("10.0.0.2").status_code, 200)

    @override_settings(SKILLS_RATE_LIMITS={"paste": "2/h"})
    def test_pasting_is_limited_even_when_the_text_is_junk(self):
        post = lambda: self.client.post("/skills/ai/", {"game": "chess", "answer": "junk"}, REMOTE_ADDR="10.0.0.3")
        self.assertEqual([post().status_code for _ in range(2)], [400, 400])
        self.assertContains(post(), "pasted a lot of answers", status_code=429)


class PasteParserTests(ViewTestCase):
    GOOD = json.dumps(CHESS_FIGHTER, indent=2)

    def test_reads_a_plain_answer(self):
        self.assertEqual(aiparse.read_pasted_answer(self.GOOD)["name"], "Queen Hunter")

    def test_reads_an_answer_inside_code_fences_and_chat(self):
        for text in (f"Sure! Here is your fighter:\n```json\n{self.GOOD}\n```\nHope that helps!",
                     f"```\n{self.GOOD}\n```",
                     f"Here you go {{as a set}}: {self.GOOD} Anything else?",
                     f'{{"note": "first"}} then\n{self.GOOD}'):
            self.assertEqual(aiparse.read_pasted_answer(text)["skills"][1]["weight"], -2, text)

    def test_junk_gets_a_plain_english_error(self):
        for text, expected in (("", "Nothing was pasted"),
                               ("hello, I cannot help with that", "could not find a fighter"),
                               ("x" * (conf.max_file_bytes() * 8 + 1), "too long"),
                               (self.GOOD.replace('"', "\u201c"), "curly quotes"),
                               (self.GOOD[:-1], "not valid"),
                               (self.GOOD.replace("capture_value", "capture_values"), "unknown rule")):
            with self.assertRaises(SkillValidationError) as caught:
                aiparse.read_pasted_answer(text)
            self.assertIn(expected, " ".join(caught.exception.messages), text[:40])

    def test_the_fighter_itself_must_still_fit_the_size_limit(self):
        big = json.dumps({**CHESS_FIGHTER, "name": "Queen Hunter", "note": "y" * 5000})
        with self.assertRaises(SkillValidationError):
            aiparse.read_pasted_answer(f"Here: {big}")

    def test_pasted_answer_opens_in_the_builder_for_review(self):
        response = self.client.post("/skills/ai/", {"game": "chess", "answer": f"Here:\n```json\n{self.GOOD}\n```"})
        self.assertContains(response, "ready")
        self.assertContains(response, 'value="Queen Hunter"')
        self.assertContains(response, 'value="-2"')
        self.assertEqual(SkillFighter.objects.count(), 0)   # nothing is saved until the person saves

    def test_bad_answer_shows_the_error_on_the_ai_tab(self):
        response = self.client.post("/skills/ai/", {"game": "chess", "answer": "no fighter here"})
        self.assertContains(response, "We could not find a fighter", status_code=400)
        self.assertContains(response, 'id="tab-ai" href="?game=chess&amp;tab=ai" data-panel="panel-ai" aria-selected="true"',
                            status_code=400)


class UploadTests(ViewTestCase):
    def post(self, name, content):
        return self.client.post("/skills/upload/", {"file": SimpleUploadedFile(name, content)})

    def test_a_good_file_opens_in_the_builder_without_saving(self):
        response = self.post("fighter.json", json.dumps(CHESS_FIGHTER).encode())
        self.assertContains(response, 'value="Queen Hunter"')
        self.assertContains(response, "Your file is open")
        self.assertEqual(SkillFighter.objects.count(), 0)

    def test_oversized_file_is_refused(self):
        response = self.post("big.json", b" " * (conf.max_file_bytes() + 1))
        self.assertContains(response, "That file is too large", status_code=400)
        self.assertContains(response, f"under {conf.max_file_bytes() // 1024} KB", status_code=400)

    def test_wrong_kind_of_file_and_missing_file_are_refused(self):
        self.assertContains(self.post("fighter.txt", b"{}"), "small text file a fighter is saved in", status_code=400)
        self.assertContains(self.client.post("/skills/upload/"), "Choose a fighter file to open", status_code=400)

    def test_invalid_content_gets_a_plain_error(self):
        for content, expected in ((b"not a fighter", "extra words around"),
                                  (b'{"format_version": 1, "game": "chess"}', "Add a"),
                                  (b"\xff\xfe\x00", "not plain text"),
                                  (b'{"format_version": 1,}', "not valid")):
            response = self.post("f.json", content)
            self.assertContains(response, expected, status_code=400, msg_prefix=repr(content))
        self.assertEqual(SkillFighter.objects.count(), 0)


class FormReaderTests(ViewTestCase):
    def test_bad_numbers_are_reported_against_the_rule_sentence(self):
        data, problems, draft = builder.read_form("chess", _Post(form(
            skills={"trade_when_ahead": 50}, o__trade_when_ahead__margin="abc")))
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("trade_when_ahead" not in p for p in problems))
        self.assertEqual(draft["trade_when_ahead"]["opts"]["margin"], "abc")

    def test_describe_lists_the_strongest_skill_first_in_plain_words(self):
        rows = builder.describe_loadout({**CHESS_FIGHTER, "skills": [
            {"rule": "give_check", "weight": -2}, {"rule": "capture_value", "weight": 9, "safe_only": True}]})
        self.assertEqual(rows[0]["strength"], "Do it more than anything (+9)")
        self.assertEqual(rows[0]["text"], "Take valuable pieces. Only when I will not lose the piece back.")
        self.assertEqual(rows[1]["strength"], "Avoid it a little (-2)")


class _Post(dict):
    """A form post that also answers getlist, like Django's QueryDict."""
    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]
