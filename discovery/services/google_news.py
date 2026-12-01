"""
discovery/services/google_news.py
─────────────────────────────────
Google News RSS as a free, key-less "detector" for client coverage (2026-12-01).

Google News publishes a search feed for any query:
    https://news.google.com/rss/search?q=<query>+when:2d&hl=en-BW&gl=BW&ceid=BW:en

Each item carries the headline, the outlet's name and website, and a publish
date. Its link is an opaque news.google.com token, though, and resolving that
token from this server would mean getting past Google's EU consent wall, which
we don't do. So the feed is used to *detect* stories, and the real article URL
is found on the outlet's own site:

  1. If the crawler already has an article with that headline, skip it.
  2. Otherwise look on the outlet's own site: homepage and RSS, then the news
     sitemap listed in robots.txt, then the site's search page. Pick the link
     whose anchor text, sitemap title or URL slug matches the headline.
  3. Found → returned as a normal search_api result, so it flows through the
     usual fetch → parse → keyword match → platform push → AI pipeline.
     Not found → logged as a missed lead.

Used as search_api provider "google_news" (see search_api.search). Seed meta:
    {"provider": "google_news", "query": "...", "gl": "BW", "when": "2d"}
"""
import logging
import re
from datetime import timedelta, timezone as dt_timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import feedparser
from dateutil import parser as date_parser
from django.utils import timezone

from core.utils import get_session

logger = logging.getLogger(__name__)

FEED_URL = "https://news.google.com/rss/search"
STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "with", "at", "by",
    "from", "as", "is", "are", "was", "be", "its", "it", "after", "over", "into", "new",
}
MATCH_THRESHOLD = 0.6      # share of headline words that must match
MAX_LOCATE_PER_RUN = 15    # cap outlet-site lookups per seed run
# Social platforms and aggregators: social is covered by Apify, and these
# never expose a matching article on their own homepage anyway.
SKIP_HOSTS = ("facebook.com", "x.com", "twitter.com", "youtube.com", "instagram.com",
              "linkedin.com", "tiktok.com", "msn.com", "yahoo.com", "news.google.com")


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower().replace("’", "'"))
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def _similarity(headline: str, candidate: str) -> float:
    h, c = _tokens(headline), _tokens(candidate)
    if not h or not c:
        return 0.0
    return len(h & c) / len(h)


def clean_title(raw: str, source_name: str = "") -> str:
    """Google appends ' - <Outlet>' to every headline; strip it."""
    title = (raw or "").strip()
    if source_name and title.endswith(f" - {source_name}"):
        return title[: -len(source_name) - 3].strip()
    return re.sub(r"\s+-\s+[^-]{2,60}$", "", title).strip()


def fetch_feed(query: str, gl: str = "BW", hl: str = "en", when: str = "2d", session=None) -> list[dict]:
    """Return Google News items for `query` as dicts:
    {title, source_name, source_url, published_at}."""
    session = session or get_session()
    gl = (gl or "BW").upper()
    params = {"q": f"{query} when:{when}" if when else query,
              "hl": f"{hl}-{gl}", "gl": gl, "ceid": f"{gl}:{hl}"}
    try:
        resp = session.get(FEED_URL, params=params, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("google_news: feed fetch failed for %r: %s", query, exc)
        return []
    items = []
    for e in feedparser.parse(resp.content).entries:
        src = e.get("source") or {}
        source_name = (src.get("title") or "").strip()
        published = None
        if e.get("published"):
            try:
                published = date_parser.parse(e.published)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=dt_timezone.utc)
            except (ValueError, OverflowError):
                published = None
        items.append({
            "title": clean_title(e.get("title", ""), source_name),
            "source_name": source_name,
            "source_url": (src.get("href") or "").strip(),
            "published_at": published,
        })
    return items


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            self.links.append((self._href, " ".join(self._text).strip()))
            self._href = None


def _candidate_links(base_url: str, session) -> list[tuple[str, str]]:
    """(url, text) pairs from the outlet homepage and, if present, its RSS feed."""
    out = []
    try:
        r = session.get(base_url, timeout=15)
    except Exception as exc:
        # Unreachable (SSL error, timeout, DNS): don't spend more requests on it.
        logger.info("google_news: homepage fetch failed for %s: %s", base_url, exc)
        return None
    if r.status_code in (401, 403, 429):
        return None  # the site blocks automated requests; search/sitemap would too
    if r.ok and "html" in r.headers.get("Content-Type", "html"):
        p = _LinkParser()
        p.feed(r.text)
        out += [(urljoin(r.url, h), t) for h, t in p.links]
    for path in ("/feed", "/rss"):
        try:
            f = feedparser.parse(session.get(urljoin(base_url, path), timeout=15).content)
            out += [(e.get("link", ""), e.get("title", "")) for e in f.entries if e.get("link")]
            if f.entries:
                break
        except Exception:
            continue
    return out


