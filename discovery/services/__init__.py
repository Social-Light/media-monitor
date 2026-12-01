"""
discovery/services/__init__.py
────────────────────────────────
Single entry-point for the entire Discovery layer.

run_discovery(seed) looks at the SeedSource.source_type and delegates
to the correct adapter — callers never import the adapters directly.

Returned dict shape (identical from all four adapters):
    {
        "url":          str,
        "title":        str,
        "snippet":      str,
        "published_at": datetime | None,
        "source_type":  str,   # "rss" | "sitemap" | "seed_url" | "search_api"
    }
"""
import logging

from .rss            import fetch_feed
from .sitemap        import fetch_sitemap, discover_sitemap_url
from .link_extractor import extract_links
from .search_api     import search
from .apify          import fetch_mentions
from .x_scraper      import fetch_mentions as fetch_x_scraper_mentions
from .crawlee_linkedin import fetch_mentions as fetch_crawlee_linkedin_mentions
from .crawlee_facebook_group import (
    fetch_group_posts as fetch_crawlee_group_posts,
    fetch_group_comments as fetch_crawlee_group_comments,
)
from .print_cover    import discover_print_covers

from platform_sync.models import Organization

logger = logging.getLogger(__name__)

__all__ = [
    "fetch_feed",
    "fetch_sitemap",
    "discover_sitemap_url",
    "extract_links",
    "search",
    "fetch_mentions",
    "fetch_x_scraper_mentions",
    "fetch_crawlee_linkedin_mentions",
    "fetch_crawlee_group_posts",
    "fetch_crawlee_group_comments",
    "discover_print_covers",
    "active_organisation_keywords",
    "run_discovery",
]


def active_organisation_keywords(categories=("brand",)) -> list[str]:
    """
    Distinct keywords across all active platform organisations — original
    casing, de-duplicated case-insensitively.

    Used by org-driven social seeds (meta {"from_orgs": true}) so the LinkedIn /
    X / etc. search stays in sync with the platform's configured organisations:
    add a keyword in the platform and the next run searches for it, with no seed
    edit. Capture is already gated on these same keywords by the bridge.

    categories filters by Keyword.category (brand | personnel | campaign). It
    DEFAULTS to brand-only — the main cost lever, since one Apify search runs per
    keyword and personnel/campaign terms multiply that. Pass categories=None (or
    the seed's meta["keyword_categories"]=null) to include every category.
    """
    cats = set(categories) if categories else None
    terms: list[str] = []
    seen: set[str] = set()
    for org in Organization.objects.filter(status="active"):
        for kw in org.keywords.all():
            if cats is not None and kw.category not in cats:
                continue
            term = (kw.keyword or "").strip()
            if term and term.lower() not in seen:
                seen.add(term.lower())
                terms.append(term)
    return terms


def _run_social_search(fetch_fn, meta: dict, seed) -> list[dict]:
    """
    Resolve a SOCIAL seed's search terms and drive `fetch_fn` (a one-arg
    callable taking a list[str] of terms, already bound to whichever
    provider/platform/max_items — see the two call sites in run_discovery),
    shared between the Apify and x_scraper providers since both are
    keyword/search-driven the same way.

    Org-driven (meta {"from_orgs": true}): pull search terms from the active
    platform organisations and run one search per keyword, so the search set
    always matches what the bridge will capture, and new org keywords are
    picked up automatically. Defaults to BRAND keywords only (cost control —
    one search per keyword); a seed can widen with meta["keyword_categories"]
    (list, or null for every category).

    Otherwise: one search over the seed's own configured terms
    (meta.query → seed.keywords → seed.name).
    """
    if meta.get("from_orgs"):
        results: list[dict] = []
        categories = meta.get("keyword_categories", ["brand"])
        terms = active_organisation_keywords(categories=categories)
        logger.info(
            "run_discovery: org-driven social search over %d keyword(s) (categories=%s)",
            len(terms), categories,
        )
        for term in terms:
            results.extend(fetch_fn([term]))
        return results

    terms = meta.get("query") or seed.keywords or [seed.name]
    return fetch_fn(terms)


