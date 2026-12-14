"""Repo-ID helpers (still used by the guest repo form) and the guide pages that replaced the Hugging Face setup.

The registered-account Hugging Face setup (connect repo, verify ownership, guided steps) was removed, and its
tests with it.
"""
from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.users.repo_id import normalize_hf_repo_id
from apps.users.views import _check_repo_id_shape

User = get_user_model()

PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


class NormalizeRepoIdTests(SimpleTestCase):
    def test_plain_id_unchanged(self):
        self.assertEqual(normalize_hf_repo_id("owner/repo"), "owner/repo")

    def test_whitespace_stripped(self):
        self.assertEqual(normalize_hf_repo_id("  owner/repo \n"), "owner/repo")

    def test_empty_and_none(self):
        self.assertEqual(normalize_hf_repo_id(""), "")
        self.assertEqual(normalize_hf_repo_id(None), "")
        self.assertEqual(normalize_hf_repo_id("   "), "")

    def test_model_url(self):
        self.assertEqual(normalize_hf_repo_id("https://huggingface.co/owner/repo"), "owner/repo")

    def test_trailing_slash(self):
        self.assertEqual(normalize_hf_repo_id("https://huggingface.co/owner/repo/"), "owner/repo")

    def test_tree_and_blob(self):
        self.assertEqual(normalize_hf_repo_id("https://huggingface.co/owner/repo/tree/main"), "owner/repo")
        self.assertEqual(
            normalize_hf_repo_id("https://huggingface.co/owner/repo/blob/main/README.md"), "owner/repo"
        )

    def test_datasets_prefix(self):
        self.assertEqual(normalize_hf_repo_id("https://huggingface.co/datasets/owner/data"), "owner/data")
        self.assertEqual(
            normalize_hf_repo_id("https://huggingface.co/datasets/owner/data/tree/main/"), "owner/data"
        )

    def test_query_fragment_and_surrounding_space(self):
        self.assertEqual(
            normalize_hf_repo_id("  https://huggingface.co/owner/repo?library=x#files "), "owner/repo"
        )

    def test_http_www_and_case(self):
        self.assertEqual(normalize_hf_repo_id("HTTP://www.HuggingFace.co/Owner/Repo"), "Owner/Repo")

    def test_space_urls_left_for_validator(self):
        for url in (
            "https://huggingface.co/spaces/owner/repo",
            "https://owner-repo.hf.space",
        ):
            normalized = normalize_hf_repo_id(url)
            self.assertEqual(normalized, url)
            self.assertIn("not the Space URL", _check_repo_id_shape(normalized))

    def test_hf_space_suggestion_kept(self):
        err = _check_repo_id_shape(normalize_hf_repo_id("https://alice-mymodel.hf.space/"))
        self.assertIn("not the Space URL", err)
        self.assertIn("alice/mymodel", err)

    def test_unrecognised_urls_unchanged(self):
        for url in (
            "https://huggingface.co/owner",
            "https://huggingface.co/",
            "https://huggingface.co/owner/repo/unknown/x",
            "https://example.com/owner/repo",
        ):
            self.assertEqual(normalize_hf_repo_id(url), url)

    def test_normalized_url_passes_shape_check(self):
        self.assertIsNone(_check_repo_id_shape(normalize_hf_repo_id("https://huggingface.co/owner/repo/tree/main")))


class GuestNextStepLineTests(SimpleTestCase):
    def test_next_step_lines_name_buttons(self):
        from types import SimpleNamespace
        from apps.users.guided_steps import next_step_line

        def cfg(num):
            steps = [{"num": i, "state": "current" if i == num else "done"} for i in (1, 2, 3, 4)]
            return [{"label": "Chess", "steps": steps, "model": SimpleNamespace(
                status="active", ContractStatus=SimpleNamespace(FAILED="failed"),
            )}]

        self.assertIn("Open Access Settings", next_step_line(cfg(2)))
        self.assertIn("Save and verify", next_step_line(cfg(2)))
        self.assertIn("Copy file name", next_step_line(cfg(3)))
        self.assertIn("Verify Ownership", next_step_line(cfg(3)))
        self.assertIn("Verify Ownership", next_step_line(cfg(4)))


# Arrows, technical, geometric, dingbats, emoji planes and the variation selector (box drawing excluded).
PICTO_RE = re.compile("[\u2190-\u21FF\u2300-\u23FF\u25A0-\u27BF\u2900-\u2BFF\U0001F000-\U0001FFFF\uFE0F]")
SCANNED_TEMPLATES = (
    "users/profile.html",
    "users/activation_sent.html",
    "users/_skill_files_tab.html",
    "core/how_to_upload.html",
    "core/how_it_works.html",
)


@PLAIN_STATIC
class InfoPagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("reader", password="pw", ai_name="Reader Gladiator")
        self.client.force_login(self.user)

    def test_pages_render(self):
        for name in ("users:profile", "users:activation_sent", "core:how_to_upload", "core:how_it_works"):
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

    def test_how_to_upload_explains_the_gladiator_name_and_the_skill_files(self):
        html = self.client.get(reverse("core:how_to_upload")).content.decode()
        for anchor in ("step-account", "step-fighter", "step-skill-files", "troubleshooting"):
            self.assertIn(f'id="{anchor}"', html)
            self.assertIn(f'href="#{anchor}"', html)
        self.assertIn("permanent and cannot be changed later", html)
        for ai in ("Claude", "ChatGPT", "Perplexity"):
            self.assertIn(ai, html)
        self.assertIn("up to 5 files, each at most 1 MB", html.replace("\n", " "))

    def test_how_it_works_covers_the_new_flow(self):
        html = self.client.get(reverse("core:how_it_works")).content.decode()
        for anchor in ("gladiator-name", "skill-files", "rules", "faq"):
            self.assertIn(f'id="{anchor}"', html)
        self.assertIn(reverse("core:how_to_upload"), html)

    def test_the_guide_pages_no_longer_ask_for_hugging_face(self):
        for name in ("core:how_to_upload", "core:how_it_works"):
            html = self.client.get(reverse(name)).content.decode()
            visible = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
            self.assertNotRegex(visible, r"(?i)hugging\s?face|\brepos?\b|AGL_VERIFY", name)
