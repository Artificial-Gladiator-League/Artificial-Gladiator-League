"""The info pages: profile and activation-sent render, and their templates carry no emoji."""
from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

User = get_user_model()

PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


# Arrows, technical, geometric, dingbats, emoji planes and the variation selector (box drawing excluded).
PICTO_RE = re.compile("[\u2190-\u21FF\u2300-\u23FF\u25A0-\u27BF\u2900-\u2BFF\U0001F000-\U0001FFFF\uFE0F]")
SCANNED_TEMPLATES = (
    "users/profile.html",
    "users/activation_sent.html",
    "skills/_files_tab.html",
)


@PLAIN_STATIC
class InfoPagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("reader", password="pw", ai_name="Reader Gladiator")
        self.client.force_login(self.user)

    def test_pages_render(self):
        for name in ("users:profile", "users:activation_sent"):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, name)

    def test_template_sources_have_no_emoji_or_pictographs(self):
        from django.template.loader import get_template
        for name in SCANNED_TEMPLATES:
            with open(get_template(name).origin.name, encoding="utf-8") as fh:
                source = fh.read()
            self.assertIsNone(PICTO_RE.search(source), name)

    def test_activation_sent_has_no_register_again(self):
        html = self.client.get(reverse("users:activation_sent")).content.decode()
        self.assertNotIn(reverse("users:register"), html)
        self.assertNotIn("register again", html.replace("do not need to register again", ""))
        self.assertIn("Check your spam or junk folder. The email comes from agladiator.com.", html)
        self.assertIn("Delivery can take up to 10 minutes.", html)
        self.assertIn(f'href="{reverse("core:contact")}"', html)
        self.assertIn("Your username is reserved while you wait, so you do not need to register again.", html)
