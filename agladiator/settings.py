# ──────────────────────────────────────────────
# agladiator/settings.py — Artificial Gladiator
# ──────────────────────────────────────────────
import os
import sys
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
    "apps.users.middleware.ModelIntegrityMiddleware",
    "apps.tournaments.middleware.DisqualificationInterceptMiddleware",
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
                "apps.users.context_processors.guest_mode",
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

# ── User model storage ────────────────────────
# Per-user cached model storage (populated on verification, cleaned on logout).
# Default is a system path on Linux; on Windows, fall back to a project-local
# directory so paths resolve correctly during development.
_DEFAULT_USER_MODELS = "/var/lib/agladiator/user_models"
_DEFAULT_SHARED_MODELS = "/var/lib/agladiator/shared_models"
if sys.platform == "win32":
    _DEFAULT_USER_MODELS = str(BASE_DIR / "user_models")
    _DEFAULT_SHARED_MODELS = str(BASE_DIR / "shared_models")
USER_MODELS_BASE_DIR = Path(os.environ.get("AGL_USER_MODELS_DIR", _DEFAULT_USER_MODELS))
SHARED_MODELS_BASE_DIR = Path(os.environ.get("AGL_SHARED_MODELS_DIR", _DEFAULT_SHARED_MODELS))

# Live session models root — per-user live folders used while the user is logged in.
# These folders are created at login and removed at logout. Override with
# the LIVE_MODELS_ROOT environment variable if desired.
_DEFAULT_LIVE_ROOT = str(USER_MODELS_BASE_DIR / "live")
LIVE_MODELS_ROOT = Path(os.environ.get("LIVE_MODELS_ROOT", _DEFAULT_LIVE_ROOT))

# Persistent model cache root used by download/verify routines. If
# `MODEL_CACHE_ROOT` is set in the environment it will be used; otherwise
# fall back to `USER_MODELS_BASE_DIR` for compatibility.
MODEL_CACHE_ROOT = Path(os.environ.get("MODEL_CACHE_ROOT", str(USER_MODELS_BASE_DIR)))

# Ensure Hugging Face cache environment variables point into the model cache
# so HF libraries (huggingface_hub, transformers) use the same local cache
# directory. These can be overridden in the environment if needed.
HF_HOME = os.environ.get("HF_HOME", str(MODEL_CACHE_ROOT / "hf_home"))
HF_HUB_CACHE = os.environ.get("HF_HUB_CACHE", str(MODEL_CACHE_ROOT / "hf_hub_cache"))
os.environ.setdefault("HF_HOME", HF_HOME)
os.environ.setdefault("HF_HUB_CACHE", HF_HUB_CACHE)

# Cache freshness TTL (days) used when deciding whether to re-download
# models. Set via env var `USER_MODELS_CACHE_DAYS`.
USER_MODELS_CACHE_DAYS = int(os.environ.get("USER_MODELS_CACHE_DAYS", "7"))

# Allow per-move downloads? Default False to avoid network traffic during moves.
ALLOW_PER_MOVE_DOWNLOADS = os.environ.get("ALLOW_PER_MOVE_DOWNLOADS", "False").lower() in ("true", "1", "yes")

# Python binary used for local (non-Docker) sandbox fallback.
SANDBOX_PYTHON_BIN = os.environ.get("SANDBOX_PYTHON_BIN", sys.executable)
# Enable safe local process fallback when Docker is unavailable.
# Default False: inference is Docker-sandbox-only. Docker being unreachable
# raises SandboxUnavailableError instead of silently degrading to a
# less-isolated local process.
SANDBOX_ENABLE_LOCAL_FALLBACK = os.environ.get("SANDBOX_ENABLE_LOCAL_FALLBACK", "False").lower() in ("true", "1", "yes")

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

