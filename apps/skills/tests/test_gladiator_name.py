"""The gladiator name in the skills pages: every saved fighter carries it, the AI prompt uses it, and a file or
pasted answer with another name is refused with a friendly message."""
import json

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from apps.skills import fighters, registry, service
from apps.skills.models import SkillFighter
from apps.skills.tests.test_fighters import SkillsTestCase, loadout
from apps.skills.tests.test_views import CHESS_FIGHTER, form
from apps.skills.validation import SkillValidationError, validate_loadout

NEW = "/skills/new/"
NAME = "Night Owl"


class EnforceTests(SkillsTestCase):
    def setUp(self):
        self.give_name(self.owner, NAME)

    def test_a_missing_or_blank_name_is_filled_in(self):
        for raw in ({"game": "chess", "skills": []}, {"game": "chess", "name": "", "skills": []},
                    {"game": "chess", "name": "   ", "skills": []}):
            self.assertEqual(service.enforce_gladiator_name(raw, self.owner)["name"], NAME)

    def test_the_same_name_is_kept_and_the_original_is_not_changed(self):
        original = {"game": "chess", "name": NAME, "skills": []}
        self.assertEqual(service.enforce_gladiator_name(original, self.owner), original)
        missing = {"game": "chess", "skills": []}
        service.enforce_gladiator_name(missing, self.owner)
        self.assertNotIn("name", missing)

    def test_a_different_name_is_refused_with_both_names_in_the_message(self):
        with self.assertRaises(SkillValidationError) as caught:
            service.enforce_gladiator_name({"game": "chess", "name": "Queen Hunter", "skills": []}, self.owner)
        self.assertEqual(caught.exception.messages, [
            'The name in this file is "Queen Hunter" but your gladiator is "Night Owl". '
            'Change it to "Night Owl" or delete the name line.'])

    def test_adopting_replaces_the_name_for_restored_and_kept_fighters(self):
        result = service.enforce_gladiator_name({"game": "chess", "name": "Queen Hunter"}, self.owner, adopt=True)
        self.assertEqual(result["name"], NAME)

    def test_an_account_without_a_name_cannot_save_and_a_guest_has_none(self):
        for user in (self.other, AnonymousUser(), None):
            with self.assertRaises(service.GladiatorNameMissing):
                service.enforce_gladiator_name({"game": "chess"}, user)
        self.assertEqual(service.gladiator_name_of(self.other), "")
        self.assertEqual(service.gladiator_name_of(None), "")

    def test_the_result_still_goes_through_the_normal_validation(self):
        raw = {"format_version": 1, "game": "chess", "skills": [{"rule": "capture_value", "weight": 4}]}
        validated = validate_loadout(service.enforce_gladiator_name(raw, self.owner))
        self.assertEqual(validated["name"], NAME)


class PromptTests(SkillsTestCase):
    def test_the_prompt_for_a_named_player_shows_the_exact_name(self):
        self.give_name(self.owner, NAME)
        for game in registry.GAMES:
            text = registry.ai_prompt(game, fighter_name=NAME)
            self.assertIn('"name": "Night Owl",', text)
            self.assertIn("Use exactly this name", text)
            self.assertNotIn("A short name for the fighter", text)
        self.assertIn("Use exactly this name", service.ai_prompt_for_users("chess", self.owner))

    def test_a_guest_or_visitor_keeps_the_generic_prompt(self):
        generic = registry.ai_prompt("chess")
        self.assertIn("A short name for the fighter", generic)
        self.assertNotIn("Use exactly this name", generic)
        self.assertEqual(service.ai_prompt_for_users("chess"), generic)
        self.assertEqual(service.ai_prompt_for_users("chess", AnonymousUser()), generic)
        self.assertEqual(service.ai_prompt_for_users("chess", self.other), generic)     # no name chosen yet

    def test_the_copy_instructions_link_gives_a_signed_in_player_their_name(self):
        self.give_name(self.owner, NAME)
        client = Client()
        client.force_login(self.owner)
        url = reverse("skills:instructions", args=["chess"])
        self.assertIn('"name": "Night Owl",', client.get(url).content.decode())
        self.assertIn("A short name for the fighter", Client().get(url).content.decode())


