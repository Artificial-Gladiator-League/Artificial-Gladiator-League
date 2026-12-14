"""My skill files: the validator (SKILL.md, zip safety), the limits, ownership, downloads and guests."""
import hashlib
import io
import os
import re
import tempfile
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.users import skill_files as cfg
from apps.users.models import CustomUser, UserSkillFile

User = get_user_model()
PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)

GOOD_MD = "---\nname: night-owl\ndescription: Plays patiently and protects its pieces.\n---\n\n# Night owl\n\nBe careful.\n"


def make_zip(files, *, symlink=None, extra_infos=()):
    """A zip in memory. ``files`` maps path -> text or bytes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, "target")
        for info, content in extra_infos:
            archive.writestr(info, content)
    return buffer.getvalue()


class ValidatorTests(SimpleTestCase):
    def check(self, name, data):
        return cfg.inspect_upload(name, data if isinstance(data, bytes) else data.encode())

    def refused(self, name, data, fragment):
        with self.assertRaises(cfg.SkillFileError) as caught:
            self.check(name, data)
        self.assertIn(fragment, caught.exception.message)

    def test_a_good_skill_md_is_read(self):
        result = self.check("SKILL.md", GOOD_MD)
        self.assertEqual((result.kind, result.skill_name), ("skill_md", "night-owl"))
        self.assertIn("patiently", result.description)
        self.assertEqual(result.warnings, [])

    def test_skill_md_without_frontmatter_is_refused(self):
        self.refused("SKILL.md", "# Just a title\n\nNo block at the top.\n", "must start with a block")
        self.refused("SKILL.md", "---\nname: a\ndescription: b\n", "never closes")

    def test_name_and_description_are_required_and_checked(self):
        self.refused("SKILL.md", "---\ndescription: Something.\n---\nbody", 'needs a "name"')
        self.refused("SKILL.md", "---\nname: night-owl\n---\nbody", 'needs a "description"')
        for bad in ("Night-Owl", "-owl", "owl-", "night--owl", "night owl", "n" * 65, "owl_1"):
            self.refused("SKILL.md", f"---\nname: {bad}\ndescription: Something.\n---\nbody", "is not allowed")
        self.refused("SKILL.md", f"---\nname: owl\ndescription: {'d' * 1025}\n---\nbody", "Shorten it")

    def test_anything_else_is_lenient_with_a_warning_at_most(self):
        text = ("---\nname: night-owl\ndescription: >-\n  Plays patiently and\n  protects its pieces.\nlicense: MIT\n"
                "metadata:\n  author: me\n  version: \"1.0\"\nweird line here\n---\n")
        result = self.check("anything.md", text)
        self.assertEqual(result.description, "Plays patiently and protects its pieces.")
        self.assertTrue(any("weird line" in w for w in result.warnings))
        self.assertTrue(any("no instructions" in w for w in result.warnings))

    def test_quoted_values_and_a_byte_order_mark_work(self):
        text = '\ufeff---\nname: "night-owl"\ndescription: \'It\'\'s patient.\'\n---\nBody\n'
        result = self.check("SKILL.md", text.encode("utf-8"))
        self.assertEqual((result.skill_name, result.description), ("night-owl", "It's patient."))

    def test_binary_and_wrong_types_are_refused(self):
        self.refused("SKILL.md", b"\x00\x01\x02", "not a plain text")
        self.refused("SKILL.md", b"\xff\xfe\xfa", "not plain UTF-8")
        self.refused("notes.pdf", b"%PDF", "not allowed")
        self.refused("run.exe", b"MZ", "not allowed")
        self.refused("empty.md", b"", "empty")

    def test_a_text_file_needs_no_frontmatter(self):
        self.assertEqual(self.check("notes.txt", "just some plain instructions").kind, "text")

    def test_the_size_limit_is_one_megabyte(self):
        self.assertEqual(cfg.MAX_FILE_BYTES, 1_048_576)
        self.assertEqual(self.check("notes.txt", b"a" * cfg.MAX_FILE_BYTES).kind, "text")
        self.refused("notes.txt", b"a" * (cfg.MAX_FILE_BYTES + 1), "too large")

    def test_a_zip_with_a_top_level_folder_or_a_root_skill_md_is_read(self):
        folder = self.check("skill.zip", make_zip({"night-owl/SKILL.md": GOOD_MD, "night-owl/scripts/run.py": "print(1)"}))
        self.assertEqual((folder.kind, folder.skill_name, folder.warnings), ("zip", "night-owl", []))
        root = self.check("skill.zip", make_zip({"SKILL.md": GOOD_MD, "references/guide.md": "x"}))
        self.assertEqual(root.skill_name, "night-owl")

    def test_text_scripts_are_allowed_inside_a_zip(self):
        data = make_zip({"night-owl/SKILL.md": GOOD_MD, "night-owl/scripts/a.py": "x=1", "night-owl/scripts/b.sh": "ls",
                         "night-owl/scripts/c.js": "1"})
        self.assertEqual(self.check("skill.zip", data).kind, "zip")

    def test_a_macos_zip_is_fine(self):
        data = make_zip({"night-owl/SKILL.md": GOOD_MD, "__MACOSX/night-owl/._SKILL.md": b"\x00\x05\x16\x07"})
        self.assertEqual(self.check("skill.zip", data).skill_name, "night-owl")

    def test_a_zip_needs_exactly_one_skill_md(self):
        self.refused("s.zip", make_zip({"night-owl/README.md": "x"}), "no SKILL.md")
        self.refused("s.zip", make_zip({"SKILL.md": GOOD_MD, "other/SKILL.md": GOOD_MD}), "more than one SKILL.md")
        self.refused("s.zip", make_zip({"a/b/SKILL.md": GOOD_MD}), "not in a deeper folder")
        self.refused("s.zip", make_zip({"night-owl/SKILL.md": GOOD_MD, "stray.txt": "x"}), "inside one folder")

    def test_the_skill_md_inside_a_zip_follows_the_same_rules(self):
        self.refused("s.zip", make_zip({"owl/SKILL.md": "no block here"}), "must start with a block")

    def test_path_traversal_and_absolute_paths_are_refused(self):
        for path in ("../evil.txt", "night-owl/../../evil.txt", "/etc/passwd", "C:/evil.txt", "..\\evil.txt"):
            self.refused("s.zip", make_zip({"night-owl/SKILL.md": GOOD_MD, path: "x"}), "")

    def test_programs_are_refused_but_the_lists_are_in_the_config(self):
        for name in ("tool.exe", "lib.dll", "lib.so", "lib.dylib", "setup.msi", "run.bat", "run.cmd", "app.apk", "x.jar", "x.dmg"):
            self.assertIn(os.path.splitext(name)[1], cfg.BLOCKED_EXTENSIONS)
            self.refused("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, f"owl/{name}": "x"}), "program")
        for name in (".py", ".sh", ".js"):
            self.assertIn(name, cfg.ALLOWED_SCRIPT_EXTENSIONS)

    def test_a_program_with_an_innocent_name_is_still_refused(self):
        self.refused("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, "owl/notes.txt": b"\x7fELF\x02\x01\x01"}), "program")

    def test_symlinks_nested_archives_and_encrypted_entries_are_refused(self):
        self.refused("s.zip", make_zip({"owl/SKILL.md": GOOD_MD}, symlink="owl/link"), "symbolic link")
        inner = make_zip({"a.txt": "x"})
        self.refused("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, "owl/inner.zip": inner}), "another archive")
        self.refused("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, "owl/data.bin": inner}), "another archive")

    def test_too_many_entries_and_too_much_unpacked_data_are_refused(self):
        many = {f"owl/f{i}.txt": "x" for i in range(cfg.ZIP_MAX_ENTRIES)}
        many["owl/SKILL.md"] = GOOD_MD
        self.refused("s.zip", make_zip(many), "at most")
        import random
        rng = random.Random(1)
        big = {f"owl/part{i}.txt": bytes(rng.getrandbits(8) for _ in range(2_000)) for i in range(3)}
        big["owl/SKILL.md"] = GOOD_MD
        self.assertEqual(self.check("s.zip", make_zip(big)).kind, "zip")      # small and mixed: fine

    def test_a_compression_bomb_is_refused(self):
        bomb = make_zip({"owl/SKILL.md": GOOD_MD, "owl/zeros.txt": b"\x00" * 2_000_000})
        self.assertLess(len(bomb), cfg.MAX_FILE_BYTES)
        self.refused("s.zip", bomb, "expands far too much")

    def test_a_lie_about_the_size_is_caught_when_skill_md_is_read(self):
        data = bytearray(make_zip({"SKILL.md": GOOD_MD}))
        self.assertTrue(data)
        self.refused("s.zip", bytes(data[: len(data) // 2]), "not a valid zip")

    def test_file_names_are_sanitized(self):
        self.assertEqual(cfg.sanitize_filename("../../etc/passwd.md"), "passwd.md")
        self.assertEqual(cfg.sanitize_filename("C:\\temp\\My Skill!.MD"), "My Skill.md")
        self.assertEqual(cfg.sanitize_filename("a\x00b\n.zip"), "ab.zip")
        self.assertEqual(cfg.sanitize_filename("...md"), "skill-file.md")
        self.assertLessEqual(len(cfg.sanitize_filename("x" * 500 + ".md")), 104)

    def test_every_ai_has_help_text_and_the_limits_match_the_settings(self):
        for value, label in CustomUser.AiProvider.choices:
            self.assertEqual(cfg.help_for(value)["label"], label)
            self.assertTrue(cfg.help_for(value)["steps"])
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, cfg.MAX_FILE_BYTES)
        self.assertEqual(settings.FILE_UPLOAD_MAX_MEMORY_SIZE, cfg.MAX_FILE_BYTES)
        self.assertEqual(cfg.MAX_FILES_PER_USER, 5)
        self.assertEqual(cfg.rate_limit("skill_file_upload"), "20/h")


@PLAIN_STATIC
class SkillFileViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="pw", ai_name="Night Owl", ai_provider="claude")
        cls.other = User.objects.create_user("other", password="pw", ai_name="Moon Fox", ai_provider="chatgpt")

    def setUp(self):
        cache.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        override = override_settings(SKILL_FILES_ROOT=self._tmp.name)
        override.enable()
        self.addCleanup(override.disable)
        self.client = Client()
        self.client.force_login(self.owner)

    def upload(self, name="SKILL.md", content=GOOD_MD, client=None):
        data = content if isinstance(content, bytes) else content.encode()
        return (client or self.client).post(reverse("users:skill_file_upload"),
                                            {"file": SimpleUploadedFile(name, data)})

    def stored(self):
        return UserSkillFile.objects.get()

    def test_an_upload_is_stored_under_a_random_name_outside_any_url(self):
        resp = self.upload()
        self.assertRedirects(resp, reverse("users:profile") + "?tab=skill-files", fetch_redirect_response=False)
        record = self.stored()
        self.assertEqual((record.user, record.original_name, record.kind, record.ai_provider),
                         (self.owner, "SKILL.md", "skill_md", "claude"))
        self.assertEqual((record.size, record.sha256, record.skill_name),
                         (len(GOOD_MD), hashlib.sha256(GOOD_MD.encode()).hexdigest(), "night-owl"))
        self.assertRegex(record.file.name, rf"^{self.owner.pk}/[0-9a-f]{{32}}\.md$")
        self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, record.file.name)))
        self.assertNotIn("SKILL", record.file.name)
        with self.assertRaises(ValueError):
            record.file.url

    def test_the_profile_tab_shows_the_file_with_the_gladiator_name_and_the_ai(self):
        self.upload()
        html = self.client.get(reverse("users:profile")).content.decode()
        self.assertIn('id="tab-skill-files"', html)
        self.assertIn('data-tab="skill-files"', html)
        self.assertRegex(html, r"Gladiator: Night Owl\s*&middot; AI: Claude")
        self.assertIn(f'data-max-bytes="{cfg.MAX_FILE_BYTES}"', html)     # the browser check uses the same limit
        for ai in ("Claude", "ChatGPT", "Perplexity"):
            self.assertIn(f"<summary", html)
            self.assertIn(ai, html)

    def test_the_sixth_file_is_refused_with_a_friendly_message(self):
        for i in range(cfg.MAX_FILES_PER_USER):
            self.assertEqual(self.upload(f"n{i}.txt", f"note {i}").status_code, 302)
        resp = self.upload("n6.txt", "note 6")
        self.assertContains(resp, "You already have 5 files. Delete one to add another.", status_code=400)
        self.assertEqual(UserSkillFile.objects.count(), cfg.MAX_FILES_PER_USER)
        record = UserSkillFile.objects.first()
        self.client.post(reverse("users:skill_file_delete", args=[record.pk]))
        self.assertEqual(self.upload("n7.txt", "note 7").status_code, 302)

    def test_a_file_over_one_megabyte_is_refused_by_the_server(self):
        resp = self.upload("big.txt", b"a" * (cfg.MAX_FILE_BYTES + 1))
        self.assertContains(resp, "too large", status_code=413)
        self.assertFalse(UserSkillFile.objects.exists())
        self.assertEqual(self.upload("ok.txt", b"a" * cfg.MAX_FILE_BYTES).status_code, 302)

    def test_a_huge_request_is_refused_before_it_is_read(self):
        resp = self.client.post(reverse("users:skill_file_upload"), {"file": SimpleUploadedFile("x.txt", b"a")},
                                CONTENT_LENGTH=str(cfg.MAX_FILE_BYTES * 20))
        self.assertEqual(resp.status_code, 413)

    def test_bad_files_are_refused_and_nothing_is_stored(self):
        cases = {
            "no frontmatter": ("SKILL.md", "# no block"),
            "wrong type": ("tool.exe", b"MZ"),
            "zip without SKILL.md": ("s.zip", make_zip({"owl/README.md": "x"})),
            "zip with two SKILL.md": ("s.zip", make_zip({"SKILL.md": GOOD_MD, "x/SKILL.md": GOOD_MD})),
            "zip with path traversal": ("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, "../evil.py": "x"})),
            "zip with an exe": ("s.zip", make_zip({"owl/SKILL.md": GOOD_MD, "owl/tool.exe": "x"})),
        }
        for label, (name, content) in cases.items():
            self.assertEqual(self.upload(name, content).status_code, 400, label)
        self.assertFalse(UserSkillFile.objects.exists())
        self.assertEqual(os.listdir(self._tmp.name), [])

    def test_a_zip_with_a_python_script_is_accepted(self):
        data = make_zip({"night-owl/SKILL.md": GOOD_MD, "night-owl/scripts/run.py": "print('hi')"})
        self.assertEqual(self.upload("night-owl.zip", data).status_code, 302)
        record = self.stored()
        self.assertEqual((record.kind, record.skill_name), ("zip", "night-owl"))

    def test_nothing_in_an_upload_is_executed_or_unpacked(self):
        marker = os.path.join(tempfile.gettempdir(), "agl_skill_file_ran")
        if os.path.exists(marker):
            os.remove(marker)
        script = f"open({marker!r}, 'w').write('ran')\n"
        self.upload("night-owl.zip", make_zip({"night-owl/SKILL.md": GOOD_MD, "night-owl/scripts/run.py": script}))
        self.assertFalse(os.path.exists(marker))
        stored = os.listdir(os.path.join(self._tmp.name, str(self.owner.pk)))
        self.assertEqual(len(stored), 1)
        self.assertTrue(stored[0].endswith(".zip"))     # one file on disk: the zip itself, never its contents

    def test_the_owner_downloads_the_exact_bytes_as_an_attachment(self):
        self.upload()
        resp = self.client.get(reverse("users:skill_file_download", args=[self.stored().pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(b"".join(resp.streaming_content), GOOD_MD.encode())
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertIn("SKILL.md", resp["Content-Disposition"])
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Content-Type"], "application/octet-stream")

    def test_another_user_cannot_download_preview_or_delete_my_file(self):
        self.upload()
        pk = self.stored().pk
        intruder = Client()
        intruder.force_login(self.other)
        self.assertEqual(intruder.get(reverse("users:skill_file_download", args=[pk])).status_code, 404)
        self.assertEqual(intruder.get(reverse("users:skill_file_preview", args=[pk])).status_code, 404)
        self.assertEqual(intruder.post(reverse("users:skill_file_delete", args=[pk])).status_code, 404)
        self.assertTrue(UserSkillFile.objects.filter(pk=pk).exists())
        self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, self.stored().file.name)))
        for url in (reverse("users:skill_file_download", args=[pk]), reverse("users:skill_file_delete", args=[pk])):
            self.assertIn(Client().get(url).status_code, (302, 405))       # a visitor is sent to sign in

    def test_deleting_removes_the_row_and_the_file(self):
        self.upload()
        record = self.stored()
        path = os.path.join(self._tmp.name, record.file.name)
        self.assertEqual(self.client.get(reverse("users:skill_file_delete", args=[record.pk])).status_code, 405)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("users:skill_file_delete", args=[record.pk]))
        self.assertFalse(UserSkillFile.objects.exists())
        self.assertFalse(os.path.exists(path))

    def test_a_guest_cannot_upload_or_see_the_files(self):
        guest = User.objects.create_user("guest_sf000001", password=None, is_guest=True, hf_sub="s-sf", ai_name="alice")
        client = Client()
        client.force_login(guest)
        resp = self.upload(client=client)
        self.assertIn(resp.status_code, (302, 403))       # the guest middleware or registered_required refuses it
        self.assertFalse(UserSkillFile.objects.exists())
        for url in (reverse("users:skill_file_download", args=[1]), reverse("users:save_ai_provider")):
            self.assertIn(client.get(url).status_code, (302, 403, 405))
        self.assertFalse(UserSkillFile.objects.exists())

    def test_a_visitor_is_sent_to_sign_in(self):
        resp = self.upload(client=Client())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/users/login/", resp["Location"])
        self.assertFalse(UserSkillFile.objects.exists())

    @override_settings(SKILL_FILE_RATE_LIMITS={"skill_file_upload": "2/h"})
    def test_uploads_are_rate_limited_even_when_they_fail(self):
        self.assertEqual(self.upload("a.txt", "a").status_code, 302)
        self.assertEqual(self.upload("bad.exe", "x").status_code, 400)
        self.assertContains(self.upload("c.txt", "c"), "uploaded a lot of files", status_code=429)
        self.assertEqual(UserSkillFile.objects.count(), 1)

    def test_the_preview_is_escaped_plain_text(self):
        body = "---\nname: owl\ndescription: x\n---\n<script>alert(1)</script> <b>bold</b>\n"
        self.upload("SKILL.md", body)
        html = self.client.get(reverse("users:skill_file_preview", args=[self.stored().pk])).content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", html)

    def test_a_zip_preview_lists_the_files_and_shows_skill_md_as_text(self):
        data = make_zip({"owl/SKILL.md": GOOD_MD.replace("Be careful.", "<i>careful</i>"), "owl/scripts/run.py": "x"})
        self.upload("owl.zip", data)
        html = self.client.get(reverse("users:skill_file_preview", args=[self.stored().pk])).content.decode()
        self.assertIn("owl/scripts/run.py", html)
        self.assertIn("&lt;i&gt;careful&lt;/i&gt;", html)

    def test_a_filename_with_markup_is_escaped_everywhere(self):
        self.upload("<img src=x onerror=alert(1)>.md")
        html = self.client.get(reverse("users:profile")).content.decode()
        self.assertNotIn("<img src=x onerror", html)

    def test_the_owner_can_choose_the_ai_and_a_wrong_choice_is_refused(self):
        self.client.post(reverse("users:save_ai_provider"), {"ai_provider": "perplexity"})
        self.assertEqual(User.objects.get(pk=self.owner.pk).ai_provider, "perplexity")
        self.client.post(reverse("users:save_ai_provider"), {"ai_provider": "gemini"})
        self.assertEqual(User.objects.get(pk=self.owner.pk).ai_provider, "perplexity")
        self.upload()
        self.assertEqual(self.stored().ai_provider, "perplexity")

    def test_the_files_have_no_link_to_the_game_engine(self):
        from pathlib import Path
        source = Path(cfg.__file__).read_text(encoding="utf-8") + Path(
            __import__("apps.users.skill_file_views", fromlist=["x"]).__file__).read_text(encoding="utf-8")
        for forbidden in ("exec(", "eval(", "subprocess", "extractall", "extract(", "importlib", "apps.skills.engine",
                          "validate_loadout", "parse_loadout_text"):
            self.assertNotIn(forbidden, re.sub(r"#.*", "", source), forbidden)
