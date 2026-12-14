# ──────────────────────────────────────────────
# agladiator/settings.py — Artificial Gladiator
# ──────────────────────────────────────────────
import os
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-CHANGE-ME-in-production-!@#$%^&*()",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "True").lower() in ("true", "1", "yes")

ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# ── Applications ──────────────────────────────
INSTALLED_APPS = [
    "daphne",                       # ASGI server (must be before django apps)
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",         # Site domain (agladiator.com) used by sitemap.xml / robots.txt
    "django.contrib.sitemaps",
    # Project apps
    "apps.core",
    "apps.users",
    "apps.tournaments",
    "apps.games",
    "apps.forum",
    "apps.news",
    "apps.skills",                  # no-code Skills: data-only fighters and their matches
    # Chat app removed
    # Third‑party
    "channels",
    "django_countries",             # only for its bundled flag images (static/flags/*.gif)
    # django_recaptcha removed — native reCAPTCHA v3 via Google siteverify API
    # (no package needed; reinstall with fix_recaptcha.bat if you revert)
]

# ── Middleware ─────────────────────────────────
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.users.guest_middleware.GuestAccessMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# WhiteNoise — production static-file serving (pip install whitenoise)
try:
    import whitenoise  # noqa: F401
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
except ImportError:
    pass

ROOT_URLCONF = "agladiator.urls"

# The Site row (id 1) is set to agladiator.com by apps/core migration 0001.
SITE_ID = 1

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.active_play",
                "apps.core.context_processors.platform_limits",
            ],
        },
    },
]

WSGI_APPLICATION = "agladiator.wsgi.application"
ASGI_APPLICATION = "agladiator.asgi.application"

# ── Database (MySQL) ──────────────────────────
# All credentials MUST be supplied via environment variables / .env file.
# Never commit real credentials to source control.
# Create a dedicated MySQL user: GRANT ALL ON agladiator.* TO 'agladiator_user'@'localhost';
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": os.environ.get("DB_NAME", "agladiator"),
        "USER": os.environ.get("DB_USER", ""),          # set in .env — do NOT use root
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),  # set in .env — no default
        "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
        "PORT": os.environ.get("DB_PORT", "3306"),
        "OPTIONS": {
            "charset": "utf8mb4",
            "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
        },
    }
}

# ── Channel Layers (Redis) ────────────────────
# Use Redis in production; fall back to in-memory for local dev if Redis is unavailable.
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")

# ── Cache (Redis) ─────────────────────────────
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

CHANNEL_LAYERS = {
    "default": {
        # NOTE: must be the pubsub layer, NOT channels_redis.core.RedisChannelLayer.
        # The .core layer issues BZPOPMIN, which only exists in Redis ≥ 5.0.
        # The MicrosoftArchive Redis 3.0.504 build (the easy Windows install)
        # does not support BZPOPMIN and would crash every WebSocket worker
        # with: redis.exceptions.ResponseError: unknown command 'BZPOPMIN'.
        # The pubsub layer uses PUBLISH/SUBSCRIBE only and works on any Redis.
        "BACKEND": "channels_redis.pubsub.RedisPubSubChannelLayer",
        "CONFIG": {
            "hosts": [REDIS_URL],
        },
    },
}

# Auto-detect Redis availability in DEBUG mode and fall back to in-memory
if DEBUG:
    try:
        import redis as _redis
        _r = _redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1)
        _r.ping()
    except Exception:
        CHANNEL_LAYERS = {
            "default": {
                "BACKEND": "channels.layers.InMemoryChannelLayer",
            },
        }
        CACHES = {
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            }
        }
        CELERY_TASK_ALWAYS_EAGER = True
        CELERY_TASK_EAGER_PROPAGATES = True
        CELERY_BROKER_URL = "memory://"
        CELERY_RESULT_BACKEND = "cache+memory://"

# ── Auth ───────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/users/login/"
LOGIN_REDIRECT_URL = "/games/lobby/"
LOGOUT_REDIRECT_URL = "/"

AUTH_USER_MODEL = "users.CustomUser"

