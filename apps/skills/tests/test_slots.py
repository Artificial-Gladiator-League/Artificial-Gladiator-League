"""The two fighter slots per user and game (one built fighter, one skill file) and the skill-file upload."""
import json

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.skills import conf, fighters, mine, registry
from apps.skills.models import SkillFighter, SkillMatch
from apps.skills.tests.test_fighters import SkillsTestCase, loadout

ALL_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]
UPLOAD = reverse("skills:file_upload")
FILES_TAB = "/users/profile/?tab=skill-files"


def named(name, game="chess", weight=5):
    return loadout(name=name, game=game, weight=weight)


class SlotModelTests(SkillsTestCase):
    def test_every_game_has_one_built_slot_and_one_file_slot_per_user(self):
        for game in ALL_GAMES:
            built, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl", game), game=game)
            again, version = fighters.save_to_slot(self.owner, named("Gladiator Owl", game, weight=2), game=game)
            file, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl", game), game=game,
                                            source=SkillFighter.Source.FILE)
            self.assertEqual(built.pk, again.pk, game)           # a new save replaces the old one in the slot
            self.assertEqual(version.number, 2, game)
            self.assertNotEqual(built.pk, file.pk, game)
        self.assertEqual(SkillFighter.objects.filter(owner=self.owner).count(), 8)
        self.assertEqual(SkillFighter.objects.filter(owner=self.owner, slot_key__isnull=False).count(), 8)

    def test_the_database_refuses_a_second_fighter_in_a_slot(self):
        fighter, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl"), game="chess")
        with self.assertRaises(IntegrityError), transaction.atomic():
            SkillFighter.objects.create(owner=self.owner, game="chess", name="Clone", slot_key=fighter.slot_key)

    def test_slots_belong_to_one_user_and_one_game(self):
        mine_, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl"), game="chess")
        theirs, _ = fighters.save_to_slot(self.other, named("Gladiator Fox"), game="chess")
        other_game, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl", "breakthrough"), game="breakthrough")
        self.assertEqual(len({mine_.slot_key, theirs.slot_key, other_game.slot_key}), 3)

    def test_a_fighter_outside_a_slot_cannot_be_edited(self):
        old, _ = fighters.save_to_slot(self.owner, named("Gladiator Owl"), game="chess")
        SkillFighter.objects.filter(pk=old.pk).update(slot_key=None)
        old.refresh_from_db()
        with self.assertRaises(fighters.NotAllowed):
            fighters.save_version(old, named("Gladiator Owl", weight=3), editor=self.owner)
        self.assertEqual(list(fighters.earlier_fighters(self.owner)), [old])
        self.assertEqual(list(fighters.list_fighters(self.owner)), [])


class SlotMigrationTests(SkillsTestCase):
    def test_the_newest_of_several_fighters_keeps_the_slot_and_older_ones_become_history(self):
        import importlib

        from django.apps import apps as django_apps
        migration = importlib.import_module("apps.skills.migrations.0006_fighter_slots")
        old = SkillFighter.objects.create(owner=self.owner, game="chess", name="Old", is_published=True,
                                          accepts_challenges=True)
        new = SkillFighter.objects.create(owner=self.owner, game="chess", name="New")
        elsewhere = SkillFighter.objects.create(owner=self.owner, game="israelis", name="Israelis one")
        migration.assign_slots(django_apps, None)
        old.refresh_from_db(), new.refresh_from_db(), elsewhere.refresh_from_db()
        self.assertEqual(new.slot_key, f"{self.owner.pk}:chess:built")
        self.assertEqual(elsewhere.slot_key, f"{self.owner.pk}:israelis:built")
        self.assertIsNone(old.slot_key)
        self.assertFalse(old.is_deleted)
        self.assertEqual((old.is_published, old.accepts_challenges), (False, False))


