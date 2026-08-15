"""
discovery/services/print_cover.py
────────────────────────────────────
Finds newly-published "epaper" stub posts on an outlet's listing page — the
weekly WordPress post that carries a front-page cover image as its og:image,
published alongside (or shortly after) the print edition.

This is deliberately narrow and outlet-specific, not a general "any newspaper"
strategy: it only knows how to scan one listing page for links matching a
per-seed URL pattern. A seed configures its own pattern via `meta`, e.g.:

    SeedSource(
        url="https://weekendpost.co.bw/category/epaper/",
        source_type=SourceType.PRINT_COVER,
        meta={"post_url_pattern": r"^https://weekendpost\\.co\\.bw/\\d{1,2}-[a-z]+-\\d{4}-publication/$"},
    )

The actual cover image is extracted later, in fetcher/print_cover.py, once the
stub post itself has been fetched — this module only discovers *which* stub
post URLs exist, same responsibility as every other discovery adapter (find
candidate URLs, don't fetch/parse their content).
"""
import logging
import re

from bs4 import BeautifulSoup

from core.utils import safe_get, normalize_url, get_domain, is_valid_url

logger = logging.getLogger(__name__)

# Fallback when a seed doesn't set its own post_url_pattern — matches nothing,
# forcing an explicit per-outlet pattern rather than silently discovering
# every link on the page (this adapter is intentionally not a generic scraper).
_MATCH_NOTHING = r"(?!)"


def discover_print_covers(
    category_url: str,
    post_url_pattern: str | None = None,
    max_links: int = 20,
) -> list[dict]:
    """
    Fetch `category_url` (an outlet's "epaper"/archive listing page) and return
    the stub-post links matching `post_url_pattern`.

    Args:
        category_url:     The listing page to scan.
        post_url_pattern:  Regex (outlet-specific) that a stub post URL must
                            fully match. Required in practice — see module
                            docstring; falls back to matching nothing if unset,
                            same "explicit config only" posture as search_api's
                            provider/query requirements.
        max_links:          Hard cap on returned results.

    Returns:
        List of dicts with: url, title, snippet, published_at, source_type —
        the same uniform shape every discovery adapter returns.
    """
    pattern = re.compile(post_url_pattern or _MATCH_NOTHING, re.IGNORECASE)
    allowed_domain = get_domain(category_url)

    logger.info("Scanning for print-cover stub posts: %s", category_url)

    response = safe_get(category_url)
    if response is None:
        logger.warning("Could not fetch print-cover listing page: %s", category_url)
        return []

    soup  = BeautifulSoup(response.text, "lxml")
    found: list[dict] = []
    seen:  set[str]   = set()

    for a_tag in soup.find_all("a", href=True):
        full_url = normalize_url(a_tag["href"].strip(), category_url)

        if not is_valid_url(full_url) or get_domain(full_url) != allowed_domain:
            continue
        if full_url in seen or not pattern.match(full_url):
            continue
        seen.add(full_url)

        found.append({
            "url":          full_url,
            "title":        a_tag.get_text(separator=" ", strip=True)[:512],
            "snippet":      "",
            "published_at": None,
            "source_type":  "print_cover",
        })

        if len(found) >= max_links:
            break

    logger.info("Found %d print-cover stub post(s) at %s", len(found), category_url)
    return found