# ── Google reCAPTCHA v3 ───────────────────────
# Setup:
#   1. Go to https://www.google.com/recaptcha/admin/create
#   2. Choose "reCAPTCHA v3" and add your domain (e.g. artificialgladiator.com)
#   3. Copy Site Key  → RECAPTCHA_PUBLIC_KEY  in your .env
#      Copy Secret Key → RECAPTCHA_PRIVATE_KEY in your .env
#
# Bypass flag (RECAPTCHA_TESTING):
#   - When True, the siteverify API call is skipped and all tokens are accepted.
#   - Automatically True in DEBUG mode so local dev is never blocked by reCAPTCHA.
#   - Must be False (or unset) in production for real score validation to run.

# Read and strip keys from the environment (strip guards against .env whitespace).
RECAPTCHA_PUBLIC_KEY = os.environ.get("RECAPTCHA_PUBLIC_KEY", "").strip()
RECAPTCHA_PRIVATE_KEY = os.environ.get("RECAPTCHA_PRIVATE_KEY", "").strip()

# Allow explicit override via env; always force True in DEBUG so localhost
# (which receives a score of 0.0 from Google) is never blocked.
RECAPTCHA_TESTING = os.environ.get("RECAPTCHA_TESTING", "").lower() in ("true", "1", "yes")
if DEBUG:
    RECAPTCHA_TESTING = True

# In DEBUG mode with no real keys configured, fall back to Google's official
# always-pass test credentials so the widget renders and submissions succeed
# locally without needing a Google account.
# See: https://developers.google.com/recaptcha/docs/faq
#      #id-like-to-run-automated-tests-with-recaptcha-what-should-i-do
_RECAPTCHA_TEST_SITE_KEY   = "6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI"
_RECAPTCHA_TEST_SECRET_KEY = "6LeIxAcTAAAAAGG-vFI1TnRWxMZNFuojJ4WifJWe"
if DEBUG and not RECAPTCHA_PUBLIC_KEY:
    RECAPTCHA_PUBLIC_KEY  = _RECAPTCHA_TEST_SITE_KEY
    RECAPTCHA_PRIVATE_KEY = _RECAPTCHA_TEST_SECRET_KEY

# Minimum v3 score to accept (0.0 = likely bot, 1.0 = likely human).
# Has no effect when RECAPTCHA_TESTING=True.
RECAPTCHA_REQUIRED_SCORE = float(os.environ.get("RECAPTCHA_REQUIRED_SCORE", "0.5"))

# ── django-ratelimit defaults ─────────────────
# Registration endpoint is decorated with @ratelimit(key='ip', rate='5/h').
# No global override needed; the decorator on views.register controls the limit.

