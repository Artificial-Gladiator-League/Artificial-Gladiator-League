"""Take the pictures used in "How Artificial Gladiator League works" on the home page.

    .\\.venv\\Scripts\\python.exe tools\\how_screenshots.py

It starts a throwaway site on a temporary database filled with made-up demo data (never the real database),
drives it with Playwright, and writes phone (390 px wide) and desktop (1280 px wide) WebP files under 100 KB
to static/img/how/. Nothing is sent to Hugging Face. See docs/HOW_SCREENSHOTS.md.
It lives in tools/, outside apps/, so the no-code isolation tests never scan it.
"""
import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DJANGO_SETTINGS_MODULE"] = "agladiator.settings_test"

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402

MAX_BYTES = 100 * 1024
SIZES = {"phone": {"width": 390, "height": 560, "out_width": 390},
         "desktop": {"width": 1280, "height": 720, "out_width": 760}}


class CommandError(Exception):
    pass


class Command:
    def __init__(self):
        self.stdout = sys.stdout
        self.style = type("Style", (), {"SUCCESS": staticmethod(lambda text: text)})()

    def handle(self, **opts):
        db_file = os.environ.get("AGL_TEST_DB_FILE")
        if opts["seed_only"]:
            if not db_file:
                raise CommandError("Refusing to add demo data: this is not the throwaway database.")
            return self.seed()
        if db_file:
            raise CommandError("AGL_TEST_DB_FILE is already set; run it without it so a fresh temporary database is made.")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise CommandError("Playwright is missing. In .venv run: python -m pip install playwright, "
                               "then: python -m playwright install chromium")
        if sys.platform == "win32":
            import asyncio
            # Daphne selects the selector loop; Playwright starts its browser with a subprocess, which needs this one.
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        out = Path(opts["out"])
        out.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="agl_how_")
        env = dict(os.environ, AGL_TEST_DB_FILE=str(Path(tmp) / "demo.sqlite3"), DJANGO_DEBUG="True")
        manage = [sys.executable, str(Path(settings.BASE_DIR) / "manage.py")]
        base = f"http://127.0.0.1:{opts['port']}"
        server = None
        try:
            self.stdout.write("Preparing the temporary database with demo data...")
            subprocess.run(manage + ["migrate", "--noinput", "-v", "0"], env=env, check=True, capture_output=True)
            done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--seed-only"], env=env,
                                  check=True, capture_output=True, text=True)
            demo = json.loads(done.stdout.strip().splitlines()[-1])
            server = subprocess.Popen(manage + ["runserver", "--noreload", "--insecure", f"127.0.0.1:{opts['port']}"],
                                      env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.wait_for(base + "/skills/new/")
            with sync_playwright() as p:
                browser = p.chromium.launch()
                for label, size in SIZES.items():
                    context = browser.new_context(viewport={"width": size["width"], "height": size["height"]},
                                                  reduced_motion="reduce")
                    context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": demo["session"],
                                          "url": base}])
                    page = context.new_page()
                    for name, shoot in (("builder", self.builder), ("replay", self.replay), ("arena", self.arena)):
                        shoot(page, base, demo)
                        self.save(page.screenshot(), out / f"{name}-{label}.webp", size["out_width"])
                    context.close()
                browser.close()
        finally:
            if server:
                server.terminate()
                server.wait(timeout=20)
            shutil.rmtree(tmp, ignore_errors=True)
        self.stdout.write(self.style.SUCCESS(f"Saved 6 pictures in {out}"))

    def wait_for(self, url):
        for _ in range(60):
            try:
                urllib.request.urlopen(url, timeout=3).close()
                return
            except Exception:
                time.sleep(1)
        raise CommandError("The temporary site did not start.")

    def builder(self, page, base, demo):
        page.goto(f"{base}/skills/new/?game=chess")
        page.fill("#sk-name-input", "Iron Wall")
        for card in page.locator(".sk-card").all()[:3]:
            card.locator(".sk-toggle").click()
        page.locator("#sk-skills-title").scroll_into_view_if_needed()
        page.evaluate("window.scrollTo(0, document.querySelector('#sk-name-input').getBoundingClientRect().top "
                      "+ window.scrollY - 24)")

    def replay(self, page, base, demo):
        page.goto(f"{base}/skills/match/{demo['match']}/")
        page.wait_for_selector("#fm-next:not([disabled])")
        for _ in range(60):
            page.click("#fm-next")
            if page.locator(".fm-card.is-fired").count():
                break
        # Bring the lit skill card into view, with as much of the board above it as fits.
        page.evaluate("var c = document.querySelector('.fm-card.is-fired');"
                      "if (c) { var r = c.getBoundingClientRect();"
                      "window.scrollTo({top: r.top + window.scrollY - window.innerHeight * 0.6, behavior: 'instant'}); }")
        page.wait_for_timeout(300)

    def arena(self, page, base, demo):
        page.goto(f"{base}/skills/arena/")
        page.wait_for_load_state("networkidle")

    def save(self, png, path, width):
        from PIL import Image
        image = Image.open(io.BytesIO(png)).convert("RGB")
        if image.width > width:
            image = image.resize((width, round(image.height * width / image.width)), Image.LANCZOS)
        for quality in range(85, 20, -5):
            data = io.BytesIO()
            image.save(data, "WEBP", quality=quality, method=6)
            if data.tell() <= MAX_BYTES:
                path.write_bytes(data.getvalue())
                self.stdout.write(f"  {path.name}: {image.width}x{image.height}, {data.tell() // 1024} KB")
                return
        raise CommandError(f"{path.name} is still over 100 KB at the lowest quality.")

    def seed(self):
        """Made-up people and fighters, one finished fight, and a signed-in session for the coach."""
        from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
        from django.contrib.sessions.backends.db import SessionStore

        from apps.skills import fighters, service
        from apps.skills.service import run_match_now

        User = get_user_model()
        coach = User.objects.create_user("demo_coach", email="demo.coach@example.com", password="demo-only-password")
        rival = User.objects.create_user("demo_rival", email="demo.rival@example.com", password="demo-only-password")
        mine, _ = fighters.create_fighter(coach, {"format_version": 1, "game": "chess", "name": "Iron Wall", "skills": [
            {"rule": "capture_value", "weight": 6}, {"rule": "control_center", "weight": 4}]})
        theirs = []
        for name, skills in (("Rook Roller", [{"rule": "capture_value", "weight": 4}, {"rule": "control_center", "weight": 6}]),
                             ("Pawn Storm", [{"rule": "capture_value", "weight": 3}, {"rule": "give_check", "weight": 5}])):
            fighter, _ = fighters.create_fighter(rival, {"format_version": 1, "game": "chess", "name": name,
                                                         "skills": skills})
            fighters.set_sharing(fighter, "publish", user=rival)
            fighters.set_sharing(fighter, "accept_on", user=rival)
            theirs.append(fighter)
        fighters.set_sharing(mine, "publish", user=coach)
        fighters.set_sharing(mine, "accept_on", user=coach)
        with mock.patch("apps.skills.service.dispatch"):
            match = service.start_fight(coach, "chess", [mine.versions.latest("pk").loadout,
                                                         theirs[0].versions.latest("pk").loadout])
        run_match_now(match.pk)

        session = SessionStore()
        session[SESSION_KEY] = str(coach.pk)
        session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        session[HASH_SESSION_KEY] = coach.get_session_auth_hash()
        session.save()
        self.stdout.write(json.dumps({"session": session.session_key, "match": match.pk}))


def main():
    parser = argparse.ArgumentParser(description="Take the how-it-works screenshots of the no-code skills pages "
                                                 "with demo data on a temporary database.")
    parser.add_argument("--out", default=str(Path(settings.BASE_DIR) / "static" / "img" / "how"),
                        help="Folder for the WebP files (default: static/img/how).")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seed-only", action="store_true", help=argparse.SUPPRESS)
    try:
        Command().handle(**vars(parser.parse_args()))
    except CommandError as error:
        sys.exit(f"Error: {error}")


if __name__ == "__main__":
    main()
