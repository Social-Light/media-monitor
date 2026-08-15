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
from .facebook_graph import fetch_pages_posts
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
    "fetch_pages_posts",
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
                     platform (str, default "facebook" — only used together
                       with ingest_as_social, as the fallback platform label
                       when a result's domain isn't recognised)
        social     — platform ("x" | "facebook" | "instagram" | "linkedin"),
                     provider ("apify", default | "graph_api" — Facebook only,
                       direct Meta Graph API call, no Apify — see
                       discovery/services/facebook_graph.py),
                     · provider="graph_api" also reads:
                       page_ids (list[str]) or page_id (str) — required,
                       access_token (str, optional per-seed override of
                         settings CRAWLER["FACEBOOK_ACCESS_TOKEN"]),
                       limit (int, default 25), graph_version (str, optional),
                     from_orgs (bool — apify path only; if true, search terms
                       come from the active platform organisations' keywords,
                       one search per keyword; ignores query),
                     keyword_categories (list, only with from_orgs; which keyword
                       categories to search — defaults to ["brand"] for cost
                       control; null = all categories),
                     query (str | list, apify path only, defaults to seed
                       keywords then name),
                     max_items (int, apify path only, default settings
                       APIFY_MAX_ITEMS),
                     actor_input (dict, apify path only, optional Actor-input
                       overrides)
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
        return search(**kwargs)

    # ── Social media (Apify, or a direct-to-platform official API) ──────────────
    elif source_type == SourceType.SOCIAL:
        platform    = meta.get("platform", "x")
        max_items   = meta.get("max_items")
        actor_input = meta.get("actor_input")

        # Official-API path (currently: Facebook Graph API only — see
        # discovery/services/facebook_graph.py's module docstring for why
        # this is Page-based, not keyword search, and what access tier it
        # needs). Page-based sources don't fit the from_orgs/terms model
        # below at all, so this branches out before it.
        if meta.get("provider") == "graph_api":
            if platform != "facebook":
                logger.warning(
                    "run_discovery: provider=graph_api only supports platform="
                    "'facebook' today (seed=%d requested '%s')", seed.pk, platform,
                )
                return []
            page_ids = meta.get("page_ids") or ([meta["page_id"]] if meta.get("page_id") else [])
            if not page_ids:
                logger.warning(
                    "run_discovery: provider=graph_api needs meta['page_ids'] "
                    "or meta['page_id'] (seed=%d)", seed.pk,
                )
                return []
            return fetch_pages_posts(
                page_ids, seed_meta=meta, limit=meta.get("limit", 25),
                graph_version=meta.get("graph_version"),
            )

        # Org-driven: pull search terms from the active platform organisations and
        # run one search per keyword, so the search set always matches what the
        # bridge will capture. New org keywords are picked up automatically.
        # Defaults to BRAND keywords only (cost control — one Apify search per
        # keyword); a seed can widen with meta["keyword_categories"] (list, or
        # null for every category).
        if meta.get("from_orgs"):
            results: list[dict] = []
            categories = meta.get("keyword_categories", ["brand"])
            terms = active_organisation_keywords(categories=categories)
            logger.info(
                "run_discovery: org-driven social search over %d keyword(s) (categories=%s)",
                len(terms), categories,
            )
            for term in terms:
                results.extend(fetch_mentions(
                    platform, [term], max_items=max_items, actor_input=actor_input,
                ))
            return results

        # Otherwise search the seed's own configured terms (meta.query → keywords → name).
        terms = meta.get("query") or seed.keywords or [seed.name]
        return fetch_mentions(
            platform=platform, terms=terms,
            max_items=max_items, actor_input=actor_input,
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