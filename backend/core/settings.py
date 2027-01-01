"""
Django settings for core project.
"""

from datetime import datetime, time, timedelta
from pathlib import Path

import environ
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
)
# Read backend/.env when running outside Docker. Inside Docker, env vars
# are already injected via docker-compose's env_file, so this is a no-op.
environ.Env.read_env(BASE_DIR / ".env")


# ---------- Core ----------

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env("DJANGO_DEBUG")
ALLOWED_HOSTS = [h.strip() for h in env("DJANGO_ALLOWED_HOSTS", default="").split(",") if h.strip()]

CORS_ALLOWED_ORIGINS = [
    o.strip() for o in env("DJANGO_CORS_ALLOWED_ORIGINS", default="").split(",") if o.strip()
]

# Where the website lives (used to forward Zerodha's login redirect to it).
FRONTEND_URL = env("FRONTEND_URL", default="http://localhost:5173").rstrip("/")

# Production hardening (DEBUG off = behind the HTTPS proxy in deploy/).
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = env.bool("DJANGO_SECURE_COOKIES", default=True)
    CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
    SECURE_CONTENT_TYPE_NOSNIFF = True

CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in env("DJANGO_CSRF_TRUSTED_ORIGINS", default="").split(",") if o.strip()
]


# ---------- Apps ----------

INSTALLED_APPS = [
    # Daphne must come first so it overrides the runserver command with ASGI.
    "daphne",

    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Third-party
    "channels",
    "corsheaders",
    "rest_framework",
    "knox",

    # Local
    "accounts",
    "copytrading",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"
ASGI_APPLICATION = "core.asgi.application"


# ---------- Database ----------

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("POSTGRES_DB"),
        "USER": env("POSTGRES_USER"),
        "PASSWORD": env("POSTGRES_PASSWORD"),
        "HOST": env("POSTGRES_HOST", default="db"),
        "PORT": env("POSTGRES_PORT", default="5432"),
    }
}


# ---------- Auth ----------

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ---------- DRF + Knox ----------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "knox.auth.TokenAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    # Slow down password guessing on the login endpoint.
    "DEFAULT_THROTTLE_RATES": {"login": env("LOGIN_RATE_LIMIT", default="10/min")},
    # Reverse proxies in front of Django (1 behind deploy/'s Caddy), so the
    # throttle sees the real client IP from X-Forwarded-For.
    "NUM_PROXIES": env.int("NUM_PROXIES", default=0),
}

REST_KNOX = {
    "TOKEN_TTL": timedelta(hours=10),
    "AUTO_REFRESH": True,
    "TOKEN_LIMIT_PER_USER": 10,
}


# ---------- Redis / Channels / Celery ----------

REDIS_URL = env("REDIS_URL", default="redis://redis:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    },
}

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [REDIS_URL]},
    },
}

CELERY_BROKER_URL = env("CELERY_BROKER_URL", default=REDIS_URL)
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default=REDIS_URL)
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
# Nothing reads task results; don't store one every 2 seconds.
CELERY_TASK_IGNORE_RESULT = True
# Zerodha operates in IST; schedule/market-hour logic should assume this.
CELERY_TIMEZONE = env("CELERY_TIMEZONE", default="Asia/Kolkata")
CELERY_ENABLE_UTC = True

# When trading ends (IST, HH:MM). F&O moved to 15:45 on 7 December 2026.
COPYTRADING_EQUITY_CLOSE = time.fromisoformat(env("COPYTRADING_EQUITY_CLOSE", default="15:30"))
COPYTRADING_FNO_CLOSE = time.fromisoformat(env("COPYTRADING_FNO_CLOSE", default="15:45"))
# The copy engine stops 5 minutes after the F&O close (see market.py).
_day_end = datetime.combine(datetime.min, COPYTRADING_FNO_CLOSE) + timedelta(minutes=6)

