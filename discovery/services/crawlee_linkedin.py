"""
discovery/services/crawlee_linkedin.py
────────────────────────────────────────
PROTOTYPE — self-hosted LinkedIn post discovery via Crawlee's PlaywrightCrawler,
evaluated as a potential replacement for discovery/services/apify.py's
"linkedin" platform (the apimaestro/linkedin-posts-search-scraper-no-cookies
Actor). See that module's docstring for the Apify-side cost/behaviour this is
being compared against.

Status as of this prototype: the plumbing (Crawlee integration, session
handling, normalisation, Django/Celery wiring) is real and has been run
against a live browser in this environment. The DOM selectors below have NOT
been validated against a real logged-in LinkedIn session — see "What's
unverified" below. Treat this as a working skeleton to point at LinkedIn with
a real session and iterate on, not a proven scraper yet.

Why this needs a login session at all (unlike this codebase's own
"apimaestro ... no-cookies" name for the Apify actor might suggest): verified
directly in this environment — an anonymous Playwright session hitting both
LinkedIn's content search (/search/results/content/) and a company page's
posts tab (/company/<slug>/posts/) gets redirected straight to
/uas/login|/login/ every time. Whatever "no cookies" means for that Actor,
it isn't "works without any LinkedIn account" for a plain unauthenticated
browser — so this prototype uses the exact same login-session model as
discovery/services/x_scraper.py:

  1. `python manage.py linkedin_crawlee_login` opens a real, visible browser.
  2. A human logs in normally (solves any checkpoint/verification themselves).
  3. The command saves the resulting Playwright storage_state to
     LINKEDIN_CRAWLEE_STORAGE_STATE.

Everything in this module then runs headless against that saved session.
Same credential-handling rule as x_scraper.py: nothing here ever sees a
username or password, treat the saved session file like a password, and
expect to redo the login whenever LinkedIn logs the session out or challenges
it.

ToS note (same posture as x_scraper.py, extended to a second platform):
automated scraping of LinkedIn is against its Terms of Service. LinkedIn
is generally regarded as more aggressive about detecting and restricting
automated sessions than X — use a disposable/non-primary account, expect
restrictions, and treat this as higher risk, not lower, than the X scraper.

What's unverified (the real risk in adopting this over Apify):
  - _POST_SELECTOR / _TEXT_SELECTOR / _AUTHOR_SELECTOR / _TIME_SELECTOR below
    are written from general knowledge of LinkedIn's feed markup, not from
    inspecting a real logged-in session (this environment has no LinkedIn
    account to log in with). LinkedIn's feed DOM uses long, frequently-
    reshuffled generated class names, so these are a first guess, not a
    known-good baseline the way x_scraper.py's data-testid selectors were
    (X's testid attributes are comparatively stable; LinkedIn has no
    equivalent convention). Expect to open a logged-in session, inspect the
    actual DOM, and correct these before trusting any output.
  - No session-health diagnosis (x_scraper.py's _diagnose_session /
    _maybe_send_alert) has been ported yet — worth doing once the selectors
    are confirmed working, not before.
  - Crawlee's own anti-detection features (fingerprint generation, session
    pooling) are NOT wired up in this prototype — it drives one plain
    session, same posture as x_scraper.py, to keep the comparison
    apples-to-apples. Enabling them is one of the things worth evaluating
    once this is confirmed to work at all.

fetch_mentions() returns the same normalised social-post shape every other
discovery adapter returns (see discovery/services/apify.py's module
docstring) — it drops into fetcher/social_ingest.py unchanged.
"""
import asyncio
import logging
import os
import tempfile
from datetime import timedelta
from urllib.parse import quote

from dateutil import parser as date_parser
from django.conf import settings

logger = logging.getLogger(__name__)

SEARCH_URL_TEMPLATE = "https://www.linkedin.com/search/results/content/?keywords={query}"

# DOM selectors — UNVERIFIED, see this module's docstring. Centralised here,
# same reasoning as x_scraper.py: a markup fix should be a one-place edit.
_POST_SELECTOR   = "div.feed-shared-update-v2"
_TEXT_SELECTOR   = ".update-components-text"
_AUTHOR_SELECTOR = ".update-components-actor__name"
_HANDLE_SELECTOR = ".update-components-actor__meta a"
_TIME_SELECTOR   = ".update-components-actor__sub-description"


