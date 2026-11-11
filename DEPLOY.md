# Deployment Guide

Server deployment notes for the media_monitor crawler. The Docker/compose files
live on the server (not in this repo); everything else needed for a clean clone
is committed here.

## Architecture — what must run

The app is **not** a single process. A working deployment needs:

| Process            | Command                                                                 | Notes |
|--------------------|-------------------------------------------------------------------------|-------|
| Web (WSGI)         | `gunicorn media_monitor.wsgi:application --bind 0.0.0.0:8000`            | Serves dashboard + API. |
| Celery worker      | `celery -A media_monitor worker -l info`                                | Does the actual discovery + fetching + parsing. |
| Celery beat        | `celery -A media_monitor beat -l info --scheduler django_celery_beat.schedulers:DatabaseScheduler` | Triggers periodic discovery. |
| PostgreSQL (crawler) | managed service or container                                          | Crawler's own data. Set `DATABASE_URL`. |
| PostgreSQL (platform) | the shared platform database                                         | Only when `PLATFORM_INTEGRATED=True`. Set `PLATFORM_DB_URL`. See "Platform integration". |
| Redis              | managed service or container                                            | Celery broker — set `REDIS_URL`. |
| Elasticsearch      | optional                                                                | Search/indexing degrade gracefully if absent. |

The web server alone crawls **nothing** — the worker and beat are mandatory for
the pipeline to do anything.

## First-time setup on the server

```bash
git clone <repo-url> media-monitor
cd media-monitor

# 1. Environment
cp .env.example .env
# …edit .env: real SECRET_KEY, ALLOWED_HOSTS, DATABASE_URL, REDIS_URL, etc.
# For platform integration also set PLATFORM_INTEGRATED=True and PLATFORM_DB_URL
# (production.py forces PLATFORM_INTEGRATED=True). See "Platform integration" below.

# 2. Dependencies (inside your venv / image)
pip install -r requirements.txt

# 3. One-time asset downloads (also handled by entrypoint.sh)
python -c "import nltk; nltk.download('vader_lexicon')"
python -m playwright install chromium          # needed if any seed uses Playwright
#   rendering (use_playwright=True), OR any social seed uses provider="x_scraper"
#   (Playwright also needs OS libs: `python -m playwright install-deps`)

# 4. Database + scheduler + static
export DJANGO_SETTINGS_MODULE=media_monitor.settings.production
python manage.py migrate
python manage.py setup_beat
python manage.py collectstatic --noinput

# 5. Admin user (for /admin and dashboard access)
python manage.py createsuperuser
```

`entrypoint.sh` automates steps 3–4 and is meant to be wired into the Dockerfile
`ENTRYPOINT`. See the header comment in that file.

## Settings modules

Selected via `DJANGO_SETTINGS_MODULE`:

- `media_monitor.settings.production` — **use this in production.** Forces
  `DEBUG=False`, requires `SECRET_KEY`, enables HTTPS/HSTS. Requires TLS in front.
- `media_monitor.settings.development` — local only.
- `media_monitor.settings.testing` — CI / `manage.py test`.

`wsgi.py` / `asgi.py` default to production; `manage.py` defaults to development.

## Platform integration

The crawler can push parsed coverage into the external media-monitoring platform
(the `socialmonitor` project). This is controlled by `PLATFORM_INTEGRATED`:

- **Dev/CI (`PLATFORM_INTEGRATED=False`)** — the `platform_sync` models are
  `managed=True` and live in the crawler's own DB. `migrate` builds local
  `monitor_*` tables; no second database is needed.
- **Production (`PLATFORM_INTEGRATED=True`, forced by production.py)** — the
  `platform_sync` models are `managed=False` and are routed to a **second
  database** (`PLATFORM_DB_URL`) that is the *shared platform PostgreSQL*. The
  crawler reads `Organization`/`Keyword`/`Competitor` and writes
  `OnlineArticle`/`CompetitorArticle` there.

Critical operational rules for production:

1. **The crawler never migrates the platform DB.** Its router refuses to migrate
   `platform_sync` anywhere and keeps crawler/built-in tables out of the platform
   DB. `python manage.py migrate` only touches the crawler's `default` DB — run
   it exactly as in standalone mode.
