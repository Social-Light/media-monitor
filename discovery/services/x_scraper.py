"""
discovery/services/x_scraper.py
────────────────────────────────
Discover X (Twitter) mentions by driving a real, logged-in browser session
against x.com directly — no Apify, no official X API.

Why this exists alongside discovery/services/apify.py's "x" platform:
That path pays Apify to run apidojo/tweet-scraper on our behalf. This module
does the same job in-house: headless Chromium (Playwright, already a project
dependency — see fetcher/playwright_fetcher.py) navigates X's own search UI,
scrolls, and reads the rendered tweets straight out of the DOM.

Two things make this different from every other discovery adapter, and worth
being explicit about:

  1. ToS / account-ban risk. Automated access to x.com is against X's Terms
     of Service, and X actively detects and challenges automated sessions.
     The account behind X_SCRAPER_STORAGE_STATE can be rate-limited or
     permanently banned. This module deliberately does NOT add fingerprint
     spoofing, CAPTCHA-solving, or IP rotation to fight that detection —
     it just drives one real session at a normal, paced pace. Use it with
     that tradeoff in mind (see DEPLOY.md's "X scraper session" section).

  2. Markup fragility. Unlike an Apify actor — someone else's job to fix
     when X changes its frontend — the DOM selectors below (_TWEET_SELECTOR
     et al.) are this codebase's problem to maintain. They're centralised
     as module constants for exactly that reason: a markup change should be
     a one-place fix.

Session model — deliberately NOT scripted:
  The login step (credentials, plus whatever verification challenge X
  throws) is the single riskiest thing to automate — it's exactly what
  trips bot detection. So nothing here ever sees a username or password.
  Instead:

    1. `python manage.py x_scraper_login` opens a real, visible browser.
    2. A human logs in normally (solves any challenge themselves).
    3. The command saves the resulting Playwright storage_state (cookies)
       to X_SCRAPER_STORAGE_STATE.

  Everything in this module runs headless against that saved session file.
  Treat the file like any other credential — outside the repo, never
  committed — and expect to re-run the login command whenever the session
  expires, gets logged out, or the account gets challenged/banned.

Session-health alerting:
  A dead session (logged out, challenged, suspended) fails silently forever
  otherwise — every scheduled run just logs a warning nobody reads. So when
  a search comes back with zero tweets, _diagnose_session() checks whether
  the page actually looks logged-in (URL, challenge/suspension text, the
  logged-in app shell) before assuming it's just an empty result. If it
  looks broken, one throttled email goes to
  settings.CRAWLER["X_SCRAPER_ALERT_EMAIL"] (blank = disabled) via the same
  send_mail()/DEFAULT_FROM_EMAIL path alerts/notifications.py uses — see
  _maybe_send_alert()'s docstring for the throttle mechanism.

fetch_mentions() returns the same normalised social-post shape every other
discovery adapter returns (see discovery/services/apify.py's module
docstring) — it drops into fetcher/social_ingest.py unchanged.

Never raises — a missing/unreadable session file, a navigation failure, or
any Playwright error is logged and yields whatever was collected before the
failure (possibly []), exactly like the other discovery adapters.
"""
import json
import logging
import os
import random
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from urllib.parse import quote, urljoin

from dateutil import parser as date_parser
from django.conf import settings
from django.core.mail import send_mail
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

SEARCH_URL_TEMPLATE = "https://x.com/search?q={query}&src=typed_query&f=live"

# DOM selectors — best-effort against X's current markup. data-testid
# attributes tend to be the most stable part of it, but there is no
# guarantee; see this module's docstring re: who maintains this when X
# changes its frontend (nobody upstream — us).
_TWEET_SELECTOR   = 'article[data-testid="tweet"]'
_TEXT_SELECTOR    = 'div[data-testid="tweetText"]'
_NAME_SELECTOR    = 'div[data-testid="User-Name"]'
_TIME_SELECTOR    = "time"
_REPLY_SELECTOR   = 'button[data-testid="reply"]'
_RETWEET_SELECTOR = 'button[data-testid="retweet"]'
_LIKE_SELECTOR    = 'button[data-testid="like"]'