def _parse_date(raw):
    if not raw:
        return None
    try:
        return date_parser.parse(str(raw), fuzzy=True)
    except (ValueError, OverflowError, TypeError):
        return None


async def _extract_post_fields(page, element) -> dict | None:
    """
    Pull raw fields off one post element handle. Returns None on any
    extraction error or a post with no discoverable permalink — one bad
    post must not abort the run. See docstring: selectors are unverified.
    """
    try:
        urn = await element.get_attribute("data-urn")
        if not urn:
            return None
        # LinkedIn activity URNs (urn:li:activity:<id>) map onto a stable
        # permalink; this is the sturdiest URL source, same reasoning as
        # x_scraper.py preferring the permalink href over visible text.
        activity_id = urn.split(":")[-1]
        url = f"https://www.linkedin.com/feed/update/{urn}/"

        async def _text(selector):
            el = await element.query_selector(selector)
            return (await el.inner_text()).strip() if el else ""

        return {
            "url":           url,
            "activity_id":   activity_id,
            "text":          await _text(_TEXT_SELECTOR),
            "author":        await _text(_AUTHOR_SELECTOR),
            "handle":        await _text(_HANDLE_SELECTOR),
            "published_raw": await _text(_TIME_SELECTOR),
        }
    except Exception as exc:
        logger.debug("LinkedIn Crawlee scraper: failed to extract one post: %s", exc)
        return None


def _normalise(raw: dict) -> dict | None:
    """Map one raw extracted-post dict onto our standard social dict."""
    url  = raw.get("url", "")
    text = raw.get("text", "")
    if not url:
        return None

    author = raw.get("author") or ""
    handle = raw.get("handle") or ""
    if text:
        first_line = text.splitlines()[0].strip()
        title = first_line[:200] or text[:200]
    else:
        title = f"{author or handle or 'Unknown'} on LinkedIn"

    return {
        "url":           url,
        "platform":      "linkedin",
        "author":        author,
        "author_handle": handle,
        "text":          text,
        "title":         title,
        "snippet":       text,
        "published_at":  _parse_date(raw.get("published_raw")),
        # Not visible from a feed card without a separate profile visit —
        # left at 0, same "best effort" convention as x_scraper.py/apify.py.
        "followers":     0,
        "engagement":    {"likes": 0, "shares": 0, "comments": 0},
        "source_type":   "social",
    }


