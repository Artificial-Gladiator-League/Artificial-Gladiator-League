"""The gladiator name: chosen at registration, permanent, unique ignoring case, never renamed except by the
management command (which leaves an audit row)."""
from io import StringIO
from unittest import mock

from django.contrib.admin.sites import site as admin_site
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.skills.models import SkillFighter
from apps.users import gladiator
from apps.users.admin import CustomUserAdmin
from apps.users.forms import ProfileForm, RegistrationForm
from apps.users.models import CustomUser, GladiatorNameChange

User = get_user_model()
PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


def reg_data(**over):
    data = {
        "username": "newbie", "password": "longenough1", "confirm_password": "longenough1",
        "email": "newbie@example.com", "ai_name": "Night Owl", "ai_provider": "claude", "names_confirm": "on",
        "country": "IN", "country_confirm": "on", "consent": "on", "captcha": "",
    }
    data.update(over)
    return data


def make_user(username="owl", name="Night Owl", **extra):
    return User.objects.create_user(username, password="pw", ai_name=name, **extra)


@PLAIN_STATIC
@override_settings(
    RECAPTCHA_TESTING=True,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "gladiator-tests"}},
)
class RegistrationNameTests(TestCase):
    def setUp(self):
        cache.clear()

    @mock.patch("apps.users.views.EmailMultiAlternatives")
    def test_registration_works_with_no_hugging_face_data(self, mail):
        resp = self.client.post(reverse("users:register"), reg_data())
        self.assertRedirects(resp, reverse("users:activation_sent"), fetch_redirect_response=False)
        user = User.objects.get(username="newbie")
        self.assertEqual((user.ai_name, user.gladiator_name_key, user.ai_provider), ("Night Owl", "night owl", "claude"))
        self.assertEqual((user.hf_username, user.hf_model_repo_id, user.hf_oauth_token_encrypted), ("", "", ""))
        self.assertFalse(user.game_models.exists())

    def test_the_page_has_the_warning_the_checkbox_and_the_ai_choice(self):
        html = self.client.get(reverse("users:register")).content.decode()
        self.assertIn("This name is permanent and cannot be changed later", html)
        self.assertIn('name="names_confirm"', html)
        for choice in ("Claude", "ChatGPT", "Perplexity"):
            self.assertIn(choice, html)
        self.assertNotRegex(html.split('id="registerForm"')[1].split("</form>")[0], r"(?i)hugging|repo")

    def test_the_name_follows_the_fighter_name_rules(self):
        for bad in ("x", "a" * 41, "Night \U0001F989 Owl", "tab\tname", "   "):
            form = RegistrationForm(reg_data(ai_name=bad))
            self.assertFalse(form.is_valid(), repr(bad))
            self.assertIn("ai_name", form.errors, repr(bad))
        self.assertTrue(RegistrationForm(reg_data(ai_name="O'Brien-7")).is_valid())

    def test_a_name_that_differs_only_by_case_or_folding_is_taken(self):
        make_user(name="Strasse Owl")
        for same in ("strasse owl", "STRASSE OWL", "Stra\u00dfe Owl", "Strasse   Owl"):
            form = RegistrationForm(reg_data(ai_name=same))
            self.assertFalse(form.is_valid(), same)
            self.assertIn("already taken", " ".join(form.errors["ai_name"]), same)

    def test_reserved_names_are_refused(self):
        for reserved in ("admin", "Administrator", "STAFF", "moderator", "Support", "official", "system",
                         "Ad-min", "Sparring Partner", "Berserker", "fortress", "SQUEEZER"):
            form = RegistrationForm(reg_data(ai_name=reserved))
            self.assertFalse(form.is_valid(), reserved)
            self.assertIn("reserved", " ".join(form.errors["ai_name"]), reserved)

    def test_every_preset_fighter_name_is_reserved(self):
        from apps.skills import presets
        for game in ("chess", "breakthrough", "israelis", "israelis_holdem"):
            for name in [f.get("name") for f in presets.ready_fighters(game)] + [presets.sparring_bot(game)["name"]]:
                self.assertTrue(gladiator.is_reserved(name), name)

    def test_the_confirmation_and_the_ai_choice_are_required(self):
        for missing in ("names_confirm", "ai_provider"):
            data = reg_data()
            del data[missing]
            form = RegistrationForm(data)
            self.assertFalse(form.is_valid(), missing)
            self.assertIn(missing, form.errors)
        self.assertFalse(RegistrationForm(reg_data(ai_provider="gemini")).is_valid())

    @mock.patch("apps.users.views.EmailMultiAlternatives")
    def test_a_second_registration_with_the_same_name_creates_nothing(self, mail):
        self.client.post(reverse("users:register"), reg_data())
        resp = self.client.post(reverse("users:register"), reg_data(username="second", email="s@example.com"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(User.objects.filter(ai_name__iexact="Night Owl").count(), 1)


@PLAIN_STATIC
class ImmutableNameTests(TestCase):
    """The name cannot change through any path. Every layer is checked on its own."""

    def setUp(self):
        self.user = make_user()
        self.client.force_login(self.user)

    def fresh(self):
        return User.objects.get(pk=self.user.pk)

    def assert_unchanged(self):
        user = self.fresh()
        self.assertEqual((user.ai_name, user.gladiator_name_key), ("Night Owl", "night owl"))

    def test_model_save_refuses_to_change_a_name_that_is_set(self):
        user = self.fresh()
        user.ai_name = "Someone Else"
        with self.assertRaises(ValidationError):
            user.save()
        for fields in (["ai_name"], ["gladiator_name_key"], ["ai_name", "elo"]):
            with self.assertRaises(ValidationError):
                self.fresh().save(update_fields=fields)
        self.assert_unchanged()

    def test_a_new_object_that_was_just_created_is_guarded_too(self):
        created = make_user("fresh", "Fresh Owl")
        created.ai_name = "Renamed"
        with self.assertRaises(ValidationError):
            created.save()
        self.assertEqual(User.objects.get(pk=created.pk).ai_name, "Fresh Owl")

    def test_a_stale_copy_cannot_overwrite_the_name_and_other_fields_still_save(self):
        stale = self.fresh()
        gladiator.rename_gladiator(self.fresh(), "Moon Owl", reason="test", changed_by="test")
        stale.elo = 1555
        stale.save()
        user = self.fresh()
        self.assertEqual((user.ai_name, user.elo), ("Moon Owl", 1555))

    def test_the_name_is_in_no_model_form_that_edits_a_user(self):
        for field in ("ai_name", "gladiator_name_key"):
            self.assertNotIn(field, ProfileForm._meta.fields)
            self.assertNotIn(field, ProfileForm().fields)
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("root", "r@example.com", "pw")
        model_admin = CustomUserAdmin(CustomUser, admin_site)
        form = model_admin.get_form(request, self.user, change=True)
        self.assertNotIn("ai_name", form.base_fields)
        self.assertNotIn("gladiator_name_key", form.base_fields)

    def test_the_admin_shows_the_name_read_only(self):
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("root", "r@example.com", "pw")
        model_admin = CustomUserAdmin(CustomUser, admin_site)
        for obj in (self.user, None):
            readonly = model_admin.get_readonly_fields(request, obj)
            self.assertIn("ai_name", readonly)
            self.assertIn("gladiator_name_key", readonly)

    def test_no_view_can_rename_it(self):
        for url, data in (
            (reverse("users:profile"), {"ai_name": "Hacked", "username": self.user.username}),
            (reverse("users:save_gladiator_field"), {"field": "ai_name", "value": "Hacked"}),
            (reverse("users:save_gladiator_field"), {"field": "gladiator_name_key", "value": "hacked"}),
            (reverse("users:choose_gladiator_name"), {"ai_name": "Hacked", "names_confirm": "on"}),
            (reverse("users:save_ai_provider"), {"ai_provider": "claude", "ai_name": "Hacked"}),
        ):
            self.client.post(url, data)
            self.assert_unchanged()

    def test_there_is_no_url_or_view_that_renames_a_gladiator(self):
        from django.urls import URLPattern, URLResolver, get_resolver

        def walk(patterns):
            for pattern in patterns:
                if isinstance(pattern, URLResolver):
                    yield from walk(pattern.url_patterns)
                elif isinstance(pattern, URLPattern):
                    yield pattern

        for pattern in walk(get_resolver().url_patterns):
            label = f"{pattern.name} {getattr(pattern.callback, '__name__', '')}".lower()
            self.assertNotIn("rename", label)
            self.assertNotIn("change_name", label)

    def test_claiming_again_is_refused(self):
        with self.assertRaises(ValidationError):
            gladiator.claim_name(self.fresh(), "Another Name")
        self.assert_unchanged()

    def test_only_the_command_changes_it_and_it_writes_an_audit_row(self):
        out = StringIO()
        call_command("rename_gladiator", self.user.pk, "Moon Owl", "--reason", "Asked by the player", stdout=out)
        user = self.fresh()
        self.assertEqual((user.ai_name, user.gladiator_name_key), ("Moon Owl", "moon owl"))
        log = GladiatorNameChange.objects.get()
        self.assertEqual((log.user_id, log.old_name, log.new_name, log.reason),
                         (self.user.pk, "Night Owl", "Moon Owl", "Asked by the player"))
        self.assertTrue(log.changed_by_label)
        self.assertLessEqual(abs((timezone.now() - log.changed_at).total_seconds()), 60)

    def test_the_command_needs_a_reason_and_follows_the_same_rules(self):
        with self.assertRaises(CommandError):
            call_command("rename_gladiator", self.user.pk, "Moon Owl")
        with self.assertRaises(CommandError):
            call_command("rename_gladiator", self.user.pk, "Moon Owl", "--reason", "   ")
        make_user("other", "Taken Name")
        for bad in ("taken name", "Admin", "x"):
            with self.assertRaises(CommandError):
                call_command("rename_gladiator", self.user.pk, bad, "--reason", "test")
        with self.assertRaises(CommandError):
            call_command("rename_gladiator", 999999, "Moon Owl", "--reason", "test")
        self.assert_unchanged()
        self.assertFalse(GladiatorNameChange.objects.exists())

    def test_a_guest_is_unaffected_and_has_no_gladiator_name(self):
        guest = User.objects.create_user("guest_gl000001", password=None, is_guest=True, hf_sub="s-g",
                                         guest_hf_username="alice", ai_name="alice")
        self.assertEqual(guest.gladiator_name, "")
        guest.ai_name = "alice-2"
        guest.save()
        self.assertEqual(User.objects.get(pk=guest.pk).ai_name, "alice-2")
        self.assertIsNone(User.objects.get(pk=guest.pk).gladiator_name_key)


@PLAIN_STATIC
class ClaimExistingAccountTests(TestCase):
    """An older real account with no name chooses one on its first profile visit. After that it is permanent."""

    def setUp(self):
        self.user = User.objects.create_user("oldtimer", password="pw")
        self.client.force_login(self.user)

    def test_the_first_profile_visit_asks_for_a_name(self):
        resp = self.client.get(reverse("users:profile"))
        self.assertRedirects(resp, reverse("users:choose_gladiator_name"), fetch_redirect_response=False)
        page = self.client.get(reverse("users:choose_gladiator_name"))
        self.assertContains(page, "This name is permanent and cannot be changed later")
        self.assertContains(page, 'name="names_confirm"')

    def test_choosing_a_name_saves_it_once_and_the_profile_then_opens(self):
        resp = self.client.post(reverse("users:choose_gladiator_name"), {"ai_name": "Old Timer", "names_confirm": "on"})
        self.assertRedirects(resp, reverse("users:profile"), fetch_redirect_response=False)
        user = User.objects.get(pk=self.user.pk)
        self.assertEqual((user.ai_name, user.gladiator_name_key), ("Old Timer", "old timer"))
        self.assertEqual(self.client.get(reverse("users:profile")).status_code, 200)
        # A second attempt changes nothing and the page just goes back to the profile.
        again = self.client.post(reverse("users:choose_gladiator_name"), {"ai_name": "Different", "names_confirm": "on"})
        self.assertRedirects(again, reverse("users:profile"), fetch_redirect_response=False)
        self.assertEqual(User.objects.get(pk=self.user.pk).ai_name, "Old Timer")

    def test_the_checkbox_and_the_rules_apply(self):
        make_user("holder", "Taken Name")
        for data in ({"ai_name": "Old Timer"}, {"ai_name": "taken name", "names_confirm": "on"},
                     {"ai_name": "admin", "names_confirm": "on"}, {"ai_name": "x", "names_confirm": "on"}):
            resp = self.client.post(reverse("users:choose_gladiator_name"), data)
            self.assertEqual(resp.status_code, 400, data)
            self.assertFalse(User.objects.get(pk=self.user.pk).ai_name, data)

    def test_until_the_name_is_set_no_fighter_can_be_saved(self):
        data = {"game": "chess", "name": "Old Timer", "skill": ["capture_value"], "w__capture_value": "5"}
        resp = self.client.post("/skills/new/", data)
        self.assertContains(resp, "Choose your gladiator name", status_code=400)
        self.assertFalse(SkillFighter.objects.exists())
        gladiator.claim_name(self.user, "Old Timer")
        saved = self.client.post("/skills/new/", data)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(SkillFighter.objects.get().name, "Old Timer")

    def test_a_guest_is_never_sent_to_the_name_page(self):
        guest = User.objects.create_user("guest_cl000001", password=None, is_guest=True, hf_sub="s-c", ai_name="alice")
        client = self.client_class()
        client.force_login(guest)
        self.assertIn(client.get(reverse("users:choose_gladiator_name")).status_code, (302, 403))
        self.assertIn(client.post(reverse("users:choose_gladiator_name"),
                                  {"ai_name": "Guest Hero", "names_confirm": "on"}).status_code, (302, 403))
        self.assertEqual(User.objects.get(pk=guest.pk).ai_name, "alice")
        self.assertIsNone(User.objects.get(pk=guest.pk).gladiator_name_key)
