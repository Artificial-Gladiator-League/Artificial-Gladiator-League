"""Israelis is listed in the profile's Gladiator tab like the other games."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.users.models import UserGameModel


class IsraelisProfileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("isr", password="pw")
        with mock.patch("apps.users.model_lifecycle.ensure_user_dirs"):  # keep user_models/ untouched
            UserGameModel.objects.create(user=self.user, game_type="israelis", hf_model_repo_id="isr/israelis-model")
        self.client.force_login(self.user)

    def test_game_configs_include_israelis_and_profile_renders_it(self):
        resp = self.client.get(reverse("users:profile"))
        self.assertEqual(resp.status_code, 200)
        configs = {g["type"]: g for g in resp.context["game_configs"]}
        self.assertIn("israelis", configs)
        self.assertEqual(configs["israelis"]["model"].hf_model_repo_id, "isr/israelis-model")
        self.assertContains(resp, 'id="id_data_repo_israelis"')
        self.assertContains(resp, 'id="repo-file-status-israelis"')
