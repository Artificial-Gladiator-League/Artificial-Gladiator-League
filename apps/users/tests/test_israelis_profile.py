"""Israelis is listed in a guest's Gladiator tab like the other games. Registered accounts have no such tab."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.users.models import UserGameModel


@override_settings(GUEST_MODE_ENABLED=True)
class IsraelisProfileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "guest_isr00001", password=None, is_guest=True, hf_sub="sub-isr", guest_hf_username="isr", ai_name="isr",
            guest_created_at=timezone.now(), guest_expires_at=timezone.now() + timezone.timedelta(days=3),
        )
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):  # keep user_models/ untouched
            UserGameModel.objects.create(user=self.user, game_type="israelis", hf_model_repo_id="isr/israelis-model")
        self.client.force_login(self.user)
        patcher = mock.patch("apps.users.guest_snapshot.ensure_guest_snapshots")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_game_configs_include_israelis_and_profile_renders_it(self):
        resp = self.client.get(reverse("users:profile"))
        self.assertEqual(resp.status_code, 200)
        configs = {g["type"]: g for g in resp.context["game_configs"]}
        self.assertIn("israelis", configs)
        self.assertEqual(configs["israelis"]["model"].hf_model_repo_id, "isr/israelis-model")
        self.assertContains(resp, 'id="id_data_repo_israelis"')

    def test_a_registered_account_has_no_game_configs(self):
        user = get_user_model().objects.create_user("isr_reg", password="pw", ai_name="Isr Gladiator")
        self.client.force_login(user)
        resp = self.client.get(reverse("users:profile"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["game_configs"], [])
        self.assertNotContains(resp, 'id="id_data_repo_israelis"')