def run_discovery(seed) -> list[dict]:
    """
    Dispatch discovery for a single SeedSource instance.

    Reads seed.source_type to pick the right adapter, then passes
    seed.meta (a JSON dict) as kwargs for adapter-specific config.

    Args:
        seed: A SeedSource model instance.

    Returns:
        List of raw article dicts ready to be stored as DiscoveredURLs.

    Meta keys per source type:
        rss        — (no extra config needed)
        sitemap    — max_depth (int, default 3)
        seed_url   — allowed_domains (list[str]),
                     article_links_only (bool, default True),
                     max_links (int, default 50)
        search_api — provider ("bing" | "google" | "serper" | "tavily",
                       default "bing"),
                     query (str, defaults to seed.name),
                     count (int, default 20),
                     · provider="tavily" also reads:
                       days (int, lookback window),
                       topic ("news", default | "general" — use "general" for
                         include_domains targeting a non-news site),
                       include_domains (list[str], e.g. ["facebook.com"] —
                         restricts results to those domains; see
                         search_api.search_tavily's docstring for coverage
                         caveats on social platforms),
                     ingest_as_social (bool, read in discovery/tasks.py not
                       here — when true, results skip fetch/parse and are
                       materialised straight to ParsedArticle like a native
                       SOCIAL seed, bypassing is_news_article()'s date gate.
                       Pair with include_domains — a search result on
                       facebook.com/etc. has no parseable publish date or
                       body, same problem native social posts already solve),
                     group_urls (list[str], only meaningful with
                       ingest_as_social + include_domains=["facebook.com"] —
                       read in discovery/tasks.py, not here. Tavily's
                       include_domains only filters by hostname, not path, so
                       there's no "only this Group" search parameter to send
                       — this is a post-fetch filter instead: results are
                       kept only if their URL falls under one of these Group
                       URLs (e.g. "https://facebook.com/groups/<id>"), so a
                       broad facebook.com search only ever ingests the Groups
                       you actually listed. See discovery/tasks.py's
                       _matches_group_urls. Omit to ingest any facebook.com
                       result (Pages and Groups alike) that matches the query),
                     platform (str, default "facebook" — only used together
                       with ingest_as_social, as the fallback platform label
                       when a result's domain isn't recognised — a facebook.com
                       result whose URL contains "/groups/" is auto-tagged
                       "facebook_group" regardless of this fallback, see
                       discovery/tasks.py's _search_result_to_social_post).
                       One of two free (no Apify) ways to reach Facebook Group
                       commentary — provider="tavily", include_domains=
                       ["facebook.com"], topic="general". Free-tier Tavily
                       credits, no browser session to babysit, but weak
                       coverage: only whatever Facebook content Tavily's index
                       actually has (mostly Page/public-event/post content it
                       can crawl, not a Group's comment threads — see
                       search_tavily's docstring). For actual comment-level
                       commentary, use SOCIAL platform="facebook_group"
                       provider="crawlee" below instead.
        social     — platform ("x" | "facebook" | "instagram" | "linkedin" |
                       "facebook_group" — public Facebook Groups, see
                       provider="crawlee" below; there is no Apify path for
                       this platform),
                     provider ("apify", default | "x_scraper" — X
                       only, self-hosted logged-in browser session, no Apify,
                       see discovery/services/x_scraper.py's module docstring
                       for the ToS/session tradeoffs before enabling |
                       "crawlee" — self-hosted logged-in browser session via
                       Crawlee, no Apify; supports platform="linkedin" (see
                       discovery/services/crawlee_linkedin.py) or platform=
                       "facebook_group" (see discovery/services/
                       crawlee_facebook_group.py) — both PROTOTYPE quality,
                       read the ToS/session-risk and "what's unverified"
                       sections of whichever module's docstring before
                       enabling),
                     · provider="x_scraper" also reads:
                       storage_state (str, optional per-seed override of
                         settings CRAWLER["X_SCRAPER_STORAGE_STATE"] — path to
                         the Playwright session file captured via
                         `manage.py x_scraper_login`),
                     · provider="crawlee" + platform="linkedin" also reads:
                       storage_state (str, optional per-seed override of
                         settings CRAWLER["LINKEDIN_CRAWLEE_STORAGE_STATE"] —
                         captured via `manage.py linkedin_crawlee_login`);
                       keyword/search-driven like x_scraper, shares
                       from_orgs/query below,
                     · provider="crawlee" + platform="facebook_group" also
                       reads (URL-driven, NOT keyword-driven — Facebook has no
                       open Group search, same reason the old Apify path was
                       URL-driven):
                       group_url (str) or group_urls (list[str]) — required,
                         e.g. "https://facebook.com/groups/<id>",
                       storage_state (str, optional per-seed override of
                         settings CRAWLER["FACEBOOK_CRAWLEE_STORAGE_STATE"] —
                         captured via `manage.py facebook_crawlee_login`),
                       fetch_comments (bool, default False — when true, after
                         each group's posts are fetched, member comments under
                         every post URL just found are fetched too and
                         returned alongside the posts, each tagged is_comment
                         =True / parent_url=<post url>; this is the actual
                         "social commentary" signal a Group exists to
                         capture),
                       comments_max_items (int, only with fetch_comments,
                         default settings CRAWLER["FACEBOOK_CRAWLEE_
                         COMMENTS_MAX_ITEMS"] — cap on comments per post),
                     from_orgs (bool — apify/x_scraper/crawlee-linkedin paths
                       only; if true, search terms come from the active
                       platform organisations' keywords, one search per
                       keyword; ignores query),
                     keyword_categories (list, only with from_orgs; which keyword
                       categories to search — defaults to ["brand"] for cost
                       control; null = all categories),
                     query (str | list, apify/x_scraper/crawlee-linkedin paths
                       only, defaults to seed keywords then name),
                     max_items (int, apify/x_scraper/crawlee paths only,
                       default settings APIFY_MAX_ITEMS / X_SCRAPER_MAX_ITEMS /
                       LINKEDIN_CRAWLEE_MAX_ITEMS / FACEBOOK_CRAWLEE_MAX_ITEMS —
                       for crawlee+facebook_group this caps posts per group,
                       see comments_max_items above for the comments cap),
                     actor_input (dict, apify path only, optional Actor-input
                       overrides),
                     apify_token (str, apify path only, optional per-seed
                       override of settings CRAWLER["APIFY_TOKENS"][platform] /
                       the shared CRAWLER["APIFY_API_TOKEN"] — lets one seed
                       run under a different Apify account than its platform's
                       configured default)
                     apify_task_id (str, apify path only, optional per-seed
                       override of settings CRAWLER["APIFY_TASKS"][platform] —
                       runs a saved Apify Task instead of the platform's bare
                       Actor for just this seed, without repointing every other
                       seed on the same platform. Pair with apify_token when
                       the Task lives under a different Apify account than the
                       platform's configured default — see discovery/services/
                       apify.py's fetch_mentions()/_run_task() docstrings),
                     reconcile_source (bool — any social/ingest-as-social
                       seed; opt in to source reconciliation: for a seed that
                       IS an outlet's own page (e.g. a newspaper's Facebook
                       Page), also search the outlet's own website for the
                       full article each post is teasing, and pull it into
                       the crawler through the normal fetch/parse pipeline if
                       an LLM judge confirms a confident match — see
                       discovery/services/source_reconciler.py. Off by
                       default; most social seeds are personal/executive
                       mentions, not an outlet page, and this would just be
                       wasted search+LLM cost on those),
                     outlet_domains (list[str], required with
                       reconcile_source — the outlet's own website domain(s),
                       e.g. ["mmegi.bw"]),
                     reconcile_provider (str, optional with reconcile_source,
                       default "searxng" — which search_api provider runs the
                       domain-restricted search: "searxng" | "tavily" |
                       "serper" | "google" | "bing")
        print_cover — post_url_pattern (str, regex a stub post URL must fully
                       match — required in practice, see print_cover.py),
                       max_links (int, default 20)
    """
    from discovery.models import SourceType

    source_type = seed.source_type
    meta        = seed.meta or {}

    logger.info(
        "run_discovery → seed=%d (%s) source_type=%s",
        seed.pk, seed.name, source_type,
    )

    # ── RSS / Atom ─────────────────────────────────────────────────────────────
    if source_type == SourceType.RSS:
        return fetch_feed(seed.url)

    # ── Sitemap ────────────────────────────────────────────────────────────────
    elif source_type == SourceType.SITEMAP:
        return fetch_sitemap(
            seed.url,
            max_depth=meta.get("max_depth", 3),
        )

    # ── Link extraction ────────────────────────────────────────────────────────
    elif source_type == SourceType.SEED_URL:
        return extract_links(
            seed.url,
            allowed_domains=meta.get("allowed_domains") or None,
            keywords=seed.keywords or None,
            max_links=meta.get("max_links", 50),
            article_links_only=meta.get("article_links_only", True),
        )

    # ── Search API ─────────────────────────────────────────────────────────────
    elif source_type == SourceType.SEARCH_API:
        # Query defaults to the seed's keyword_filter joined together,
        # falling back to the seed name if no keywords are set.
        default_query = " ".join(seed.keywords) if seed.keywords else seed.name
        provider = meta.get("provider", "bing")
        kwargs = {
            "query":    meta.get("query", default_query),
            "provider": provider,
            "count":    meta.get("count", 20),
        }
        # Tavily-only tuning — domain-scoped "leads from <site>" searches
        # (e.g. include_domains=["facebook.com"]) need topic="general" (see
        # search_tavily's docstring); other providers don't accept these
        # kwargs at all, so they're only ever added for provider="tavily".
        if provider == "tavily":
            if "days" in meta:
                kwargs["days"] = meta["days"]
            if "topic" in meta:
                kwargs["topic"] = meta["topic"]
            if "include_domains" in meta:
                kwargs["include_domains"] = meta["include_domains"]
        # SearXNG-only tuning — categories/time_range default sensibly inside
        # search_searxng() itself, so these are optional overrides only.
        elif provider == "searxng":
            if "categories" in meta:
                kwargs["categories"] = meta["categories"]
            if "time_range" in meta:
                kwargs["time_range"] = meta["time_range"]
        # Google News RSS (discovery/services/google_news.py): country edition
        # and look-back window.
        elif provider == "google_news":
            for key in ("gl", "hl", "when"):
                if key in meta:
                    kwargs[key] = meta[key]
        return search(**kwargs)

    # ── Social media (Apify, or a direct-to-platform / self-hosted alternative) ──
    elif source_type == SourceType.SOCIAL:
        platform    = meta.get("platform", "x")
        max_items   = meta.get("max_items")
        actor_input = meta.get("actor_input")
        provider    = meta.get("provider", "apify")

        # Self-hosted X path (no Apify) — see discovery/services/x_scraper.py's
        # module docstring for the ToS/session tradeoffs before enabling.
        # Keyword/search-driven like the Apify default below, so it shares
        # _run_social_search's from_orgs/terms resolution.
        if provider == "x_scraper":
            if platform != "x":
                logger.warning(
                    "run_discovery: provider=x_scraper only supports platform="
                    "'x' (seed=%d requested '%s')", seed.pk, platform,
                )
                return []
            storage_state = meta.get("storage_state")
            return _run_social_search(
                lambda terms: fetch_x_scraper_mentions(
                    terms, max_items=max_items, storage_state=storage_state,
                ),
                meta, seed,
            )

        # Self-hosted (no Apify) paths, both PROTOTYPE quality — see whichever
        # module's docstring for the ToS/session tradeoffs and what's
        # unverified before enabling either.
        if provider == "crawlee":
            # LinkedIn: keyword/search-driven like the Apify default below,
            # so it shares _run_social_search's from_orgs/terms resolution.
            if platform == "linkedin":
                storage_state = meta.get("storage_state")
                return _run_social_search(
                    lambda terms: fetch_crawlee_linkedin_mentions(
                        terms, max_items=max_items, storage_state=storage_state,
                    ),
                    meta, seed,
                )

            # Facebook Group: URL-driven, not keyword-driven — Facebook has no
            # open Group search (same reason the old Apify path was
            # URL-driven). Fetches the group's own posts, then optionally
            # (meta["fetch_comments"]) the member comments under each post
            # just found — that comment layer is the actual "social
            # commentary" signal a Group exists to capture.
            if platform == "facebook_group":
                group_urls = meta.get("group_urls") or (
                    [meta["group_url"]] if meta.get("group_url") else []
                )
                if not group_urls:
                    logger.warning(
                        "run_discovery: provider=crawlee platform=facebook_group "
                        "needs meta['group_url'] or meta['group_urls'] (seed=%d)",
                        seed.pk,
                    )
                    return []
                storage_state = meta.get("storage_state")
                posts: list[dict] = []
                for group_url in group_urls:
                    posts.extend(fetch_crawlee_group_posts(
                        group_url, max_items=max_items, storage_state=storage_state,
                    ))

                if meta.get("fetch_comments"):
                    post_urls = [p["url"] for p in posts if p.get("url")]
                    posts = posts + fetch_crawlee_group_comments(
                        post_urls, max_items=meta.get("comments_max_items"),
                        storage_state=storage_state,
                    )

                return posts

            logger.warning(
                "run_discovery: provider=crawlee only supports platform="
                "'linkedin'|'facebook_group' (seed=%d requested '%s')",
                seed.pk, platform,
            )
            return []

        # Default: Apify.
        return _run_social_search(
            lambda terms: fetch_mentions(
                platform, terms, max_items=max_items, actor_input=actor_input,
                token=meta.get("apify_token"), task_id=meta.get("apify_task_id"),
            ),
            meta, seed,
        )

    # ── Print cover (epaper stub post discovery) ────────────────────────────────
    elif source_type == SourceType.PRINT_COVER:
        return discover_print_covers(
            seed.url,
            post_url_pattern=meta.get("post_url_pattern"),
            max_links=meta.get("max_links", 20),
        )

    # ── Manual / unknown ──────────────────────────────────────────────────────
    else:
        logger.warning(
            "run_discovery: no adapter for source_type=%s (seed=%d)",
            source_type, seed.pk,
        )
        return []