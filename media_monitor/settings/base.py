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
    # Second Tavily account's key — search_tavily() falls back to this when a
    # request on the primary key fails (in practice: HTTP 432, "exceeds your
    # plan's set usage limit" once the primary's monthly/trial credits run
    # out). Optional; leave blank to run on just the primary key.
    "TAVILY_API_KEY_2":   env("TAVILY_API_KEY_2",        default=""),
    # Self-hosted metasearch — no API key, just a reachable instance URL.
    # See discovery/services/search_api.py's module docstring.
    "SEARXNG_URL":        env("SEARXNG_URL",             default=""),
    # Groq (hosted Llama) — powers the search query-planner (discovery/services/
    # query_planner.py) and the geo-context search-query planner
    # (discovery/services/geo_context_planner.py) — both reuse this same key.
    "GROQ_API_KEY":       env("GROQ_API_KEY",            default=""),
    # Optional fallback keys for fetcher/relevancy_ai.py's acronym-only
    # disambiguation check ONLY (see that module's _groq_api_keys()) — the
    # query planners above still use GROQ_API_KEY alone. Added after the
    # 2026-09-18 incident where a single key's model-specific 200k-tokens/day
    # cap (shared across every caller of that model on this key) got
    # exhausted by routine query-planning traffic before a bulk ingest even
    # started, so every acronym check failed for the rest of the day with no
    # fallback. Blank/unset entries are skipped; leave all unset to run on
    # just the primary key.
    "GROQ_API_KEY_2":     env("GROQ_API_KEY_2",          default=""),
    "GROQ_API_KEY_3":     env("GROQ_API_KEY_3",          default=""),

    # ── Apify (social media monitoring) ─────────────────────────────────────
    # One shared API token by default; one Actor per platform. Actor IDs are
    # env-overridable because the marketplace's "best" scraper for each
    # platform changes over time — swapping an actor must never need a code
    # change. Per-seed meta["actor_input"] can override the request body for
    # fine tuning, and meta["apify_token"] can override the token itself.
    "APIFY_API_TOKEN":    env("APIFY_API_TOKEN",         default=""),
    "APIFY_MAX_ITEMS":    env.int("APIFY_MAX_ITEMS",     default=50),
    "APIFY_TIMEOUT":      env.int("APIFY_TIMEOUT",       default=120),
    # Per-platform token overrides — lets separate Apify accounts (e.g. two
    # free-tier accounts, each with their own monthly usage credit) run
    # different platforms so one platform's volume never eats another's
    # quota. Any platform left blank here falls back to the shared
    # APIFY_API_TOKEN above; fetch_mentions() does the actual fallback.
    "APIFY_TOKENS": {
        "x":         env("APIFY_API_TOKEN_X",         default=""),
        "facebook":  env("APIFY_API_TOKEN_FACEBOOK",  default=""),
        "instagram": env("APIFY_API_TOKEN_INSTAGRAM", default=""),
        "linkedin":  env("APIFY_API_TOKEN_LINKEDIN",  default=""),
    },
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
        # No "facebook_group" entry — Facebook Groups are reached free, with
        # no Apify Actor, via either discovery/services/crawlee_facebook_group.py
        # (provider="crawlee", see FACEBOOK_CRAWLEE_* below) or Tavily search
        # (SEARCH_API provider="tavily", see run_discovery's docstring).
    },
    # Optional per-platform Apify Task overrides — if an Actor above was saved
    # as a Task in the Apify console (with its own configured input: proxy,
    # cookies, custom fields, etc.), point the platform at the Task's id/name
    # here instead of running the bare Actor. fetch_mentions() then runs the
    # Task endpoint, which merges our dynamic search terms/limits into the
    # Task's saved input rather than replacing it outright — see
    # discovery/services/apify.py's _run_task() docstring. Takes priority over
    # APIFY_ACTORS for that platform when both are set; leave blank to run
    # the Actor directly (the default).
    "APIFY_TASKS": {
        "x":         env("APIFY_TASK_X",         default=""),
        "facebook":  env("APIFY_TASK_FACEBOOK",  default=""),
        "instagram": env("APIFY_TASK_INSTAGRAM", default=""),
        "linkedin":  env("APIFY_TASK_LINKEDIN",  default=""),
    },

    # ── X scraper (self-hosted, non-Apify path) ─────────────────────────────
    # Direct-to-x.com alternative to the Apify "x" actor above — see
    # discovery/services/x_scraper.py's module docstring for the ToS/session
    # tradeoffs. X_SCRAPER_STORAGE_STATE is a Playwright storage_state JSON
    # file (login cookies), captured via `manage.py x_scraper_login` — treat
    # it as a credential, never commit it.
    "X_SCRAPER_STORAGE_STATE":   env("X_SCRAPER_STORAGE_STATE",    default=""),
    "X_SCRAPER_MAX_ITEMS":       env.int("X_SCRAPER_MAX_ITEMS",       default=50),
    "X_SCRAPER_MAX_SCROLLS":     env.int("X_SCRAPER_MAX_SCROLLS",     default=10),
    "X_SCRAPER_SCROLL_PAUSE_MS": env.int("X_SCRAPER_SCROLL_PAUSE_MS", default=1500),
    "X_SCRAPER_NAV_TIMEOUT_MS":  env.int("X_SCRAPER_NAV_TIMEOUT_MS",  default=30000),
    # Session-health alerting (see x_scraper.py's "Session-health alerting"
    # docstring section). Blank email = disabled (opt-in, like every other
    # credential-gated feature in this dict).
    "X_SCRAPER_ALERT_EMAIL":          env("X_SCRAPER_ALERT_EMAIL",          default=""),
    "X_SCRAPER_ALERT_COOLDOWN_HOURS": env.int("X_SCRAPER_ALERT_COOLDOWN_HOURS", default=6),
    # Where throttle state is persisted. Blank = default to
    # "<X_SCRAPER_STORAGE_STATE>.alerts.json".
    "X_SCRAPER_ALERT_STATE_FILE":     env("X_SCRAPER_ALERT_STATE_FILE",     default=""),

    # ── LinkedIn Crawlee scraper (self-hosted, non-Apify path) — PROTOTYPE ──
    # Direct-to-linkedin.com alternative to the Apify "linkedin" actor above,
    # built on Crawlee instead of raw Playwright — see discovery/services/
    # crawlee_linkedin.py's module docstring for the ToS/session tradeoffs
    # AND what's still unverified (DOM selectors) before relying on this.
    # LINKEDIN_CRAWLEE_STORAGE_STATE is a Playwright storage_state JSON file
    # (login cookies), captured via `manage.py linkedin_crawlee_login` — treat
    # it as a credential, never commit it.
    "LINKEDIN_CRAWLEE_STORAGE_STATE":  env("LINKEDIN_CRAWLEE_STORAGE_STATE",  default=""),
    "LINKEDIN_CRAWLEE_MAX_ITEMS":      env.int("LINKEDIN_CRAWLEE_MAX_ITEMS",  default=20),
    "LINKEDIN_CRAWLEE_NAV_TIMEOUT_MS": env.int("LINKEDIN_CRAWLEE_NAV_TIMEOUT_MS", default=30000),

    # ── Facebook Group Crawlee scraper (self-hosted, free, no Apify) — PROTOTYPE ──
    # Replaces the old Apify "facebook_group" Actor pair (facebook-groups-
    # scraper + facebook-comments-scraper) with a self-hosted Crawlee/
    # Playwright session, same build as crawlee_linkedin.py above — see
    # discovery/services/crawlee_facebook_group.py's module docstring for the
    # ToS/session tradeoffs (Facebook is more aggressive than LinkedIn about
    # detecting automation — read that before enabling) AND what's still
    # unverified (DOM selectors) before relying on this.
    # FACEBOOK_CRAWLEE_STORAGE_STATE is a Playwright storage_state JSON file
    # (login cookies), captured via `manage.py facebook_crawlee_login` — treat
    # it as a credential, never commit it.
    "FACEBOOK_CRAWLEE_STORAGE_STATE":       env("FACEBOOK_CRAWLEE_STORAGE_STATE", default=""),
    "FACEBOOK_CRAWLEE_MAX_ITEMS":           env.int("FACEBOOK_CRAWLEE_MAX_ITEMS", default=20),
    "FACEBOOK_CRAWLEE_COMMENTS_MAX_ITEMS":  env.int("FACEBOOK_CRAWLEE_COMMENTS_MAX_ITEMS", default=50),
    "FACEBOOK_CRAWLEE_NAV_TIMEOUT_MS":      env.int("FACEBOOK_CRAWLEE_NAV_TIMEOUT_MS", default=30000),
    "FACEBOOK_CRAWLEE_SCROLL_PAUSE_MS":     env.int("FACEBOOK_CRAWLEE_SCROLL_PAUSE_MS", default=1500),
    "FACEBOOK_CRAWLEE_MAX_SCROLLS":         env.int("FACEBOOK_CRAWLEE_MAX_SCROLLS", default=8),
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
