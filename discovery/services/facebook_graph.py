"""
discovery/services/facebook_graph.py
──────────────────────────────────────
Discover Facebook Page posts via Meta's own Graph API — no Apify, no
third-party scraper, direct to graph.facebook.com.

Why this exists alongside discovery/services/apify.py's Facebook adapter:
Apify's facebook-posts-scraper does the same job (Page-based post fetch) by
driving a headless-browser Actor. This module does it via Meta's documented,
ToS-compliant API instead — no per-run Actor cost, no scraper-maintenance risk
when Facebook changes its markup.

IMPORTANT — this is NOT a replacement for open keyword search on Facebook.
Meta retired public keyword/full-text search over all Facebook content years
ago (there is no "search all public posts mentioning X" endpoint, official or
otherwise). Both this module and the Apify actor it complements are
Page-based: you supply the Pages to watch, same as
meta["actor_input"]["startUrls"] does for the Apify path.

Two very different access tiers, and it matters which one a seed needs:

  1. Pages you (or the client) administer — e.g. BPC's own Facebook Page.
     A long-lived Page Access Token from a Business Manager admin, requested
     with the `pages_read_engagement` permission, is enough. No App Review.
     This is the only tier realistically available to us tonight.

  2. Third-party / competitor Pages you do NOT administer — requires Meta's
     "Page Public Content Access" App Review feature: business verification,
     a written use-case, sometimes a screencast demo, turnaround of days to a
     couple of weeks. Not something that can be requested from inside this
     codebase — someone with admin rights on the Meta Business/Developer
     account has to file it. Until that's approved, only tier 1 works.

Token resolution per call, in priority order:
  - seed.meta["access_token"]              — page-specific override
  - settings.CRAWLER["FACEBOOK_ACCESS_TOKEN"] — one shared long-lived token
    (works across every Page it was granted `pages_read_engagement` on)

fetch_page_posts() returns the same normalised social-post shape every other
adapter returns (see discovery/services/apify.py's module docstring), so it
drops into the existing SOCIAL pipeline (fetcher/social_ingest.py,
fetcher/bridge.py's push_social_to_platform) completely unchanged.

Never raises — a missing token, bad page id, or any HTTP/JSON failure is
logged and yields an empty list, exactly like every other discovery adapter.
"""
import logging
from datetime import datetime

from dateutil import parser as date_parser
from django.conf import settings

from core.utils import get_session, safe_get

logger = logging.getLogger(__name__)

DEFAULT_GRAPH_VERSION = "v21.0"

_POST_FIELDS = (
    "id,message,created_time,permalink_url,full_picture,"
    "likes.summary(true),comments.summary(true),shares"
)


def _parse_date(raw):
    if not raw:
        return None
    try:
        return date_parser.parse(str(raw))
    except (ValueError, OverflowError, TypeError):
        return None


def _resolve_token(seed_meta: dict | None) -> str:
    meta = seed_meta or {}
    return (
        meta.get("access_token")
        or settings.CRAWLER.get("FACEBOOK_ACCESS_TOKEN", "")
    )


def _normalise(page_id: str, page_name: str, followers: int, item: dict) -> dict | None:
    """Map one Graph API /posts item onto the standard social dict."""
    if not isinstance(item, dict):
        return None

    url  = item.get("permalink_url") or f"https://facebook.com/{item.get('id', '')}"
    text = (item.get("message") or "").strip()
    if not item.get("id") and not text:
        return None

    label = "Facebook"
    if text:
        first_line = text.splitlines()[0].strip()
        title = first_line[:200] or text[:200]
    else:
        title = f"{page_name or 'Unknown Page'} on {label}"

    likes    = ((item.get("likes")    or {}).get("summary") or {}).get("total_count", 0)
    comments = ((item.get("comments") or {}).get("summary") or {}).get("total_count", 0)
    shares   = (item.get("shares") or {}).get("count", 0)

    return {
        "url":           str(url),
        "platform":      "facebook",
        "author":        page_name,
        "author_handle": page_id,
        "text":          text,
        "title":         title,
        "snippet":       text,
        "published_at":  _parse_date(item.get("created_time")),
        "followers":     followers,
        "engagement": {
            "likes":    likes,
            "shares":   shares,
            "comments": comments,
        },
        "source_type":   "social",
    }