# ── Email ─────────────────────────────────────
# Console backend for development; override with SMTP in production.
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend",
)
DEFAULT_FROM_EMAIL = os.environ.get(
    "DEFAULT_FROM_EMAIL",
    "noreply@artificialgladiator.com",
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True").lower() in ("true", "1", "yes")
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
# Comma-separated "Name <addr>" or plain addresses; mail_admins() is a no-op without this.
ADMINS = [
    tuple(entry.strip().split("|", 1))
    for entry in os.environ.get("ADMIN_EMAILS", "").split(",")
    if "|" in entry.strip()
]
SITE_URL = os.environ.get("SITE_URL", "https://artificialgladiator.com")

# Global publisher identity used in news structured data (JSON-LD).
PUBLISHER_NAME = os.environ.get("PUBLISHER_NAME", "Artificial Gladiator")
PUBLISHER_LOGO_STATIC_PATH = "img/apple-touch-icon.png"

# Countries blocked from registration (ISO 3166‑1 alpha‑2)
PROHIBITED_COUNTRIES = ["KP", "IR", "SY", "CU", "SD"]

# ── Internationalisation ──────────────────────
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# ── Static files ──────────────────────────────
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
WHITENOISE_AUTOREFRESH = True

# ── Media ──
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DATA_UPLOAD_MAX_MEMORY_SIZE = 1_048_576
FILE_UPLOAD_MAX_MEMORY_SIZE = 1_048_576

# Rated games (played outside tournaments) a player needs before joining a tournament.
TOURNAMENT_MIN_RATED_GAMES = int(os.environ.get("TOURNAMENT_MIN_RATED_GAMES", "30"))

# ── Guests (instant guests only) ───────────────────────────────
GUEST_TTL_DAYS = int(os.environ.get("GUEST_TTL_DAYS", "3"))
# Celery queue for guest tasks. Same queue by default; to isolate guest work start a
# second worker with "-Q celery,guest" (or "-Q guest") and set GUEST_CELERY_QUEUE=guest.
GUEST_CELERY_QUEUE = os.environ.get("GUEST_CELERY_QUEUE", "celery")
# Header carrying the real client IP when behind a trusted proxy ("X-Forwarded-For"
# for nginx only, "CF-Connecting-IP" for Cloudflare). Unset = use REMOTE_ADDR.
TRUSTED_PROXY_HEADER = os.environ.get("TRUSTED_PROXY_HEADER", "")

# ── Instant guest play (no sign-up; Israelis / Israelis Hold'em only) ──────
INSTANT_RATE_CREATE_PER_IP = os.environ.get("INSTANT_RATE_CREATE_PER_IP", "30/h")
# Maximum number of instant guest accounts; the start endpoint refuses new ones above it.
INSTANT_MAX_ACTIVE = int(os.environ.get("INSTANT_MAX_ACTIVE", "500"))
# Concurrent ShiRi games for instant guests (registered users are not counted or limited).
INSTANT_SHIRI_MAX_CONCURRENT = int(os.environ.get("INSTANT_SHIRI_MAX_CONCURRENT", "2"))

# ── WhiteNoise (static files in production) ───
try:
    import whitenoise  # noqa: F401
    STORAGES = {
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }
except ImportError:
    pass

# ── Production security hardening ──────────────
if not DEBUG:
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "True").lower() in ("true", "1")

# ── Logging ────────────────────────────────────
_LOG_DIR = Path(os.environ.get("DJANGO_LOG_DIR", BASE_DIR / "logs"))
_LOG_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "colored": {
            "format": "\n\033[96m[%(asctime)s]\033[0m \033[1m%(levelname)s\033[0m \033[93m%(name)s\033[0m -> %(message)s",
            "datefmt": "%H:%M:%S",
        },
        "plain": {
            "format": "[%(asctime)s] %(levelname)s %(name)s -> %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "colored" if DEBUG else "plain",
        },
        "file": {
            "class": "agladiator.log_handlers.SafeRotatingFileHandler",
            "filename": str(_LOG_DIR / "django.log"),
            "maxBytes": 10 * 1024 * 1024,  # 10 MB
            "backupCount": 5,
            "formatter": "plain",
        },
    },
    "root": {
        "handlers": ["console", "file"],
        "level": "WARNING",
    },
    "loggers": {
        "apps": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.games": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.users": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "apps.games.bot_runner": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "apps.games.consumers": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ── Celery configuration ──────────────────────
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"

# Celery Beat — periodic task schedule
# Run with:  celery -A agladiator beat -l info
from celery.schedules import crontab

CELERY_BEAT_SCHEDULE = {
    "schedule-tournaments-weekly": {
        "task": "apps.tournaments.tasks.schedule_weekly_tournaments",
        "schedule": 604_800.0,  # every 7 days (seconds)
        # For crontab use:
        # "schedule": crontab(day_of_week="monday", hour=0, minute=0),
    },
    "check-stale-tournaments": {
        "task": "apps.tournaments.tasks.check_stale_tournaments",
        "schedule": 300.0,  # every 5 minutes
    },
    "expire-stale-prize-claims": {
        "task": "apps.tournaments.tasks.expire_stale_prize_claims",
        "schedule": 86_400.0,  # daily
    },
    # Instant-guest clean-up: it only ever touches guest accounts.
    "purge-expired-guests": {
        "task": "apps.users.tasks.purge_expired_guests_task",
        "schedule": 3600.0,  # hourly
        "options": {"queue": GUEST_CELERY_QUEUE},
    },
}


# No-code Skills: games users can see. All four passed the match report and have a board and replay.
# Remove a name from this list to switch that game off everywhere (builder, arena, My fighters, fights).
SKILLS_ENABLED_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]