2. **The `monitor_*` tables must already exist** in the shared DB (created by the
   platform's own migrations) before you enable integration, or writes will fail.
3. **Organisations, keywords and competitors are owned by the platform.** Any
   such records created in local dev SQLite are dev-only and do NOT transfer; in
   production the bridge matches against whatever the platform DB contains.
4. The bridge is wrapped in try/except in `parse_page()`, so a platform outage
   degrades gracefully — parsing continues, coverage is simply not pushed.

Verify routing on the server without writing anything:

```bash
python manage.py shell -c "from django.db import router; from platform_sync.models import OnlineArticle; print(router.db_for_write(OnlineArticle), OnlineArticle._meta.managed)"
# expect: platform False
```

## Loading seeds

The crawler does nothing until `SeedSource` rows exist. Add them via the Django
admin, the REST API (`POST /api/seeds/`), or `python manage.py crawl_seeds`.

## X scraper session (self-hosted, non-Apify X monitoring)

A SOCIAL seed with `meta.provider="x_scraper"` (see
`discovery/services/x_scraper.py`'s module docstring) scrapes x.com directly
with a real, logged-in browser session instead of paying for the Apify actor.
Before enabling one:

- **This is against X's Terms of Service.** X actively detects automated
  sessions; the account behind it can be rate-limited or permanently banned.
  Use an account you're comfortable losing, not a primary/personal one.
- **Nobody upstream maintains this.** Unlike the Apify actor, the DOM
  selectors this scrapes will silently break whenever X changes its
  frontend — that's on this codebase to notice and fix, not a vendor.
- Capture a session once (interactively, from somewhere with a display —
  X forwarding, VNC, or a desktop shell into the container):
  ```bash
  docker exec -it crawler_web python manage.py x_scraper_login
  ```
  A visible Chromium window opens; log in by hand (including any
  verification challenge), press Enter in the terminal once you're on your
  timeline, and it saves the session to `X_SCRAPER_STORAGE_STATE`.
  No display on the server (the normal case)? Use
  `scripts/x_scraper_login_local.py` instead — same flow, zero project
  dependencies, run on your own machine:
  ```bash
  pip install playwright && playwright install chromium
  python scripts/x_scraper_login_local.py
  ```
  then copy the resulting JSON to the server's `X_SCRAPER_STORAGE_STATE`
  path (`scp`, or drag it into VS Code's Explorer if connected over
  Remote-SSH) and delete your local copy.
- Verify it: `python manage.py test_x_scraper --terms "<keyword>" --max 5`.
- Re-run the login command whenever the session expires, gets logged out
  elsewhere, or the account gets challenged.
- Treat the saved storage_state file as a credential — outside the repo,
  never committed, restricted permissions.
- **Set `X_SCRAPER_ALERT_EMAIL`** so you find out when the session dies
  instead of it silently discovering nothing. Every run that comes back
  with zero tweets checks whether the session actually looks logged-out/
  challenged/suspended (vs. a genuinely empty search) before emailing —
  see `x_scraper.py`'s "Session-health alerting" docstring section — and is
  throttled to one email per reason every `X_SCRAPER_ALERT_COOLDOWN_HOURS`
  (default 6h) so a still-broken session doesn't spam you every crawl.
- Lower the ban/detection surface by keeping this seed's usage modest:
  a generous `crawl_interval` (daily, like the existing Apify X seed),
  `keyword_categories: ["brand"]` only (fewer searches per run), and not
  running other automated tooling through the same account concurrently.

## LinkedIn Crawlee scraper (self-hosted, non-Apify LinkedIn monitoring — PROTOTYPE)

A SOCIAL seed with `meta.provider="crawlee"` (see
`discovery/services/crawlee_linkedin.py`'s module docstring) scrapes
linkedin.com directly via Crawlee's PlaywrightCrawler instead of paying for
the Apify actor. Same session model as the X scraper above, and the same
warnings apply, more so:

- **This is against LinkedIn's Terms of Service**, and LinkedIn is generally
  regarded as *more* aggressive than X about detecting and restricting
  automated sessions. Use an account you're comfortable losing.
- **Nobody upstream maintains this**, and unlike the X scraper's selectors
  (reasonably stable `data-testid` attributes), this module's DOM selectors
  are UNVERIFIED against a real session as of this writing — LinkedIn has no
  equivalent stable-attribute convention. Expect to correct them after your
  first real login.
- Verified directly (no session): LinkedIn's content search and a company
  page's posts tab both redirect straight to `/login` for an anonymous
  browser — there is no cookie-free path, despite what the Apify actor this
  replaces is named.
- Capture a session once, from somewhere with a display:
  ```bash
  docker exec -it crawler_web python manage.py linkedin_crawlee_login
  ```
  No display on the server (the normal case)? Use
  `scripts/linkedin_crawlee_login_local.py` on your own machine instead —
  same flow, zero project dependencies:
  ```bash
  pip install playwright && playwright install chromium
  python scripts/linkedin_crawlee_login_local.py
  ```
  then copy the resulting JSON to the server's `LINKEDIN_CRAWLEE_STORAGE_STATE`
  path and delete your local copy.
- Verify it: `python manage.py test_linkedin_crawlee --terms "<keyword>" --max 5`.
  If it returns 0 posts against a real (non-empty) session, the DOM selectors
  in `crawlee_linkedin.py` need correcting against LinkedIn's actual current
  markup — that's expected first-pass work, not a sign the approach doesn't work.
- Treat the saved storage_state file as a credential — outside the repo,
  never committed, restricted permissions.
- No session-health alerting has been ported from the X scraper yet (see
  `crawlee_linkedin.py`'s "What's unverified" docstring section) — worth
  doing once the selectors are confirmed working against a real session.

## Known gaps to address before exposing publicly

- **No authentication** on the dashboard or the write API endpoints
  (`POST/PUT/DELETE /api/seeds/`, `/api/extraction-rules/`). Anyone who can reach
  the host can edit seeds. Put it behind auth or a private network until this is
  added.
- **HTTPS is required** by production settings (`SECURE_SSL_REDIRECT=True`) —
  terminate TLS at a reverse proxy / load balancer.

## Manual operation (without beat)

```bash
python manage.py crawl_seeds --all     # run discovery once
python manage.py fetch_pending         # fetch pending URLs once
python manage.py index_articles --reset  # rebuild the Elasticsearch index
```