def _fetch_page_meta(session, base_url: str, page_id: str, token: str) -> tuple[str, int]:
    """Best-effort (name, fan_count) for the Page — used for attribution/followers."""
    response = safe_get(
        f"{base_url}/{page_id}",
        session=session,
        params={"fields": "name,fan_count", "access_token": token},
    )
    if response is None or response.status_code != 200:
        return "", 0
    try:
        data = response.json()
    except ValueError:
        return "", 0
    return data.get("name", ""), data.get("fan_count", 0) or 0


def fetch_page_posts(page_id: str, *, seed_meta: dict | None = None,
                      limit: int = 25, graph_version: str | None = None) -> list[dict]:
    """
    Fetch recent posts from one Facebook Page via the Graph API.

    Args:
        page_id:       Numeric Page ID or vanity username (both accepted by
                        the Graph API).
        seed_meta:      The SeedSource.meta dict — checked for a per-page
                        "access_token" override before falling back to the
                        shared settings token.
        limit:          Max posts to fetch (Graph API paginates; we take the
                        first page only, same "recent posts per crawl" model
                        every other adapter uses).
        graph_version:  Override the Graph API version, e.g. "v22.0".
                        Defaults to settings CRAWLER["FACEBOOK_GRAPH_VERSION"].

    Returns:
        List of normalised social post dicts. Empty list if no token is
        configured, the Page ID is invalid/inaccessible, or the request fails.
    """
    token = _resolve_token(seed_meta)
    if not token:
        logger.warning(
            "No Facebook access token configured (seed meta or "
            "CRAWLER['FACEBOOK_ACCESS_TOKEN']) — skipping page '%s'", page_id,
        )
        return []

    version  = graph_version or settings.CRAWLER.get("FACEBOOK_GRAPH_VERSION", DEFAULT_GRAPH_VERSION)
    base_url = f"https://graph.facebook.com/{version}"
    session  = get_session()

    page_name, followers = _fetch_page_meta(session, base_url, page_id, token)

    response = safe_get(
        f"{base_url}/{page_id}/posts",
        session=session,
        params={"fields": _POST_FIELDS, "limit": limit, "access_token": token},
    )
    if response is None:
        return []

    if response.status_code != 200:
        # Graph API returns error detail as JSON even on 4xx/5xx — surface the
        # message (e.g. "Unsupported get request" for a mistyped page id, or
        # an OAuth error for an expired/scope-missing token) without raising.
        try:
            detail = response.json().get("error", {}).get("message", response.text[:200])
        except ValueError:
            detail = response.text[:200]
        logger.warning(
            "Facebook Graph API error for page '%s' (HTTP %d): %s",
            page_id, response.status_code, detail,
        )
        return []

    try:
        data = response.json()
    except ValueError:
        logger.warning("Facebook Graph API returned non-JSON for page '%s'", page_id)
        return []

    items = data.get("data", [])
    if not isinstance(items, list):
        logger.warning("Facebook Graph API returned unexpected shape for page '%s'", page_id)
        return []

    results = []
    for raw in items:
        post = _normalise(page_id, page_name, followers, raw)
        if post:
            results.append(post)

    logger.info("Facebook Graph API: page '%s' (%s) returned %d usable post(s)",
                page_id, page_name or "unknown", len(results))
    return results


def fetch_pages_posts(page_ids: list[str], *, seed_meta: dict | None = None,
                       limit: int = 25, graph_version: str | None = None) -> list[dict]:
    """Convenience wrapper — fetch_page_posts() over a list of Page IDs, combined."""
    results: list[dict] = []
    for page_id in page_ids:
        results.extend(fetch_page_posts(
            page_id, seed_meta=seed_meta, limit=limit, graph_version=graph_version,
        ))
    return results
