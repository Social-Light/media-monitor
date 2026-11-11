"""
discovery/services/crawlee_facebook_group.py
──────────────────────────────────────────────
PROTOTYPE — self-hosted Facebook Group discovery via Crawlee's
PlaywrightCrawler, replacing the old Apify Actor pair (facebook-groups-
scraper for posts, facebook-comments-scraper for comments) with a free,
no-Apify-token path. Same build as discovery/services/crawlee_linkedin.py —
read that module's docstring too, the tradeoffs are the same shape.

Status as of this prototype: the plumbing (Crawlee integration, session
handling, normalisation, Django/Celery wiring) is real and has been run
against a live browser in this environment. The DOM selectors below have NOT
been validated against a real logged-in Facebook session — see "What's
unverified" below. Treat this as a working skeleton to point at a real Group
with a real session and iterate on, not a proven scraper yet.

Why this needs a login session: even public Groups routinely show a login
wall to an anonymous browser (verified pattern for Facebook generally, same
as crawlee_linkedin.py found for LinkedIn's search/company pages — this
prototype was not run against a real Group URL to re-confirm since this
environment has no Facebook account, but Facebook is at least as aggressive
about gating anonymous automated traffic as LinkedIn is). Same login-session
model as x_scraper.py / crawlee_linkedin.py:

  1. `python manage.py facebook_crawlee_login` opens a real, visible browser.
  2. A human logs in normally (solves any checkpoint/2FA themselves).
  3. The command saves the resulting Playwright storage_state to
     FACEBOOK_CRAWLEE_STORAGE_STATE.

Everything in this module then runs headless against that saved session.
Same credential-handling rule as the other scrapers: nothing here ever sees
a username or password, treat the saved session file like a password, and
expect to redo the login whenever Facebook logs the session out or
challenges it.

ToS note — read before enabling: automated scraping of Facebook is against
its Terms of Service (section 3.2.3), and Facebook is widely regarded as the
MOST aggressive of the platforms this codebase touches at detecting and
restricting automated browser sessions — more so than X, and by most
accounts more so than LinkedIn too (device/browser fingerprinting,
behavioural analysis, aggressive checkpointing). Treat this as the highest-
risk scraper in this codebase: use a disposable/non-primary account you are
prepared to lose, expect restrictions and checkpoints, and do not point this
at an account or Group membership anyone depends on.

What's unverified (the real risk in adopting this over Apify):
  - _POST_SELECTOR / _POST_LINK_SELECTOR / _TEXT_SELECTOR / _AUTHOR_SELECTOR /
    _TIME_SELECTOR / _COMMENT_SELECTOR / _COMMENT_TEXT_SELECTOR /
    _COMMENT_AUTHOR_SELECTOR below are written from general knowledge of
    Facebook's feed/comment markup (ARIA roles Facebook has used for
    accessibility — role="feed"/role="article" — are comparatively more
    stable than raw class names, the same reasoning x_scraper.py leaned on
    for data-testid, but still unverified here). Facebook's actual DOM uses
    long, frequently-reshuffled generated class names beyond those roles, and
    has changed markup more often historically than either X or LinkedIn.
    Expect to open a logged-in session against a real Group, inspect the
    actual DOM, and correct these before trusting any output.
  - No session-health diagnosis (x_scraper.py's _diagnose_session /
    _maybe_send_alert) has been ported yet.
  - Crawlee's own anti-detection features (fingerprint generation, session
    pooling) are NOT wired up in this prototype — plain session, same
    posture as crawlee_linkedin.py, to keep the comparison apples-to-apples.
  - Comment extraction additionally assumes visiting a post's own permalink
    surfaces its comment thread directly below the post in the same
    role="article" idiom — unverified; Facebook sometimes renders comments in
    a way that needs an explicit "View more comments" click to expand beyond
    the first handful, which this prototype does not attempt.

fetch_group_posts() / fetch_group_comments() both return the same normalised
social-post shape every other discovery adapter returns (see discovery/
services/apify.py's module docstring) — they drop into
fetcher/social_ingest.py unchanged. A comment dict additionally carries
is_comment=True and parent_url=<the post it was left under>, same convention
the old Apify comments path used.
"""
import asyncio
import logging
import os
import random
import tempfile