async def _run_search_async(url: str, storage_state: str, max_items: int,
                             nav_timeout_ms: int) -> list[dict]:
    """
    Drive one Crawlee PlaywrightCrawler run against `url` with the saved
    login session, collect up to `max_items` posts, and return the raw
    extracted dicts. Never raises — any Crawlee/browser failure is logged
    and this returns whatever was collected before the failure (possibly []).

    Each call gets its own isolated CRAWLEE_STORAGE_DIR (a fresh temp
    directory) so concurrent/sequential calls never share or accumulate
    request-queue or dataset state across searches.
    """
    from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext

    storage_dir = tempfile.mkdtemp(prefix="crawlee_linkedin_")
    old_storage_dir = os.environ.get("CRAWLEE_STORAGE_DIR")
    os.environ["CRAWLEE_STORAGE_DIR"] = storage_dir

    posts: list[dict] = []
    try:
        crawler = PlaywrightCrawler(
            headless=True,
            max_requests_per_crawl=1,
            # A login-wall/selector-miss isn't a transient failure — retrying
            # just re-runs into the same wall 4x by default, costing minutes
            # (verified: a single failed request took 3m43s before this was
            # set). The handler already treats "no posts rendered" as a
            # result (logs and returns), not an exception, so Crawlee's own
            # retry loop is only ever hit by a genuine navigation error.
            max_request_retries=0,
            # +15s buffer over the inner page.wait_for_selector() timeout
            # below — verified live that equal timeouts race, and Crawlee's
            # own outer timeout sometimes wins, producing a generic "Request
            # handler timed out" error instead of the clean diagnostic this
            # handler logs when ITS wait_for_selector times out first.
            request_handler_timeout=timedelta(seconds=max(30, nav_timeout_ms // 1000) + 15),
            # --no-sandbox is required to launch Chromium as root, which is
            # how this project's containers run (verified in this environment
            # — Crawlee's launch fails with a zygote/sandbox error without it).
            browser_launch_options={"args": ["--no-sandbox"]},
            # use_incognito_pages=True is NOT optional: verified live that
            # Crawlee silently IGNORES browser_new_context_options (including
            # storage_state) without it — logs one easy-to-miss WARNING and
            # otherwise proceeds as a normal logged-out session. Without this
            # flag the login session would never actually apply, and every
            # search would silently hit the login wall.
            use_incognito_pages=True,
            browser_new_context_options={"storage_state": storage_state},
        )

        @crawler.router.default_handler
        async def handler(context: PlaywrightCrawlingContext) -> None:
            page = context.page
            try:
                await page.wait_for_selector(_POST_SELECTOR, timeout=nav_timeout_ms)
            except Exception:
                logger.warning(
                    "LinkedIn Crawlee scraper: no posts rendered within %dms for %s — "
                    "either a genuinely empty result, a login/checkpoint wall (session "
                    "expired?), or the selectors in this module's docstring need fixing.",
                    nav_timeout_ms, context.request.url,
                )
                return

            elements = await page.query_selector_all(_POST_SELECTOR)
            for element in elements[:max_items]:
                raw = await _extract_post_fields(page, element)
                if raw:
                    await context.push_data(raw)

        await crawler.run([url])
        data = await crawler.get_data()
        posts = list(data.items)[:max_items]
    except Exception as exc:
        logger.warning("LinkedIn Crawlee scraper session failed for %s: %s", url, exc)
    finally:
        if old_storage_dir is not None:
            os.environ["CRAWLEE_STORAGE_DIR"] = old_storage_dir
        else:
            os.environ.pop("CRAWLEE_STORAGE_DIR", None)

    return posts


def fetch_mentions(terms, *, max_items: int | None = None,
                    storage_state: str | None = None) -> list[dict]:
    """
    Fetch recent LinkedIn posts mentioning `terms` via a self-hosted,
    logged-in Crawlee/Playwright session (see this module's docstring for
    the ToS/session tradeoffs and what's unverified).

    Args:
        terms:         Keyword string or list of keyword strings to search for.
        max_items:     Cap on posts to fetch. Defaults to settings
                        CRAWLER["LINKEDIN_CRAWLEE_MAX_ITEMS"].
        storage_state: Path to a Playwright storage_state JSON file (captured
                        via `manage.py linkedin_crawlee_login`). Defaults to
                        settings CRAWLER["LINKEDIN_CRAWLEE_STORAGE_STATE"].

    Returns:
        List of normalised social post dicts (same shape as
        discovery.services.apify.fetch_mentions). Empty list if no session
        file is configured/found, there are no search terms, or the browser
        session fails outright.
    """
    if isinstance(terms, str):
        terms = [terms]
    terms = [t.strip() for t in (terms or []) if t and t.strip()]
    if not terms:
        logger.warning("No search terms for LinkedIn Crawlee discovery — skipping")
        return []

    storage_state = storage_state or settings.CRAWLER.get("LINKEDIN_CRAWLEE_STORAGE_STATE", "")
    if not storage_state:
        logger.warning(
            "LINKEDIN_CRAWLEE_STORAGE_STATE not configured — skipping LinkedIn Crawlee discovery"
        )
        return []
    if not os.path.isfile(storage_state):
        logger.warning("LinkedIn Crawlee storage_state file not found: %s — skipping", storage_state)
        return []

    max_items      = max_items or settings.CRAWLER.get("LINKEDIN_CRAWLEE_MAX_ITEMS", 20)
    nav_timeout_ms = settings.CRAWLER.get("LINKEDIN_CRAWLEE_NAV_TIMEOUT_MS", 30000)

    query = " ".join(terms)
    url = SEARCH_URL_TEMPLATE.format(query=quote(query))
    logger.info("LinkedIn Crawlee search: query=%r max=%d url=%s", query, max_items, url)

    raw_posts = asyncio.run(_run_search_async(url, storage_state, max_items, nav_timeout_ms))

    results = []
    for raw in raw_posts:
        post = _normalise(raw)
        if post:
            results.append(post)

    logger.info("LinkedIn Crawlee scraper returned %d usable post(s) for %s", len(results), terms)
    return results