# Session-health signals — checked only when a search comes back with zero
# tweets, to tell "session is broken" apart from "this search legitimately
# has no recent posts" before alerting anyone.
_LOGIN_URL_MARKERS = ("/login", "/i/flow/login", "/account/access")
_CHALLENGE_TEXT_MARKERS = (
    "verify your identity", "confirm your identity", "unusual login activity",
    "account has been locked", "account is temporarily restricted",
    "we've detected unusual activity", "your account is suspended",
)
# Present on every real, logged-in page view once authenticated — checking
# for this (rather than enumerating every possible challenge wording) is the
# general-purpose "something is wrong" signal.
_LOGGED_IN_SHELL_SELECTOR = (
    '[data-testid="AppTabBar_Home_Link"], [data-testid="SideNav_AccountSwitcher_Button"]'
)

_COUNT_RE = re.compile(r"^([\d,.]+)\s*([KkMmBb]?)$")
_COUNT_MULTIPLIERS = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def _parse_count(text: str) -> int:
    """
    Parse one of X's abbreviated engagement counts: "1,204" -> 1204,
    "1.2K" -> 1200, "3M" -> 3000000. Returns 0 for empty/unrecognised text —
    X omits the element entirely for a zero count, and a markup change that
    breaks the selector should degrade to "unknown" (0), not crash the run.
    """
    text = (text or "").strip()
    if not text:
        return 0
    match = _COUNT_RE.match(text)
    if not match:
        return 0
    number, suffix = match.groups()
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return 0
    return int(value * _COUNT_MULTIPLIERS.get(suffix.lower(), 1))


def _parse_date(raw):
    if not raw:
        return None
    try:
        return date_parser.parse(str(raw))
    except (ValueError, OverflowError, TypeError):
        return None


def _diagnose_session(page) -> str | None:
    """
    Best-effort read on *why* a search rendered zero tweets: a genuinely
    empty result should return None (say nothing, alert nobody); a session
    that looks logged-out, challenged, or suspended should return a short
    reason string so the caller can raise it. Never raises — a diagnosis
    failure is itself inconclusive, not an error.
    """
    try:
        url = page.url or ""
        if any(marker in url for marker in _LOGIN_URL_MARKERS):
            return "logged_out"

        body_text = (page.inner_text("body") or "").lower()
        if any(marker in body_text for marker in _CHALLENGE_TEXT_MARKERS):
            return "challenged"

        if not page.query_selector(_LOGGED_IN_SHELL_SELECTOR):
            return "logged_out"
    except Exception as exc:
        logger.debug("X scraper: session diagnosis failed: %s", exc)
    return None


def _alert_state_path(storage_state: str) -> str:
    """Where per-reason 'last alerted at' timestamps are persisted for throttling."""
    return settings.CRAWLER.get("X_SCRAPER_ALERT_STATE_FILE") or f"{storage_state}.alerts.json"


def _maybe_send_alert(reason: str, detail: str, storage_state: str) -> None:
    """
    Email settings.CRAWLER["X_SCRAPER_ALERT_EMAIL"] that the session looks
    broken. No-op if that setting is blank (alerting is opt-in).

    Throttled to at most one email per `reason` every
    X_SCRAPER_ALERT_COOLDOWN_HOURS, tracked in a small JSON file next to the
    session file — a broken session stays broken until someone re-runs
    `x_scraper_login`, so without throttling every scheduled run would
    re-send the same email. Never raises — alerting must never itself break
    a scraper run.
    """
    to_email = settings.CRAWLER.get("X_SCRAPER_ALERT_EMAIL", "")
    if not to_email:
        return

    try:
        state_path = _alert_state_path(storage_state)
        cooldown = timedelta(hours=settings.CRAWLER.get("X_SCRAPER_ALERT_COOLDOWN_HOURS", 6))
        now = datetime.now(dt_timezone.utc)

        state = {}
        if os.path.isfile(state_path):
            with open(state_path) as f:
                state = json.load(f) or {}

        last_sent_raw = state.get(reason)
        if last_sent_raw and (now - date_parser.parse(last_sent_raw)) < cooldown:
            logger.debug("X scraper: suppressing repeat '%s' alert (cooldown active)", reason)
            return

        send_mail(
            subject=f"[media-monitor] X scraper session {reason.replace('_', ' ')}",
            message=(
                f"The self-hosted X scraper (discovery/services/x_scraper.py) thinks "
                f"its logged-in session is {reason.replace('_', ' ')}.\n\n"
                f"Detail: {detail}\n\n"
                f"Next step — re-capture a session:\n"
                f"  docker exec -it crawler_web python manage.py x_scraper_login\n\n"
                f"This alert is throttled to once every "
                f"{settings.CRAWLER.get('X_SCRAPER_ALERT_COOLDOWN_HOURS', 6)}h per reason."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to_email],
            fail_silently=False,
        )

        state[reason] = now.isoformat()
        with open(state_path, "w") as f:
            json.dump(state, f)

        logger.info("X scraper: sent '%s' session alert to %s", reason, to_email)
    except Exception as exc:
        logger.warning("X scraper: failed to send session alert (%s): %s", reason, exc)