# ── Media / AI uploads ────────────────────────
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Skill files (users' SKILL.md / zip uploads) are stored here, with no public URL: only the owner-only download
# view returns them. Limits live in apps/users/skill_files.py; the two sizes below must match its MAX_FILE_BYTES.
SKILL_FILES_ROOT = MEDIA_ROOT / "skill_files"
DATA_UPLOAD_MAX_MEMORY_SIZE = 1_048_576
FILE_UPLOAD_MAX_MEMORY_SIZE = 1_048_576

# Allowed upload extensions for AI bots
AI_UPLOAD_ALLOWED_EXTENSIONS = [".py", ".pth"]
AI_UPLOAD_MAX_SIZE_MB = 50

# ── Hugging Face webhook ──────────────────────
# Shared secret used to verify HMAC-SHA256 signatures on incoming
# HF webhook payloads.  Generate a strong random value for production:
#   python -c "import secrets; print(secrets.token_hex(32))"
HF_WEBHOOK_SECRET = os.environ.get("HF_WEBHOOK_SECRET", "")

# ── Hugging Face Inference Endpoints ──────────
# Platform-level HF token used to download models from private
# repos for verification.  Must have scope: read-repos
# Generate at https://huggingface.co/settings/tokens
HF_PLATFORM_TOKEN = os.environ.get("HF_PLATFORM_TOKEN", "")

# ── Docker sandbox settings ───────────────────
# Base Docker image used for sandboxed inference.
SANDBOX_DOCKER_IMAGE = os.environ.get(
    "SANDBOX_DOCKER_IMAGE", "python:3.11-slim"
)

# Timeout (seconds) for a single sandbox move request.
SANDBOX_MOVE_TIMEOUT = int(os.environ.get("SANDBOX_MOVE_TIMEOUT", "30"))

# Timeout (seconds) for the full verification pipeline
# (download + scan + sandbox test positions).
SANDBOX_VERIFY_TIMEOUT = int(os.environ.get("SANDBOX_VERIFY_TIMEOUT", "300"))

# Memory limit (MB) for each sandbox container.
SANDBOX_MEMORY_LIMIT_MB = int(os.environ.get("SANDBOX_MEMORY_LIMIT_MB", "512"))

# CPU limit (in CPUs, fractional allowed) for each sandbox container.
SANDBOX_CPU_LIMIT = float(os.environ.get("SANDBOX_CPU_LIMIT", "1.0"))

# Max number of processes/threads allowed inside a sandbox container.
SANDBOX_PIDS_LIMIT = int(os.environ.get("SANDBOX_PIDS_LIMIT", "128"))

# Rated games (played outside tournaments) a player needs before joining a tournament.
TOURNAMENT_MIN_RATED_GAMES = int(os.environ.get("TOURNAMENT_MIN_RATED_GAMES", "30"))

# A tournament game cancelled because the sandbox is unavailable is replayed; after this many
# cancelled games the match is postponed and the admins are notified.
TOURNAMENT_PLATFORM_FAULT_MAX_ATTEMPTS = int(os.environ.get("TOURNAMENT_PLATFORM_FAULT_MAX_ATTEMPTS", "3"))
TOURNAMENT_PLATFORM_FAULT_RETRY_DELAY_SECONDS = int(
    os.environ.get("TOURNAMENT_PLATFORM_FAULT_RETRY_DELAY_SECONDS", "60")
)

# ── Hugging Face OAuth / OpenID Connect ───────
# Register your app at https://huggingface.co/settings/connected-applications
# Set the redirect URI to:  https://<your-domain>/users/oauth/hf/callback/
HF_OAUTH_CLIENT_ID = os.environ.get("HF_OAUTH_CLIENT_ID", "")
HF_OAUTH_CLIENT_SECRET = os.environ.get("HF_OAUTH_CLIENT_SECRET", "")
HF_OAUTH_SCOPES = "openid profile read-repos"
HF_OAUTH_AUTHORIZE_URL = "https://huggingface.co/oauth/authorize"
HF_OAUTH_TOKEN_URL = "https://huggingface.co/oauth/token"
HF_OAUTH_USERINFO_URL = "https://huggingface.co/oauth/userinfo"

# ── Guest mode (Hugging Face sign-in, unrated practice play) ───────────────
# Everything below is inert unless GUEST_MODE_ENABLED is true. Keep it False until
# the guest paragraph in terms.html and the Termly policies have been reviewed.
def _env_bool(name, default="False"):
    return os.environ.get(name, default).lower() in ("true", "1", "yes")

GUEST_MODE_ENABLED = _env_bool("GUEST_MODE_ENABLED")
GUEST_TTL_DAYS = int(os.environ.get("GUEST_TTL_DAYS", "3"))
GUEST_SNAPSHOT_IDLE_MINUTES = int(os.environ.get("GUEST_SNAPSHOT_IDLE_MINUTES", "120"))
# Celery queue for guest tasks. Same queue by default; to isolate guest work start a
# second worker with "-Q celery,guest" (or "-Q guest") and set GUEST_CELERY_QUEUE=guest.
GUEST_CELERY_QUEUE = os.environ.get("GUEST_CELERY_QUEUE", "celery")
GUEST_OAUTH_SCOPES = "openid profile"
GUEST_MAX_ACTIVE = int(os.environ.get("GUEST_MAX_ACTIVE", "200"))
GUEST_MAX_REPO_MB = int(os.environ.get("GUEST_MAX_REPO_MB", "300"))
GUEST_MAX_REPO_FILES = int(os.environ.get("GUEST_MAX_REPO_FILES", "200"))
# Rates use the django-ratelimit "N/period" syntax.
GUEST_RATE_SIGNIN_PER_IP = os.environ.get("GUEST_RATE_SIGNIN_PER_IP", "20/h")
GUEST_RATE_SIGNIN_PER_SUB = os.environ.get("GUEST_RATE_SIGNIN_PER_SUB", "10/h")
GUEST_RATE_CONNECT_PER_USER = os.environ.get("GUEST_RATE_CONNECT_PER_USER", "12/h")
GUEST_RATE_UPGRADE_PER_USER = os.environ.get("GUEST_RATE_UPGRADE_PER_USER", "5/h")
# Header carrying the real client IP when behind a trusted proxy ("X-Forwarded-For"
# for nginx only, "CF-Connecting-IP" for Cloudflare). Unset = use REMOTE_ADDR.
TRUSTED_PROXY_HEADER = os.environ.get("TRUSTED_PROXY_HEADER", "")

# ── Instant guest play (no sign-up; Israelis / Israelis Hold'em only) ──────
INSTANT_RATE_CREATE_PER_IP = os.environ.get("INSTANT_RATE_CREATE_PER_IP", "30/h")
# Maximum number of instant guest accounts; the start endpoint refuses new ones above it.
INSTANT_MAX_ACTIVE = int(os.environ.get("INSTANT_MAX_ACTIVE", "500"))
# Concurrent ShiRi games for instant guests (registered users are not counted or limited).
INSTANT_SHIRI_MAX_CONCURRENT = int(os.environ.get("INSTANT_SHIRI_MAX_CONCURRENT", "2"))

# Guest sandbox profile (used only for guest models; registered limits are unchanged).
SANDBOX_GUEST_MEMORY_LIMIT_MB = int(os.environ.get("SANDBOX_GUEST_MEMORY_LIMIT_MB", "256"))
SANDBOX_GUEST_CPU_LIMIT = float(os.environ.get("SANDBOX_GUEST_CPU_LIMIT", "0.5"))
SANDBOX_GUEST_PIDS_LIMIT = int(os.environ.get("SANDBOX_GUEST_PIDS_LIMIT", "64"))
SANDBOX_GUEST_MOVE_TIMEOUT = int(os.environ.get("SANDBOX_GUEST_MOVE_TIMEOUT", "15"))
SANDBOX_GUEST_VERIFY_TIMEOUT = int(os.environ.get("SANDBOX_GUEST_VERIFY_TIMEOUT", "120"))
SANDBOX_GUEST_MAX_WORKERS = int(os.environ.get("SANDBOX_GUEST_MAX_WORKERS", "2"))
SANDBOX_GUEST_START_TIMEOUT = int(os.environ.get("SANDBOX_GUEST_START_TIMEOUT", "60"))
# Largest single file (MB) a guest container may write (limits /ipc and /tmp abuse).
SANDBOX_GUEST_FSIZE_MB = int(os.environ.get("SANDBOX_GUEST_FSIZE_MB", "8"))
# Optional OCI runtime for sandbox containers (e.g. "runsc" for gVisor). Unset = Docker default.
SANDBOX_DOCKER_RUNTIME = os.environ.get("SANDBOX_DOCKER_RUNTIME", "")

# Guests must never run model code outside Docker.
if GUEST_MODE_ENABLED:
    SANDBOX_ENABLE_LOCAL_FALLBACK = False

# ── AI model preloading ───────────────────────────────
# Downloaded once at startup into HF_HUB_CACHE; no per-user copies.
# Override via AGL_CHESS_PRELOAD / AGL_BREAKTHROUGH_PRELOAD env vars
# (comma-separated repo IDs, e.g. "test1978/chess-model,other/repo").
_chess_env = os.environ.get("AGL_CHESS_PRELOAD", "test1978/chess-model")
_bt_env = os.environ.get("AGL_BREAKTHROUGH_PRELOAD", "test1978/breakthrough-model")
CHESS_PRELOAD_REPOS: list[str] = [r.strip() for r in _chess_env.split(",") if r.strip()]
BREAKTHROUGH_PRELOAD_REPOS: list[str] = [r.strip() for r in _bt_env.split(",") if r.strip()]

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

# ── Security notes ─────────────────────────────
# AI files MUST be executed inside a sandboxed environment
# (e.g. Docker containers with no network, limited CPU/RAM).
# Never run uploaded Python directly in the main process.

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
        "apps.games.predict_chess": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "apps.games.predict_breakthrough": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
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
        "apps.tournaments.sha_audit": {
            "handlers": ["console", "file"],
            "level": "INFO",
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
    "gladiator-gauntlet-weekly": {
        "task": "apps.tournaments.tasks.run_gladiator_gauntlet",
        "schedule": 604_800.0,  # every 7 days
        # For precise Sunday 20:00 UTC use:
        # "schedule": crontab(day_of_week="sunday", hour=20, minute=0),
        "kwargs": {"participants": 16, "rounds": 5, "time_control": "3+1"},
    },
    # Daily integrity check REMOVED — integrity checks now run only at:
    #   • tournament registration (integrity.py: can_join_tournament)
    #   • before each round (engine.py: pre_round_sha_check)
    #   • probabilistically during rounds (tasks.py: run_probabilistic_sha_audit)
    "probabilistic-sha-audit": {
        "task": "apps.tournaments.tasks.run_probabilistic_sha_audit",
        "schedule": 30.0,  # every 30 seconds
    },
    "global-sha-audit": {
        "task": "apps.tournaments.tasks.run_global_sha_audit",
        "schedule": 30.0,  # same 30-second cadence; sharding bounds HF call rate
    },
    "registration-period-sha-audit": {
        "task": "apps.tournaments.tasks.run_registration_period_sha_audit",
        "schedule": 30,  # every 30 seconds
    },

    "cleanup-orphaned-dirs": {
        "task": "apps.users.model_lifecycle.cleanup_orphaned_dirs",
        "schedule": 1800.0,
    },
    "keep-warm-ongoing-games": {
        "task": "apps.games.tasks.keep_warm_ongoing_games",
        "schedule": 300.0,  # every 5 minutes
    },
    "expire-stale-prize-claims": {
        "task": "apps.tournaments.tasks.expire_stale_prize_claims",
        "schedule": 86_400.0,  # daily
    },
    # Guest mode clean-up. Registered and harmless while guest mode is off
    # (they only ever touch guest accounts), so a rollback keeps cleaning up.
    "purge-expired-guests": {
        "task": "apps.users.tasks.purge_expired_guests_task",
        "schedule": 3600.0,  # hourly
        "options": {"queue": GUEST_CELERY_QUEUE},
    },
    "cleanup-idle-guest-snapshots": {
        "task": "apps.users.tasks.cleanup_idle_guest_snapshots_task",
        "schedule": 600.0,  # every 10 minutes; idle window is GUEST_SNAPSHOT_IDLE_MINUTES
        "options": {"queue": GUEST_CELERY_QUEUE},
    },
}


# No-code Skills: games users can see. All four passed the match report and have a board and replay.
# Remove a name from this list to switch that game off everywhere (builder, arena, My fighters, fights).
SKILLS_ENABLED_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]