class SavePathsTests(SkillsTestCase):
    def setUp(self):
        cache.clear()
        self.give_name(self.owner, NAME)
        self.client = Client()
        self.client.force_login(self.owner)

    def test_the_builder_is_prefilled_and_read_only(self):
        html = self.client.get(NEW).content.decode()
        self.assertRegex(html, r'<input[^>]*name="name"[^>]*value="Night Owl"[^>]*readonly')

    def test_saving_from_the_builder_uses_the_gladiator_name_and_refuses_another(self):
        refused = self.client.post(NEW, form(name="Queen Hunter"))
        self.assertContains(refused, "but your gladiator is &quot;Night Owl&quot;", status_code=400)
        self.assertFalse(SkillFighter.objects.exists())
        blank = self.client.post(NEW, form(name=""))
        self.assertEqual(blank.status_code, 302)
        self.assertEqual(SkillFighter.objects.get().name, NAME)

    def test_a_pasted_answer_with_another_name_is_refused_and_a_missing_name_is_filled(self):
        different = self.client.post("/skills/ai/", {"game": "chess", "answer": json.dumps(CHESS_FIGHTER)})
        self.assertContains(different, "The name in this file is &quot;Queen Hunter&quot; but your gladiator is "
                                       "&quot;Night Owl&quot;. Change it to &quot;Night Owl&quot; or delete the name line.",
                            status_code=400)
        no_name = {k: v for k, v in CHESS_FIGHTER.items() if k != "name"}
        ok = self.client.post("/skills/ai/", {"game": "chess", "answer": f"Here:\n```json\n{json.dumps(no_name)}\n```"})
        self.assertContains(ok, 'value="Night Owl"')
        same = self.client.post("/skills/ai/", {"game": "chess", "answer": json.dumps({**CHESS_FIGHTER, "name": NAME})})
        self.assertContains(same, 'value="Night Owl"')
        self.assertFalse(SkillFighter.objects.exists())

    def test_an_uploaded_file_with_another_name_is_refused_and_a_missing_name_is_filled(self):
        def upload(data):
            return self.client.post("/skills/upload/", {"file": SimpleUploadedFile("f.json", json.dumps(data).encode())})
        self.assertContains(upload(CHESS_FIGHTER), "but your gladiator is &quot;Night Owl&quot;", status_code=400)
        no_name = {k: v for k, v in CHESS_FIGHTER.items() if k != "name"}
        self.assertContains(upload(no_name), 'value="Night Owl"')

    def test_a_visitor_keeps_the_name_in_the_file(self):
        visitor = Client()
        resp = visitor.post("/skills/ai/", {"game": "chess", "answer": json.dumps(CHESS_FIGHTER)})
        self.assertContains(resp, 'value="Queen Hunter"')

    def test_editing_makes_a_new_version_with_the_gladiator_name_and_old_versions_keep_theirs(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout(name="Queen Hunter"))      # saved before the rule
        edit_page = self.client.get(f"/skills/{fighter.pk}/edit/").content.decode()
        self.assertRegex(edit_page, r'<input[^>]*name="name"[^>]*value="Night Owl"')
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/edit/", form(name="Queen Hunter")).status_code, 400)
        self.assertEqual(self.client.post(f"/skills/{fighter.pk}/edit/", form(name=NAME, skills={"capture_value": 9})).status_code, 302)
        fighter.refresh_from_db()
        self.assertEqual(fighter.name, NAME)
        self.assertEqual(fighter.versions.get(number=1).loadout["name"], "Queen Hunter")
        self.assertEqual(fighter.versions.get(number=1).sha256, fighters.loadout_sha256(fighter.versions.get(number=1).loadout))

    def test_restoring_an_old_version_takes_the_gladiator_name(self):
        fighter, _ = fighters.create_fighter(self.owner, loadout(name="Queen Hunter", weight=3))
        fighters.save_version(fighter, loadout(name=NAME, weight=8), editor=self.owner)
        self.client.post(f"/skills/{fighter.pk}/versions/1/restore/")
        newest = fighter.versions.order_by("-number").first()
        self.assertEqual((newest.number, newest.loadout["name"], newest.loadout["skills"][0]["weight"]), (3, NAME, 3))

    def test_a_fighter_a_guest_built_is_kept_under_the_new_gladiator_name(self):
        session = self.client.session
        session["skills_guest_fighter"] = {**CHESS_FIGHTER, "name": "Guest Hero"}
        session.save()
        self.client.post("/skills/keep/")
        self.assertEqual(SkillFighter.objects.get().name, NAME)