from dateutil import parser as date_parser
from django.conf import settings

logger = logging.getLogger(__name__)

# DOM selectors — UNVERIFIED, see this module's docstring. Centralised here,
# same reasoning as x_scraper.py/crawlee_linkedin.py: a markup fix should be
# a one-place edit.
_POST_SELECTOR        = "div[role='feed'] div[role='article']"
_POST_LINK_SELECTOR   = "a[href*='/posts/'], a[href*='/permalink/']"
_TEXT_SELECTOR        = "div[data-ad-preview='message'], div[data-ad-comet-preview='message']"
_AUTHOR_SELECTOR      = "h3 a[role='link'], h4 a[role='link']"
_TIME_SELECTOR        = "a[href*='/posts/'] span, a[href*='/permalink/'] span, abbr"

_COMMENT_SELECTOR        = "div[role='article']"
_COMMENT_TEXT_SELECTOR   = "div[dir='auto']"
_COMMENT_AUTHOR_SELECTOR = "a[role='link']"


def _parse_date(raw):
    if not raw:
        return None
    try:
        return date_parser.parse(str(raw), fuzzy=True)
    except (ValueError, OverflowError, TypeError):
        return None


async def _text(element, selector) -> str:
    el = await element.query_selector(selector)
    if not el:
        return ""
    try:
        return (await el.inner_text()).strip()
    except Exception:
        return ""


async def _extract_post_fields(element) -> dict | None:
    """
    Pull raw fields off one post element handle. Returns None on any
    extraction error or a post with no discoverable permalink — one bad post
    must not abort the run. See docstring: selectors are unverified.
    """
    try:
        link_el = await element.query_selector(_POST_LINK_SELECTOR)
        if not link_el:
            return None
        url = await link_el.get_attribute("href")
        if not url:
            return None
        # Facebook permalink hrefs are frequently relative or carry tracking
        # query params after the real path — keep it simple and usable as a
        # dedup key / permalink rather than trying to canonicalise perfectly.
        if url.startswith("/"):
            url = f"https://www.facebook.com{url}"

        return {
            "url":           url,
            "text":          await _text(element, _TEXT_SELECTOR),
            "author":        await _text(element, _AUTHOR_SELECTOR),
            "published_raw": await _text(element, _TIME_SELECTOR),
        }
    except Exception as exc:
        logger.debug("Facebook Group Crawlee scraper: failed to extract one post: %s", exc)
        return None


async def _extract_comment_fields(element) -> dict | None:
    """Pull raw fields off one comment element handle. See docstring."""
    try:
        text = await _text(element, _COMMENT_TEXT_SELECTOR)
        if not text:
            return None
        return {
            "text":   text,
            "author": await _text(element, _COMMENT_AUTHOR_SELECTOR),
        }
    except Exception as exc:
        logger.debug("Facebook Group Crawlee scraper: failed to extract one comment: %s", exc)
        return None


def _normalise_post(raw: dict) -> dict | None:
    """Map one raw extracted-post dict onto our standard social dict."""
    url  = raw.get("url", "")
    text = raw.get("text", "")
    if not url:
        return None

    author = raw.get("author") or ""
    if text:
        first_line = text.splitlines()[0].strip()
        title = first_line[:200] or text[:200]
    else:
        title = f"{author or 'Unknown'} in Facebook Group"

    return {
        "url":           url,
        "platform":      "facebook_group",
        "author":        author,
        "author_handle": "",
        "text":          text,
        "title":         title,
        "snippet":       text,
        "published_at":  _parse_date(raw.get("published_raw")),
        # Not visible from a feed card — left at 0, same "best effort"
        # convention as x_scraper.py/crawlee_linkedin.py/apify.py.
        "followers":     0,
        "engagement":    {"likes": 0, "shares": 0, "comments": 0},
        "source_type":   "social",
    }


