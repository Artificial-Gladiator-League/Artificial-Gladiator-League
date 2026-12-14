"""Settings for running the test suite on a laptop: no MySQL server, no Redis, and no writes to the
real user_models/ folder.

Use it with:  python manage.py test --settings=agladiator.settings_test
Production settings (settings.py) are imported unchanged; only the things below are replaced.
"""
import atexit
import os
import shutil
import tempfile

# Set before settings.py is read, so every path it derives (live folder, model cache, Hugging Face
# cache) lands in a throwaway folder that is deleted when the test run ends.
_TMP_MODELS = tempfile.mkdtemp(prefix="agl_test_models_")
atexit.register(shutil.rmtree, _TMP_MODELS, ignore_errors=True)
for _name, _sub in (("AGL_USER_MODELS_DIR", "user_models"), ("AGL_SHARED_MODELS_DIR", "shared_models"),
                    ("LIVE_MODELS_ROOT", "live"), ("MODEL_CACHE_ROOT", "user_models"),
                    ("HF_HOME", "hf_home"), ("HF_HUB_CACHE", "hf_hub_cache")):
    os.environ[_name] = os.path.join(_TMP_MODELS, _sub)

# The tests assume the shipped default (guest mode off); a developer's .env may turn it on.
# Set before settings.py is read so everything derived from it follows. Tests that need it on use override_settings.
os.environ["GUEST_MODE_ENABLED"] = "False"

from agladiator.settings import *  # noqa: E402,F401,F403

SKILL_FILES_ROOT = os.path.join(_TMP_MODELS, "skill_files")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # A file only when the screenshot command asks for one (see docs/HOW_SCREENSHOTS.md).
        "NAME": os.environ.get("AGL_TEST_DB_FILE", ":memory:"),
    }
}

from django.contrib.auth.hashers import PBKDF2PasswordHasher  # noqa: E402


class FastPBKDF2PasswordHasher(PBKDF2PasswordHasher):
    """Same hash format as production ("pbkdf2_sha256$...") with one iteration, so tests stay fast and
    tests that check the stored hash format still pass. Tests only."""
    iterations = 1


PASSWORD_HASHERS = ["agladiator.settings_test.FastPBKDF2PasswordHasher"]

# Production serves hashed file names from a manifest that only `collectstatic` writes, so a page that uses a
# new static file fails until it is run. Tests use plain names and do not need collectstatic.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
