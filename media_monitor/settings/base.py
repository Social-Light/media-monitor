"""
media_monitor/settings/base.py
────────────────────────────────
Shared settings for all environments.

Environment-specific files (development, production, testing) import this
module AFTER loading their env source (os.environ / .env file), so all
env() calls here resolve correctly at import time.
"""
import environ
from pathlib import Path
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.celery import CeleryIntegration

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, []),
    SENTRY_DSN=(str, ""),
    MEDIA_MONITOR_WEBHOOK_SECRET=(str, ""),
    ARTICLE_EXTRACTOR_URL=(str, "http://extractor:8001"),
    ARTICLE_EXTRACTOR_SHARED_SECRET=(str, ""),
    PLATFORM_BASE_URL=(str, "http://web:8000"),
    PRINT_COVER_WEBHOOK_SECRET=(str, ""),
    PRINT_COVER_MAX_IMAGE_MB=(int, 15),
)

# ── Core ──────────────────────────────────────────────────────────────────────
SECRET_KEY    = env("SECRET_KEY", default="django-insecure-local-dev-key-change-me")
DEBUG         = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")

# ── Sentry ────────────────────────────────────────────────────────────────────
_SENTRY_DSN = env("SENTRY_DSN")
if _SENTRY_DSN:
    sentry_sdk.init(
        dsn=_SENTRY_DSN,
        integrations=[DjangoIntegration(), CeleryIntegration()],
        traces_sample_rate=0.2,
        send_default_pii=False,
    )

# ── Apps ──────────────────────────────────────────────────────────────────────
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS: list[str] = [
    "django_celery_beat",
    "django_celery_results",
    "rest_framework",
    "anymail",
]

PROJECT_APPS: list[str] = [
    "core",
    "discovery",
    "fetcher",
    "api",
    "dashboard",
    "alerts",
    "matching",
    "platform_sync",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + PROJECT_APPS

# ── Middleware ────────────────────────────────────────────────────────────────
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "media_monitor.urls"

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
            ],
        },
    },
]

WSGI_APPLICATION = "media_monitor.wsgi.application"

# ── Database ──────────────────────────────────────────────────────────────────
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
    )
}

# ── Platform integration ────────────────────────────────────────────────────────
# False → standalone: platform_sync models are managed locally in the default DB.
# True  → integrated: platform_sync models are unmanaged and routed to the shared
#         'platform' database (configured in settings/production.py).
PLATFORM_INTEGRATED = env.bool("PLATFORM_INTEGRATED", default=False)
DATABASE_ROUTERS = ["platform_sync.routers.PlatformRouter"]

# ── Password validation ───────────────────────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ── Internationalisation ──────────────────────────────────────────────────────
LANGUAGE_CODE = "en-us"
TIME_ZONE     = "UTC"
USE_I18N      = True
USE_TZ        = True