def _normalise_comment(parent_url: str, index: int, raw: dict) -> dict | None:
    """
    Map one raw extracted-comment dict onto our standard social dict, tagged
    is_comment=True / parent_url=<the post it's under> — same convention the
    old Apify comments path (discovery/services/apify.py's since-removed
    fetch_group_comments) used, so nothing downstream (fetcher/social_ingest.py,
    fetcher/bridge.py) needed to change when this replaced it.
    """
    text = raw.get("text", "")
    if not text:
        return None

    author = raw.get("author") or ""
    first_line = text.splitlines()[0].strip()
    who = author or "Unknown"
    title = f"Comment by {who}: {first_line[:180]}" if first_line else f"Comment by {who}"

    # Facebook doesn't expose a per-comment id/permalink to an anonymous DOM
    # scrape the way it does a post — synthesise a stable, unique key from the
    # parent post + position so DiscoveredURL's url_hash dedup still works
    # (ingest_social_post dedupes new posts/comments on this url).
    url = f"{parent_url}?comment_index={index}"

    return {
        "url":           url,
        "platform":      "facebook_group",
        "author":        author,
        "author_handle": "",
        "text":          text,
        "title":         title[:200],
        "snippet":       text,
        "published_at":  None,  # not reliably extractable per-comment; see docstring
        "followers":     0,
        "engagement":    {"likes": 0, "shares": 0, "comments": 0},
        "source_type":   "social",
        "is_comment":    True,
        "parent_url":    parent_url,
    }


def _isolated_storage_dir(prefix: str):
    """
    Context-manager-free helper mirroring crawlee_linkedin.py's isolation:
    each call gets its own CRAWLEE_STORAGE_DIR (a fresh temp directory) so
    concurrent/sequential calls never share or accumulate request-queue or
    dataset state. Returns (storage_dir, restore_fn).
    """
    storage_dir = tempfile.mkdtemp(prefix=prefix)
    old_storage_dir = os.environ.get("CRAWLEE_STORAGE_DIR")
    os.environ["CRAWLEE_STORAGE_DIR"] = storage_dir

    def restore():
        if old_storage_dir is not None:
            os.environ["CRAWLEE_STORAGE_DIR"] = old_storage_dir
        else:
            os.environ.pop("CRAWLEE_STORAGE_DIR", None)

    return restore