CELERY_BEAT_SCHEDULE = {
    # Poll master accounts for new completed orders to copy.
    "poll-master-orders": {
        "task": "copytrading.tasks.poll_master_orders",
        "schedule": 2.0,
        # Drop passes the worker couldn't start in time instead of piling up.
        "options": {"expires": 4},
    },
    # 2-second position reconciliation between master and copy accounts.
    "reconcile-positions-2s": {
        "task": "copytrading.tasks.reconcile_positions",
        "schedule": 2.0,
        "options": {"expires": 4},
    },
    # Refresh F&O lot sizes each weekday morning (IST, see CELERY_TIMEZONE).
    # Also runs right after the master logs in to Zerodha.
    # Email a reminder if any account still needs today's Zerodha login.
    "login-reminder": {
        "task": "copytrading.tasks.login_reminder",
        "schedule": crontab(hour=8, minute=45, day_of_week="mon-fri"),
    },
    "sync-instruments-daily": {
        "task": "copytrading.tasks.sync_instruments",
        "schedule": crontab(hour=9, minute=0, day_of_week="mon-fri"),
    },
    # Once the engine has stopped: report any order it couldn't finish checking.
    "end-of-day-check": {
        "task": "copytrading.tasks.end_of_day_check",
        "schedule": crontab(hour=_day_end.hour, minute=_day_end.minute, day_of_week="mon-fri"),
    },
}


# ---------- Copy trading ----------

# Bypass the IST market-hours guard (for testing the loop off-hours).
COPYTRADING_FORCE_MARKET_OPEN = env.bool("COPYTRADING_FORCE_MARKET_OPEN", default=False)
# Re-send an email for the same unresolved alert at most once per this many
# seconds (the 2s loop would otherwise spam).
COPYTRADING_ALERT_EMAIL_COOLDOWN = env.int(
    "COPYTRADING_ALERT_EMAIL_COOLDOWN", default=900
)

# The copy mode (off / dry run / live) and alert recipients are set from the
# web UI Settings page (stored in the AppSettings table), not here.

# Dead-man's switch: the copy engine pings this URL about once a minute while
# it is running (e.g. a free healthchecks.io check). If the pings stop - worker
# or scheduler crashed, server down - that service alerts you. Blank = off.
HEARTBEAT_URL = env("HEARTBEAT_URL", default="")
# /api/health/ reports the engine as down if it hasn't run for this long.
ENGINE_STALE_SECONDS = env.int("ENGINE_STALE_SECONDS", default=60)

# Key for encrypting broker API secrets / access tokens in the database.
# Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# If unset, a key is derived from DJANGO_SECRET_KEY.
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")
# Max retries for a copy order on transient (network/5xx) failures.
COPYTRADING_COPY_MAX_RETRIES = env.int("COPYTRADING_COPY_MAX_RETRIES", default=3)
# Zerodha rejects MARKET / SL-M orders sent by API without "market protection"
# (how far from the last price they may fill). -1 = Zerodha's automatic limit;
# or a percentage above 0, up to 100.
COPYTRADING_MARKET_PROTECTION = env.float("COPYTRADING_MARKET_PROTECTION", default=-1)
if COPYTRADING_MARKET_PROTECTION.is_integer():
    COPYTRADING_MARKET_PROTECTION = int(COPYTRADING_MARKET_PROTECTION)
# A copy order still waiting to be placed after this many seconds (e.g. the
# worker crashed) is queued again. It is never placed twice.
COPYTRADING_REQUEUE_SECONDS = env.int("COPYTRADING_REQUEUE_SECONDS", default=45)
# Once the master's order has filled, how long a copy order may keep waiting
# at its own price before the rest is cancelled and filled at MARKET.
COPYTRADING_FILL_GRACE_SECONDS = env.int("COPYTRADING_FILL_GRACE_SECONDS", default=15)


# ---------- Email (alerts) ----------

# Defaults to console output in dev; set EMAIL_BACKEND/SMTP vars for real sends.
EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    default="django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="copytrading@localhost")


# ---------- I18N ----------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True


# ---------- Static ----------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