# ── Static files ──────────────────────────────────────────────────────────────
STATIC_URL  = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ── Logging ───────────────────────────────────────────────────────────────────
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "[{levelname}] {asctime} {name}: {message}",
            "style": "{",
        },
        "simple": {
            "format": "[{levelname}] {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

# ── Crawler ───────────────────────────────────────────────────────────────────
CRAWLER = {
    "REQUEST_TIMEOUT":    env.int("CRAWLER_TIMEOUT",     default=15),
    "USER_AGENT":         env("CRAWLER_USER_AGENT",      default="MediaMonitorBot/1.0 (+https://yoursite.com/bot)"),
    "MAX_LINKS_PER_PAGE": env.int("MAX_LINKS_PER_PAGE",  default=50),
    "POLITENESS_DELAY":   env.float("POLITENESS_DELAY",  default=1.0),
    "BING_API_KEY":       env("BING_API_KEY",            default=""),
    "GOOGLE_NEWS_API_KEY":env("GOOGLE_NEWS_API_KEY",     default=""),
    "GOOGLE_CSE_ID":      env("GOOGLE_CSE_ID",           default=""),
    "SERPER_API_KEY":     env("SERPER_API_KEY",          default=""),
    "TAVILY_API_KEY":     env("TAVILY_API_KEY",          default=""),

    # ── Apify (social media monitoring) ─────────────────────────────────────
    # One API token; one Actor per platform. Actor IDs are env-overridable
    # because the marketplace's "best" scraper for each platform changes over
    # time — swapping an actor must never need a code change. Per-seed
    # meta["actor_input"] can override the request body for fine tuning.
    "APIFY_API_TOKEN":    env("APIFY_API_TOKEN",         default=""),
    "APIFY_MAX_ITEMS":    env.int("APIFY_MAX_ITEMS",     default=50),
    "APIFY_TIMEOUT":      env.int("APIFY_TIMEOUT",       default=120),
    # AVE (Advertising Value Equivalent) for social posts. The platform's own
    # social data uses ave = reach * 0.35 (reach = follower/audience count),
    # consistent across X/Facebook/Instagram/LinkedIn — so we mirror that rate.
    # Override via AVE_RATE if the platform changes it.
    "AVE_RATE":           env.float("AVE_RATE",          default=0.35),
    "APIFY_ACTORS": {
        "x":         env("APIFY_ACTOR_X",         default="apidojo/tweet-scraper"),
        "facebook":  env("APIFY_ACTOR_FACEBOOK",  default="apify/facebook-posts-scraper"),
        "instagram": env("APIFY_ACTOR_INSTAGRAM", default="apify/instagram-scraper"),
        "linkedin":  env("APIFY_ACTOR_LINKEDIN",  default="apimaestro/linkedin-posts-search-scraper-no-cookies"),
    },

    # ── Facebook Graph API (official, non-Apify path) ───────────────────────
    # Direct-to-Meta alternative to the Apify "facebook" actor above — see
    # discovery/services/facebook_graph.py's module docstring for the access-
    # tier distinction (Pages you administer vs. third-party Pages, which
    # need Meta App Review). One shared long-lived Page/User token by default;
    # a seed can override per-page via meta["access_token"].
    "FACEBOOK_ACCESS_TOKEN":  env("FACEBOOK_ACCESS_TOKEN",  default=""),
    "FACEBOOK_GRAPH_VERSION": env("FACEBOOK_GRAPH_VERSION", default="v21.0"),
}

# ── Elasticsearch ─────────────────────────────────────────────────────────────
ELASTICSEARCH = {
    "HOSTS":   [env("ELASTICSEARCH_URL",      default="http://localhost:9200")],
    "INDEX":   env("ELASTICSEARCH_INDEX",     default="articles"),
    "TIMEOUT": env.int("ELASTICSEARCH_TIMEOUT", default=10),
}

# ── Celery ────────────────────────────────────────────────────────────────────
CELERY_BROKER_URL           = env("REDIS_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND       = "django-db"
CELERY_ACCEPT_CONTENT       = ["json"]
CELERY_TASK_SERIALIZER      = "json"
CELERY_RESULT_SERIALIZER    = "json"
CELERY_TIMEZONE             = "UTC"
CELERY_BEAT_SCHEDULER       = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TASK_TRACK_STARTED   = True
CELERY_TASK_TIME_LIMIT      = 300
CELERY_TASK_SOFT_TIME_LIMIT = 240

# ── Email ─────────────────────────────────────────────────────────────────────
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="alerts@mediamonitor.local")
# Backend is env-driven. Defaults to console (dev/tests). In production set:
#   EMAIL_BACKEND=anymail.backends.resend.EmailBackend   (Resend via Anymail, preferred)
# An SMTP fallback (django.core.mail.backends.smtp.EmailBackend) is also supported
# via the EMAIL_HOST_* settings below.
EMAIL_BACKEND      = env(
    "EMAIL_BACKEND",
    default="django.core.mail.backends.console.EmailBackend",
)

# Anymail — Resend ESP. Used when EMAIL_BACKEND is the Anymail Resend backend.
ANYMAIL = {
    "RESEND_API_KEY": env("RESEND_API_KEY", default=""),
}

# SMTP fallback config — used only when EMAIL_BACKEND is the SMTP backend.
# Harmless defaults for the console/Anymail backends and tests.
EMAIL_HOST          = env("EMAIL_HOST",          default="")
EMAIL_PORT          = env.int("EMAIL_PORT",      default=587)
EMAIL_HOST_USER     = env("EMAIL_HOST_USER",     default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS       = env.bool("EMAIL_USE_TLS",  default=True)

# ── Integration ───────────────────────────────────────────────────────────────
MEDIA_MONITOR_WEBHOOK_SECRET = env("MEDIA_MONITOR_WEBHOOK_SECRET")

# Print-cover pipeline (fetcher/print_cover.py): OCRs a newspaper's front-page
# cover image via article-extractor, then bridges the result into the
# platform's PrintArticle via a dedicated webhook. Two distinct secrets — one
# per hop — deliberately not reusing MEDIA_MONITOR_WEBHOOK_SECRET, which
# already authenticates a different, unrelated integration (this service's own
# *outbound* per-Alert webhook calls in alerts/notifications.py).
ARTICLE_EXTRACTOR_URL           = env("ARTICLE_EXTRACTOR_URL")
ARTICLE_EXTRACTOR_SHARED_SECRET = env("ARTICLE_EXTRACTOR_SHARED_SECRET")
PLATFORM_BASE_URL               = env("PLATFORM_BASE_URL")
PRINT_COVER_WEBHOOK_SECRET      = env("PRINT_COVER_WEBHOOK_SECRET")
PRINT_COVER_MAX_IMAGE_MB        = env.int("PRINT_COVER_MAX_IMAGE_MB")

# ── Django REST Framework ─────────────────────────────────────────────────────
REST_FRAMEWORK = {
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
}