async def _run_group_posts_async(group_url: str, storage_state: str, max_items: int,
                                  nav_timeout_ms: int, max_scrolls: int,
                                  scroll_pause_ms: int) -> list[dict]:
    """
    Drive one Crawlee PlaywrightCrawler run against a Group's feed URL,
    scrolling up to `max_scrolls` times to load more posts (Facebook's feed
    is infinite-scroll, same reasoning as x_scraper.py's X search scroll
    loop), and return up to `max_items` raw extracted-post dicts. Never
    raises — any Crawlee/browser failure is logged and this returns whatever
    was collected before the failure (possibly []).
    """
    from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext

    restore = _isolated_storage_dir("crawlee_fbgroup_posts_")
    posts_by_url: dict[str, dict] = {}
    try:
        crawler = PlaywrightCrawler(
            headless=True,
            max_requests_per_crawl=1,
            request_handler_timeout_secs=max(60, nav_timeout_ms // 1000 + max_scrolls * 5),
            # --no-sandbox is required to launch Chromium as root, which is
            # how this project's containers run (verified in this environment
            # — Crawlee's launch fails with a zygote/sandbox error without it).
            browser_launch_options={"args": ["--no-sandbox"]},
            browser_new_context_options={"storage_state": storage_state},
        )

        @crawler.router.default_handler
        async def handler(context: PlaywrightCrawlingContext) -> None:
            page = context.page
            try:
                await page.wait_for_selector(_POST_SELECTOR, timeout=nav_timeout_ms)
            except Exception:
                logger.warning(
                    "Facebook Group Crawlee scraper: no posts rendered within %dms for "
                    "%s — either a genuinely empty/private group, a login wall (session "
                    "expired?), or the selectors in this module's docstring need fixing.",
                    nav_timeout_ms, context.request.url,
                )
                return

            for i in range(max_scrolls + 1):
                for element in await page.query_selector_all(_POST_SELECTOR):
                    raw = await _extract_post_fields(element)
                    if raw:
                        posts_by_url.setdefault(raw["url"], raw)

                if len(posts_by_url) >= max_items or i == max_scrolls:
                    break

                await page.mouse.wheel(0, 2000)
                # Jittered (±30%) rather than a fixed interval — a perfectly
                # regular cadence is itself a bot signal, same reasoning as
                # x_scraper.py's scroll loop.
                await page.wait_for_timeout(int(scroll_pause_ms * random.uniform(0.7, 1.3)))

        await crawler.run([group_url])
    except Exception as exc:
        logger.warning("Facebook Group Crawlee scraper session failed for %s: %s", group_url, exc)
    finally:
        restore()

    return list(posts_by_url.values())[:max_items]


async def _run_group_comments_async(post_urls: list[str], storage_state: str,
                                     max_items: int, nav_timeout_ms: int) -> list[dict]:
    """
    Drive one Crawlee PlaywrightCrawler run visiting each of `post_urls` in
    turn, extracting up to `max_items` raw comment dicts per post (comments
    are not scrolled/expanded — see docstring's "What's unverified"). Never
    raises — any Crawlee/browser failure is logged and this returns whatever
    was collected before the failure (possibly []).
    """
    from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext

    restore = _isolated_storage_dir("crawlee_fbgroup_comments_")
    comments: list[dict] = []
    try:
        crawler = PlaywrightCrawler(
            headless=True,
            max_requests_per_crawl=len(post_urls),
            request_handler_timeout_secs=max(30, nav_timeout_ms // 1000),
            browser_launch_options={"args": ["--no-sandbox"]},
            browser_new_context_options={"storage_state": storage_state},
        )

        @crawler.router.default_handler
        async def handler(context: PlaywrightCrawlingContext) -> None:
            page = context.page
            post_url = context.request.url
            try:
                await page.wait_for_selector(_COMMENT_SELECTOR, timeout=nav_timeout_ms)
            except Exception:
                logger.debug(
                    "Facebook Group Crawlee scraper: no comments rendered within %dms "
                    "for %s (possibly zero comments, or selectors need fixing)",
                    nav_timeout_ms, post_url,
                )
                return

            elements = await page.query_selector_all(_COMMENT_SELECTOR)
            for index, element in enumerate(elements[:max_items]):
                raw = await _extract_comment_fields(element)
                if raw:
                    comment = _normalise_comment(post_url, index, raw)
                    if comment:
                        comments.append(comment)

        await crawler.run(post_urls)
    except Exception as exc:
        logger.warning("Facebook Group Crawlee comments session failed: %s", exc)
    finally:
        restore()

    return comments


def fetch_group_posts(group_url: str, *, max_items: int | None = None,
                       storage_state: str | None = None) -> list[dict]:
    """
    Fetch recent posts from one Facebook Group's feed via a self-hosted,
    logged-in Crawlee/Playwright session (see this module's docstring for the
    ToS/session tradeoffs and what's unverified).

    Args:
        group_url:     The Group's feed URL, e.g.
                        "https://www.facebook.com/groups/<id>".
        max_items:      Cap on posts to fetch. Defaults to settings
                        CRAWLER["FACEBOOK_CRAWLEE_MAX_ITEMS"].
        storage_state: Path to a Playwright storage_state JSON file (captured
                        via `manage.py facebook_crawlee_login`). Defaults to
                        settings CRAWLER["FACEBOOK_CRAWLEE_STORAGE_STATE"].

    Returns:
        List of normalised social post dicts (platform="facebook_group",
        same shape as discovery.services.apify.fetch_mentions). Empty list
        if no session file is configured/found, group_url is empty, or the
        browser session fails outright.
    """
    group_url = (group_url or "").strip()
    if not group_url:
        logger.warning("No group_url for Facebook Group Crawlee discovery — skipping")
        return []

    storage_state = storage_state or settings.CRAWLER.get("FACEBOOK_CRAWLEE_STORAGE_STATE", "")
    if not storage_state:
        logger.warning(
            "FACEBOOK_CRAWLEE_STORAGE_STATE not configured — skipping Facebook Group "
            "Crawlee discovery"
        )
        return []
    if not os.path.isfile(storage_state):
        logger.warning("Facebook Crawlee storage_state file not found: %s — skipping", storage_state)
        return []

    max_items       = max_items or settings.CRAWLER.get("FACEBOOK_CRAWLEE_MAX_ITEMS", 20)
    nav_timeout_ms  = settings.CRAWLER.get("FACEBOOK_CRAWLEE_NAV_TIMEOUT_MS", 30000)
    max_scrolls     = settings.CRAWLER.get("FACEBOOK_CRAWLEE_MAX_SCROLLS", 8)
    scroll_pause_ms = settings.CRAWLER.get("FACEBOOK_CRAWLEE_SCROLL_PAUSE_MS", 1500)

    logger.info("Facebook Group Crawlee posts: group_url=%s max=%d", group_url, max_items)
    raw_posts = asyncio.run(_run_group_posts_async(
        group_url, storage_state, max_items, nav_timeout_ms, max_scrolls, scroll_pause_ms,
    ))

    results = []
    for raw in raw_posts:
        post = _normalise_post(raw)
        if post:
            results.append(post)

    logger.info("Facebook Group Crawlee scraper returned %d usable post(s) for %s",
                len(results), group_url)
    return results


def fetch_group_comments(post_urls: list[str], *, max_items: int | None = None,
                          storage_state: str | None = None) -> list[dict]:
    """
    Fetch member comments left under a list of Facebook Group posts via a
    self-hosted, logged-in Crawlee/Playwright session — the free replacement
    for the old Apify "facebook-comments-scraper" Actor path. This is the
    actual "social commentary" layer: a group's own posts are one mention
    each, but the discussion underneath — members reacting to news, a brand,
    a campaign — is where most of a Group's monitoring value is.

    Args:
        post_urls:     Permalinks of the group posts to pull comments for
                        (typically the "url" of each item fetch_group_posts()
                        just returned).
        max_items:      Cap on comments PER POST. Defaults to settings
                        CRAWLER["FACEBOOK_CRAWLEE_COMMENTS_MAX_ITEMS"].
        storage_state: Path to a Playwright storage_state JSON file (captured
                        via `manage.py facebook_crawlee_login`). Defaults to
                        settings CRAWLER["FACEBOOK_CRAWLEE_STORAGE_STATE"].

    Returns:
        List of normalised social-post dicts (is_comment=True, parent_url set
        to whichever post_urls entry the comment was found under). Empty list
        if no session file is configured/found, no post_urls are given, or
        the browser session fails outright — never raises.
    """
    post_urls = [u for u in (post_urls or []) if u]
    if not post_urls:
        return []

    storage_state = storage_state or settings.CRAWLER.get("FACEBOOK_CRAWLEE_STORAGE_STATE", "")
    if not storage_state:
        logger.warning(
            "FACEBOOK_CRAWLEE_STORAGE_STATE not configured — skipping Facebook Group "
            "Crawlee comment fetch"
        )
        return []
    if not os.path.isfile(storage_state):
        logger.warning("Facebook Crawlee storage_state file not found: %s — skipping", storage_state)
        return []

    max_items      = max_items or settings.CRAWLER.get("FACEBOOK_CRAWLEE_COMMENTS_MAX_ITEMS", 50)
    nav_timeout_ms = settings.CRAWLER.get("FACEBOOK_CRAWLEE_NAV_TIMEOUT_MS", 30000)

    logger.info("Facebook Group Crawlee comments: %d post(s), max=%d/post", len(post_urls), max_items)
    comments = asyncio.run(_run_group_comments_async(post_urls, storage_state, max_items, nav_timeout_ms))

    logger.info("Facebook Group Crawlee scraper returned %d usable comment(s) for %d post(s)",
                len(comments), len(post_urls))
    return comments