class BuiltFighterSaveTests(SkillsTestCase):
    def post(self, game, name="Gladiator Owl", **extra):
        first, second = list(registry.catalog(game))[:2]
        data = {"game": game, "name": name, "skill": [first, second], f"w__{first}": "6", f"w__{second}": "-3", **extra}
        return self.client.post(reverse("skills:new"), data)

    def test_saving_lands_on_the_profile_and_starts_no_fight(self):
        self.give_name(self.owner, "Gladiator Owl")
        self.client.force_login(self.owner)
        for game in ALL_GAMES:
            response = self.post(game)
            self.assertEqual(response.status_code, 302, (game, response.content.decode()[:300]))
            self.assertEqual(response["Location"], "/users/profile/?tab=fighters")
        self.assertFalse(SkillMatch.objects.exists())
        self.assertEqual(SkillFighter.objects.filter(owner=self.owner, source="built").count(), 4)
        self.post("chess")
        self.assertEqual(SkillFighter.objects.filter(owner=self.owner, game="chess").count(), 1)
        self.assertEqual(SkillFighter.objects.get(owner=self.owner, game="chess").versions.count(), 2)


@override_settings(SKILLS_ENABLED_GAMES=ALL_GAMES)
class SkillFileUploadTests(SkillsTestCase):
    def setUp(self):
        cache.clear()      # the upload limit is per person
        self.give_name(self.owner, "Gladiator Owl")
        self.client = Client()
        self.client.force_login(self.owner)

    def upload(self, data, game="chess", name="f.json", follow=False):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        return self.client.post(UPLOAD, {"game": game, "file": SimpleUploadedFile(name, body)}, follow=follow)

    def messages(self, response):
        return " ".join(m.message for m in response.context["messages"])

    def test_a_good_file_fills_the_file_slot_for_its_game(self):
        for game in ALL_GAMES:
            response = self.upload(named("Gladiator Owl", game), game=game, follow=True)
            self.assertRedirects(response, FILES_TAB)
            self.assertIn("Uploaded", self.messages(response))
            fighter = SkillFighter.objects.get(owner=self.owner, game=game, source="file")
            self.assertEqual(fighter.slot_key, f"{self.owner.pk}:{game}:file")
        self.assertFalse(SkillFighter.objects.filter(owner=self.owner, source="built").exists())

    def test_a_second_upload_replaces_the_file_and_keeps_the_old_one_as_a_version(self):
        self.upload(named("Gladiator Owl", weight=5))
        self.upload(named("Gladiator Owl", weight=2))
        fighter = SkillFighter.objects.get(owner=self.owner, source="file")
        self.assertEqual([v.loadout["skills"][0]["weight"] for v in fighter.versions.order_by("number")], [5, 2])

    def test_the_file_and_the_built_fighter_live_side_by_side(self):
        fighters.save_to_slot(self.owner, named("Gladiator Owl", weight=1), game="chess")
        self.upload(named("Gladiator Owl", weight=9))
        self.assertEqual(SkillFighter.objects.filter(owner=self.owner, game="chess", slot_key__isnull=False).count(), 2)

    def test_the_game_in_the_file_must_match_the_box(self):
        response = self.upload(named("Gladiator Owl", "breakthrough"), game="chess", follow=True)
        self.assertIn("This file is for Breakthrough, not Chess", self.messages(response))
        self.assertFalse(SkillFighter.objects.exists())

    def test_the_builder_rules_apply(self):
        cases = {
            "unknown rule": ({**named("Gladiator Owl"), "skills": [{"rule": "no_such_rule", "weight": 3}]}, "no_such_rule"),
            "weight too big": ({**named("Gladiator Owl"), "skills": [{"rule": next(iter(registry.catalog("chess"))),
                                                                       "weight": 99}]}, "weight"),
        }
        for label, (data, expected) in cases.items():
            response = self.upload(data, follow=True)
            self.assertIn(expected.lower(), self.messages(response).lower(), label)
        self.assertFalse(SkillFighter.objects.exists())

    def test_a_file_with_any_name_is_stored_under_the_gladiator_name(self):
        for name in ("Somebody Else", "", "  "):
            self.upload({**named("x"), "name": name})
        self.upload({k: v for k, v in named("x").items() if k != "name"})
        fighter = SkillFighter.objects.get(owner=self.owner, source="file")
        self.assertEqual(fighter.name, "Gladiator Owl")
        self.assertEqual({v.loadout["name"] for v in fighter.versions.all()}, {"Gladiator Owl"})
        self.assertEqual(fighter.versions.count(), 4)      # an identical upload is a new version, never skipped

    def test_the_uploaded_file_shows_in_my_fighters_with_its_version_calendar(self):
        self.upload({**named("x"), "name": "Somebody Else"}, follow=True)
        self.upload(named("Gladiator Owl", weight=2))
        fighter = SkillFighter.objects.get(owner=self.owner, source="file")
        page = self.client.get(reverse("users:profile") + "?tab=fighters")
        rows = [r for g in page.context["skill_groups"] for r in g["rows"] if r["fighter"].game == "chess"]
        self.assertEqual([r["fighter"] for r in rows], [fighter])
        self.assertContains(page, "Uploaded file")
        self.assertContains(page, f'id="vh-{fighter.pk}-card"')
        data = self.client.get(reverse("skills:versions_json", args=[fighter.pk])).json()
        self.assertEqual([(v["number"], v["source"]) for v in data["versions"]], [(1, "file"), (2, "file")])
    def test_size_extension_and_junk_are_refused(self):
        too_big = b" " * (conf.max_file_bytes() + 1)
        for label, body, name in (("size", too_big, "f.json"), ("extension", b"{}", "f.txt"), ("junk", b"not json", "f.json"),
                                  ("empty", b"", "f.json")):
            response = self.upload(body, name=name, follow=True)
            self.assertRedirects(response, FILES_TAB)
            self.assertTrue(self.messages(response), label)
        self.assertFalse(SkillFighter.objects.exists())

    def test_no_file_and_a_closed_game_are_refused(self):
        self.assertTrue(self.messages(self.client.post(UPLOAD, {"game": "chess"}, follow=True)))
        with override_settings(SKILLS_ENABLED_GAMES=["chess"]):
            response = self.upload(named("Gladiator Owl", "breakthrough"), game="breakthrough", follow=True)
            self.assertIn("not open", self.messages(response))
        self.assertFalse(SkillFighter.objects.exists())

    def test_visitors_cannot_upload_and_get_is_not_allowed(self):
        self.assertEqual(self.client.get(UPLOAD).status_code, 405)
        response = Client().post(UPLOAD, {"game": "chess", "file": SimpleUploadedFile("f.json", b"{}")})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login/", response["Location"])

    def test_the_tab_lists_every_open_game_and_the_current_file(self):
        self.upload(named("Gladiator Owl"))
        page = self.client.get(FILES_TAB).content.decode()
        for game in ALL_GAMES:
            self.assertIn(f'id="skill-file-game-{game}"', page)
        fighter = SkillFighter.objects.get(owner=self.owner, source="file")
        self.assertIn(reverse("skills:download", args=[fighter.pk]), page)
        self.assertEqual([g["game"] for g in mine.file_groups(self.owner)], ALL_GAMES)

    def test_download_is_for_the_owner_only(self):
        self.upload(named("Gladiator Owl"))
        fighter = SkillFighter.objects.get(owner=self.owner, source="file")
        url = reverse("skills:download", args=[fighter.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(json.loads(response.content)["name"], "Gladiator Owl")
        stranger = Client()
        stranger.force_login(self.other)
        self.assertEqual(stranger.get(url).status_code, 404)
        self.assertEqual(Client().get(url).status_code, 302)


class EarlierFightersTests(SkillsTestCase):
    def test_older_fighters_show_in_the_profile_as_history(self):
        self.give_name(self.owner, "Gladiator Owl")
        old = SkillFighter.objects.create(owner=self.owner, game="chess", name="Old one")
        from apps.skills.models import SkillFighterVersion
        SkillFighterVersion.objects.create(fighter=old, number=1, loadout=named("Old one"), sha256="x" * 64)
        client = Client()
        client.force_login(self.owner)
        page = client.get(FILES_TAB).content.decode()
        self.assertIn("Earlier fighters", page)
        self.assertIn("Old one", page)