def _extract_tweet_fields(article) -> dict | None:
    """
    Pull the raw fields Playwright can read off one tweet <article> element
    handle. Returns None on any extraction error (a stale/detached element
    after a scroll, or markup that doesn't match — one bad tweet must not
    abort the run) or if the article has no discoverable permalink.
    """
    try:
        time_el = article.query_selector(_TIME_SELECTOR)
        if not time_el:
            return None

        href = time_el.evaluate(
            "el => { const a = el.closest('a'); return a ? a.getAttribute('href') : ''; }"
        )
        if not href:
            return None
        url = urljoin("https://x.com", href)

        # The permalink path (/<username>/status/<id>) is the sturdiest
        # source for the author's handle — the visible "@handle" text shifts
        # around depending on quote-tweet/reply layout, but the URL doesn't.
        handle = href.strip("/").split("/status/")[0].split("/")[-1]

        text_el = article.query_selector(_TEXT_SELECTOR)
        text = text_el.inner_text().strip() if text_el else ""

        name_el = article.query_selector(_NAME_SELECTOR)
        name_text = name_el.inner_text() if name_el else ""
        author = name_text.splitlines()[0].strip() if name_text else handle

        def _count_text(selector):
            el = article.query_selector(selector)
            return el.inner_text().strip() if el else ""

        return {
            "url":           url,
            "author":        author,
            "handle":        handle,
            "text":          text,
            "published_raw": time_el.get_attribute("datetime") or "",
            "replies_raw":   _count_text(_REPLY_SELECTOR),
            "retweets_raw":  _count_text(_RETWEET_SELECTOR),
            "likes_raw":     _count_text(_LIKE_SELECTOR),
        }
    except Exception as exc:
        logger.debug("X scraper: failed to extract one tweet: %s", exc)
        return None


def _normalise(raw: dict) -> dict | None:
    """Map one raw extracted-tweet dict onto our standard social dict."""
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
        who = author or (f"@{handle}" if handle else "Unknown")
        title = f"{who} on X"

    return {
        "url":           url,
        "platform":      "x",
        "author":        author,
        "author_handle": handle,
        "text":          text,
        "title":         title,
        "snippet":       text,
        "published_at":  _parse_date(raw.get("published_raw")),
        # Not visible from a search-results card without a separate profile
        # visit — left at 0, same "best effort" as an Apify actor that omits it.
        "followers":     0,
        "engagement": {
            "likes":    _parse_count(raw.get("likes_raw", "")),
            "shares":   _parse_count(raw.get("retweets_raw", "")),
            "comments": _parse_count(raw.get("replies_raw", "")),
        },
        "source_type":   "social",
    }


