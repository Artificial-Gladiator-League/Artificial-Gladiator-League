"""Settings for running the test suite on a laptop: no MySQL server and no Redis.

Use it with:  python manage.py test --settings=agladiator.settings_test
Production settings (settings.py) are imported unchanged; only the things below are replaced.
"""
import os

from agladiator.settings import *  # noqa: E402,F401,F403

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