def _sitemap_links(base_url: str, session) -> list[tuple[str, str]]:
    """(url, title) pairs from the news sitemap(s) a site lists in robots.txt."""
    out = []
    try:
        robots = session.get(urljoin(base_url, "/robots.txt"), timeout=10).text
    except Exception:
        return out
    maps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)
    maps = sorted(maps, key=lambda u: ("news" not in u.lower(), len(u)))[:2]
    for sm in maps:
        try:
            xml = session.get(sm, timeout=15).text
        except Exception:
            continue
        for block in re.findall(r"<url>(.*?)</url>", xml, re.S)[:500]:
            loc = re.search(r"<loc>\s*(.*?)\s*</loc>", block, re.S)
            title = re.search(r"<news:title>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</news:title>", block, re.S)
            if loc:
                out.append((loc.group(1).strip(), title.group(1).strip() if title else ""))
    return out


def _site_search_links(base_url: str, title: str, session) -> list[tuple[str, str]]:
    """(url, text) pairs from the outlet's own search page for the headline."""
    words = " ".join(sorted(_tokens(title), key=len, reverse=True)[:4])
    out = []
    for path in (f"/?s={words}", f"/search?q={words}"):
        try:
            r = session.get(urljoin(base_url, path), timeout=15)
            if not r.ok:
                continue
            p = _LinkParser()
            p.feed(r.text)
            out += [(urljoin(r.url, h), t) for h, t in p.links]
            if out:
                break
        except Exception:
            continue
    return out


def _best_match(title: str, host: str, links) -> tuple[str | None, float]:
    best, best_score = None, 0.0
    for url, text in links:
        if not url.startswith("http") or host not in urlparse(url).netloc.lower():
            continue
        slug = urlparse(url).path.replace("-", " ").replace("_", " ").replace("/", " ")
        score = max(_similarity(title, text), _similarity(title, slug))
        if score > best_score:
            best, best_score = url, score
    return best, best_score


def locate_article(item: dict, session, page_cache: dict) -> str | None:
    """Find the real article URL for a Google News item on the outlet's site."""
    base = item.get("source_url")
    if not base:
        return None
    host = urlparse(base).netloc.lower().removeprefix("www.")
    if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
        return None
    # Cheapest first: homepage + RSS, then the news sitemap, then site search.
    if base not in page_cache:
        page_cache[base] = _candidate_links(base, session)
    if page_cache[base] is None:
        return None  # unreachable or blocking automated requests
    best, score = _best_match(item["title"], host, page_cache[base])
    if score < MATCH_THRESHOLD:
        key = base + "#sitemap"
        if key not in page_cache:
            page_cache[key] = _sitemap_links(base, session)
        b, sc = _best_match(item["title"], host, page_cache[key])
        if sc > score:
            best, score = b, sc
    if score < MATCH_THRESHOLD:
        b, sc = _best_match(item["title"], host, _site_search_links(base, item["title"], session))
        if sc > score:
            best, score = b, sc
    return best if score >= MATCH_THRESHOLD else None


def _already_have(title: str, published_at) -> bool:
    from fetcher.models import ParsedArticle
    words = sorted(_tokens(title), key=len, reverse=True)[:3]
    if not words:
        return False
    qs = ParsedArticle.objects.all()
    if published_at:
        qs = qs.filter(created_at__gte=published_at - timedelta(days=3))
    for w in words:
        qs = qs.filter(title__icontains=w)
    return any(_similarity(title, t) >= 0.8 for t in qs.values_list("title", flat=True)[:20])


def search_google_news(query: str, count: int = 20, gl: str = "BW", hl: str = "en",
                       when: str = "2d") -> list[dict]:
    """search_api adapter: Google News items located on their outlets' sites."""
    from .search_api import _article_dict

    session = get_session()
    items = fetch_feed(query, gl=gl, hl=hl, when=when, session=session)[:count]
    results, missed, known, cache = [], [], 0, {}
    for item in items:
        if not item["title"]:
            continue
        src_host = urlparse(item.get("source_url") or "").netloc.lower().removeprefix("www.")
        if any(src_host == h or src_host.endswith("." + h) for h in SKIP_HOSTS):
            continue  # social posts are Apify's job, not a missed news lead
        if _already_have(item["title"], item["published_at"]):
            known += 1
            continue
        if len(results) + len(missed) >= MAX_LOCATE_PER_RUN:
            break
        url = locate_article(item, session, cache)
        if url:
            results.append(_article_dict(url, item["title"], f"Google News: {item['source_name']}",
                                         item["published_at"]))
        else:
            missed.append(item)
    for m in missed:
        logger.info("google_news: MISSED LEAD %s | %s | %s", m["source_name"], m["title"][:100],
                    m["published_at"])
    logger.info("google_news: %r → %d items, %d already had, %d located, %d missed",
                query, len(items), known, len(results), len(missed))
    return results