def _run_search(url: str, storage_state: str, max_items: int, max_scrolls: int,
                 scroll_pause_ms: int, nav_timeout_ms: int) -> list[dict]:
    """
    Drive the actual browser session: load `url` with the saved login
    session, scroll up to `max_scrolls` times collecting tweets as they
    render, and return up to `max_items` raw extracted-tweet dicts.

    Never raises — any Playwright/browser failure is logged and this
    returns whatever was collected before the failure (possibly []).
    """
    posts_by_url: dict[str, dict] = {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(storage_state=storage_state)
                page = context.new_page()
                page.goto(url, timeout=nav_timeout_ms, wait_until="domcontentloaded")
                try:
                    page.wait_for_selector(_TWEET_SELECTOR, timeout=nav_timeout_ms)
                except PlaywrightTimeoutError:
                    # Zero tweets rendered — could be a session problem or just a
                    # genuinely empty result. Only the former is worth alerting on.
                    reason = _diagnose_session(page)
                    if reason:
                        logger.warning(
                            "No tweets rendered for %s — session looks %s", url, reason,
                        )
                        _maybe_send_alert(reason, f"search url: {url}", storage_state)
                    else:
                        logger.warning(
                            "No tweets rendered within %dms for %s — session looks fine, "
                            "so this is most likely a genuinely empty result (or a markup "
                            "change — see this module's docstring)", nav_timeout_ms, url,
                        )
                    return []

                # Collect once per load, then scroll and collect again, up to
                # max_scrolls times — bounds worst-case runtime to roughly
                # max_scrolls * scroll_pause_ms regardless of how X paginates.
                for i in range(max_scrolls + 1):
                    for article in page.query_selector_all(_TWEET_SELECTOR):
                        raw = _extract_tweet_fields(article)
                        if raw:
                            posts_by_url.setdefault(raw["url"], raw)

                    if len(posts_by_url) >= max_items or i == max_scrolls:
                        break

                    page.mouse.wheel(0, 2000)
                    # Jittered (±30%) rather than a fixed interval — a perfectly
                    # regular cadence is itself a bot signal; this stays within
                    # the same politeness budget without looking scripted.
                    page.wait_for_timeout(int(scroll_pause_ms * random.uniform(0.7, 1.3)))
            finally:
                browser.close()
    except Exception as exc:
        logger.warning("X scraper browser session failed for %s: %s", url, exc)

    return list(posts_by_url.values())[:max_items]


def fetch_mentions(terms, *, max_items: int | None = None,
                    storage_state: str | None = None) -> list[dict]:
    """
    Fetch recent X posts mentioning `terms` via a self-hosted, logged-in
    browser session (see this module's docstring for the ToS/session tradeoffs).

    Args:
        terms:         Keyword string or list of keyword strings to search for.
        max_items:     Cap on posts to fetch. Defaults to settings
                        CRAWLER["X_SCRAPER_MAX_ITEMS"].
        storage_state: Path to a Playwright storage_state JSON file (captured
                        via `manage.py x_scraper_login`). Defaults to settings
                        CRAWLER["X_SCRAPER_STORAGE_STATE"].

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
        logger.warning("No search terms for X scraper discovery — skipping")
        return []

    storage_state = storage_state or settings.CRAWLER.get("X_SCRAPER_STORAGE_STATE", "")
    if not storage_state:
        logger.warning("X_SCRAPER_STORAGE_STATE not configured — skipping X scraper discovery")
        return []
    if not os.path.isfile(storage_state):
        logger.warning("X scraper storage_state file not found: %s — skipping", storage_state)
        return []

    max_items       = max_items or settings.CRAWLER.get("X_SCRAPER_MAX_ITEMS", 50)
    max_scrolls     = settings.CRAWLER.get("X_SCRAPER_MAX_SCROLLS", 10)
    scroll_pause_ms = settings.CRAWLER.get("X_SCRAPER_SCROLL_PAUSE_MS", 1500)
    nav_timeout_ms  = settings.CRAWLER.get("X_SCRAPER_NAV_TIMEOUT_MS", 30000)

    query = " ".join(terms)
    url = SEARCH_URL_TEMPLATE.format(query=quote(query))
    logger.info("X scraper search: query=%r max=%d url=%s", query, max_items, url)

    raw_posts = _run_search(url, storage_state, max_items, max_scrolls,
                             scroll_pause_ms, nav_timeout_ms)

    results = []
    for raw in raw_posts:
        post = _normalise(raw)
        if post:
            results.append(post)

    logger.info("X scraper returned %d usable post(s) for %s", len(results), terms)
    return results
