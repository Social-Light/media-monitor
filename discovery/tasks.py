"""
discovery/tasks.py
───────────────────
Celery tasks for the Discovery layer.

Task hierarchy:
    run_all_seeds          ← Periodic beat task. Scans all active seeds,
        │                    dispatches one run_seed_discovery per due seed.
        │
        └─ run_seed_discovery  ← Processes a single SeedSource:
                                  1. Calls run_discovery(seed)
                                  2. Applies keyword filtering
                                  3. Bulk-inserts new DiscoveredURLs
                                  4. Stamps seed.last_crawled_at

Schedule (set up via Django admin → Periodic Tasks):
    Task name                    Suggested interval
    discovery.run_all_seeds      Every 5 minutes
"""
import hashlib
import logging
import re
import time
from datetime import timedelta

from celery import shared_task
from django.db.models import Avg
from django.utils import timezone

from core.models import URLStatusChoices
from discovery.models import DiscoveredURL, SeedSource, SourceType
from discovery.services import run_discovery
from discovery.services.geo_context_planner import plan_geo_context_queries
from discovery.services.query_planner import plan_queries
from fetcher.social_ingest import ingest_social_post

logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _matches_keywords(item: dict, keywords: list[str]) -> bool:
    """
    Return True when no keyword filter is set, or when at least one
    keyword appears in the URL, title, or snippet.
    """
    if not keywords:
        return True
    haystack = " ".join([
        item.get("url",     ""),
        item.get("title",   ""),
        item.get("snippet", ""),
    ]).lower()
    return any(kw in haystack for kw in keywords)


def _store_discovered_urls(seed: SeedSource, items: list[dict]) -> dict:
    """
    Bulk-insert DiscoveredURL records for a list of raw article dicts.

    Uses bulk_create(ignore_conflicts=True) so re-running the same seed
    never creates duplicates — the unique constraint on url_hash handles it
    silently at the database level.

    Returns a summary dict:
        {attempted, new, skipped_duplicate, skipped_keyword, skipped_excluded}
    """
    keywords            = seed.keywords
    exclude_pattern_str = (seed.meta or {}).get("exclude_url_pattern")
    exclude_pattern     = re.compile(exclude_pattern_str, re.IGNORECASE) if exclude_pattern_str else None
    to_create           = []
    seen_hashes         = set()
    skipped_keyword     = 0
    skipped_duplicate   = 0
    skipped_excluded    = 0

    for item in items:
        url = item.get("url", "").strip()
        if not url:
            continue

        # URL exclusion (meta["exclude_url_pattern"], optional) — for when a
        # feed/page mixes in URLs that belong to a different, dedicated seed.
        # Concrete case: an outlet's regular RSS feed includes its weekly
        # "epaper" stub posts alongside real articles; without this, that
        # generic seed (crawled far more often) permanently wins the global
        # url_hash race against the seed dedicated to those stub posts
        # (fetcher/print_cover.py), since DiscoveredURL uniqueness is global,
        # not per-seed — whichever seed discovers a URL first "owns" it.
        if exclude_pattern and exclude_pattern.search(url):
            skipped_excluded += 1
            continue

        # Keyword filter
        if not _matches_keywords(item, keywords):
            skipped_keyword += 1
            continue

        url_hash = DiscoveredURL.hash_url(url)

        # In-batch dedup (before hitting the DB)
        if url_hash in seen_hashes:
            skipped_duplicate += 1
            continue
        seen_hashes.add(url_hash)

        to_create.append(DiscoveredURL(
            seed         = seed,
            url          = url,
            url_hash     = url_hash,
            title        = item.get("title",        "")[:512],
            snippet      = item.get("snippet",      ""),
            published_at = item.get("published_at"),
            status       = URLStatusChoices.PENDING,
        ))

    # bulk_create with ignore_conflicts silently skips rows whose url_hash
    # already exists in the DB (i.e. previously discovered URLs).
    # Note: SQLite does not return only newly inserted rows, so we count
    # records before and after to get an accurate new-insertion count.
    count_before = DiscoveredURL.objects.filter(
        url_hash__in=[d.url_hash for d in to_create]
    ).count() if to_create else 0

    if to_create:
        DiscoveredURL.objects.bulk_create(to_create, ignore_conflicts=True)

    count_after = DiscoveredURL.objects.filter(
        url_hash__in=[d.url_hash for d in to_create]
    ).count() if to_create else 0

    actually_new = count_after - count_before

    return {
        "attempted":          len(items),
        "new":                actually_new,
        "skipped_duplicate":  skipped_duplicate + (len(to_create) - actually_new),
        "skipped_keyword":    skipped_keyword,
        "skipped_excluded":   skipped_excluded,
    }


# Reverse of discovery.services.apify.PLATFORM_DOMAINS — used to infer which
# platform a search-engine-discovered URL belongs to when a search_api seed
# opts into social-style ingestion (meta["ingest_as_social"]).
_DOMAIN_PLATFORMS = {
    "facebook.com":  "facebook",
    "x.com":         "x",
    "twitter.com":   "x",
    "instagram.com": "instagram",
    "linkedin.com":  "linkedin",
}


def _normalise_url_for_match(url: str) -> str:
    """scheme + 'www.' stripped, trailing slash stripped, lowercased — so
    "https://www.facebook.com/groups/123/" and "facebook.com/groups/123"
    compare equal."""
    url = (url or "").strip().lower()
    url = re.sub(r"^https?://", "", url)
    url = url.removeprefix("www.")
    return url.rstrip("/")


def _matches_group_urls(url: str, group_urls: list[str]) -> bool:
    """
    True if `url` falls under one of `group_urls` (prefix match on the
    normalised URL) — the mechanism for "select the groups I'm interested
    in" on a Tavily-driven facebook_group seed (meta["group_urls"]).

    Why this is a post-fetch filter rather than something the Tavily API
    does for us: Tavily's include_domains (see search_api.search_tavily)
    only restricts by hostname, not path — there is no "only this Group"
    parameter to send. So the seed still runs one broad
    include_domains=["facebook.com"] search, and this filters the results
    down to only the configured Groups before they're ingested. This can
    only surface Groups Tavily has actually indexed something from — it
    doesn't make Tavily crawl a Group it doesn't already have.

    Matching is prefix-on-a-path-boundary, not a raw string prefix — plain
    startswith() would wrongly match group "123" against a URL for group
    "1234" (the former is a string-prefix of the latter). A match requires
    the character right after the configured URL to be "/", "?", or nothing
    (an exact match), never another path/id character.
    """
    norm_url = _normalise_url_for_match(url)
    for group_url in group_urls:
        if not group_url:
            continue
        norm_group = _normalise_url_for_match(group_url)
        if norm_url == norm_group:
            return True
        if norm_url.startswith(norm_group) and norm_url[len(norm_group):len(norm_group) + 1] in ("/", "?"):
            return True
    return False


def _search_result_to_social_post(item: dict, default_platform: str) -> dict:
    """
    Reshape one search_api result dict (url/title/snippet/published_at) into
    the normalised social-post shape fetcher.social_ingest.ingest_social_post
    expects (url/platform/author/author_handle/text/title/snippet/
    published_at/engagement/followers) — see discovery/services/apify.py's
    module docstring for the canonical shape.

    Why this exists: search_api providers (Tavily's include_domains, in
    practice) can surface real Facebook/etc. posts, but newspaper3k can't
    parse a body or publish date out of Facebook's JS-rendered markup — the
    generic fetch_and_parse → is_news_article() pipeline would reject every
    one of these for lacking a current-month date (verified: Facebook posts
    fetch fine over plain HTTP, but article.text comes back empty and
    article.publish_date is always None). A social post is exactly this same
    problem, already solved: it skips fetch/parse and the date gate entirely,
    treating the search snippet as the post's full text since that's already
    the best content available.

    Facebook Groups without Apify: a facebook.com result whose path contains
    "/groups/" is tagged platform="facebook_group" rather than the generic
    "facebook" a Page result gets — same PLATFORM_VALUE_MAP/PLATFORM_DOMAINS
    entries discovery/services/apify.py's Apify-actor path uses, so a Tavily-
    sourced Group result lands identically downstream (SocialMediaPost.platform
    = "Facebook Group") without needing the facebook-groups-scraper Actor at
    all. See search_api.search_tavily's docstring for what this can and can't
    see on Facebook — indexed Page/public-event/post content only, not a
    Group's comment threads (Tavily is a search index, not a Group crawler;
    use the Apify "facebook_group" provider with meta["fetch_comments"] for
    that layer).
    """
    url      = item.get("url", "")
    domain   = url.split("/")[2].lower().removeprefix("www.") if "://" in url else ""
    platform = _DOMAIN_PLATFORMS.get(domain, default_platform)
    if domain == "facebook.com" and "/groups/" in url:
        platform = "facebook_group"
    return {
        "url":           url,
        "platform":      platform,
        "author":        "",
        "author_handle": "",
        "text":          item.get("snippet", ""),
        "title":         item.get("title", ""),
        "snippet":       item.get("snippet", ""),
        "published_at":  item.get("published_at"),
        "engagement":    {},
        "followers":     0,
        "source_type":   "social",
    }


def _ingest_social_posts(seed: SeedSource, items: list[dict]) -> dict:
    """
    Ingest social posts (from a SOCIAL seed) directly into ParsedArticles.

    Social posts arrive fully-formed from Apify, so they skip the fetch/parse
    pipeline entirely — each is materialised via fetcher.social_ingest, which
    also runs dedup, indexing, alerts, matching, and the platform bridge.

    The seed's keyword_filter narrows a broad platform search — EXCEPT for
    org-driven seeds (meta {"from_orgs": true}), where the search already targets
    the active orgs' keywords and capture is gated by the bridge; applying the
    seed filter there would wrongly drop posts found via other org keywords.
    Returns the same summary shape as _store_discovered_urls so the task result
    is uniform across source types.
    """
    from_orgs       = bool((seed.meta or {}).get("from_orgs"))
    keywords        = [] if from_orgs else seed.keywords
    new             = 0
    skipped_keyword = 0
    skipped_existing = 0

    for item in items:
        if not _matches_keywords(item, keywords):
            skipped_keyword += 1
            continue

        article = ingest_social_post(seed, item)
        if article is None:
            skipped_existing += 1
        else:
            new += 1

    return {
        "attempted":         len(items),
        "new":               new,
        "skipped_duplicate": skipped_existing,
        "skipped_keyword":   skipped_keyword,
    }


# ── Task 1 — single seed ──────────────────────────────────────────────────────

# ── Queued-seed lock ──────────────────────────────────────────────────────────
#
# run_all_seeds fires every 5 minutes and enqueues every seed whose
# last_crawled_at is old enough. last_crawled_at is only stamped when the task
# actually *runs*, so whenever the worker queue is backed up the same seed was
# enqueued again on every tick. On 2026-11-26 the queue held 91k
# run_seed_discovery tasks for 789 seeds (up to 221 copies each); every copy
# made a real search/API call. That burned both Tavily accounts' monthly
# credits in five days and hammered SearXNG/Apify/Serper.
#
# The fix: a Redis key per seed, set (NX) when the seed is enqueued and deleted
# when its task finishes. While the key exists the seed is not enqueued again.
# The key has a TTL so a task lost to a worker crash can't block its seed
# forever. Any Redis error fails open (dispatch as before) — the crawler must
# never stop crawling because the lock store is unavailable.

SEED_QUEUE_LOCK_PREFIX = "media_monitor:seed_queued:"
SEED_QUEUE_LOCK_MIN_TTL = 6 * 3600   # seconds


def _lock_redis():
    """Redis client for the lock, or None when the lock is disabled
    (SEED_QUEUE_LOCK_REDIS_URL = "" — the test settings do this so tests never
    touch the live broker)."""
    import redis
    from django.conf import settings
    url = getattr(settings, "SEED_QUEUE_LOCK_REDIS_URL", settings.CELERY_BROKER_URL)
    if not url:
        return None
    return redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


def _seed_queue_lock_ttl(seed) -> int:
    return max(SEED_QUEUE_LOCK_MIN_TTL, int(seed.crawl_interval or 0) * 60)


def _claim_seed_queue_lock(seed) -> bool:
    """True if this seed may be enqueued now (no copy of it is already waiting)."""
    try:
        r = _lock_redis()
        if r is None:
            return True
        return bool(r.set(f"{SEED_QUEUE_LOCK_PREFIX}{seed.pk}", "1",
                          nx=True, ex=_seed_queue_lock_ttl(seed)))
    except Exception:
        logger.warning("seed queue lock unavailable; dispatching seed %d without it",
                       seed.pk, exc_info=True)
        return True


def _release_seed_queue_lock(seed_id: int) -> None:
    try:
        r = _lock_redis()
        if r is not None:
            r.delete(f"{SEED_QUEUE_LOCK_PREFIX}{seed_id}")
    except Exception:
        logger.warning("could not release seed queue lock for seed %d", seed_id, exc_info=True)


@shared_task(
    bind=True,
    name="discovery.run_seed_discovery",
    max_retries=3,
    default_retry_delay=60,   # seconds between retries
)
def run_seed_discovery(self, seed_id: int) -> dict:
    """Celery entry point: runs _run_seed_discovery, then frees the seed's
    queued-lock so run_all_seeds can enqueue it again when it is next due.
    The lock is kept while a retry is pending, so the retry is the only copy."""
    from celery.exceptions import Retry
    retrying = False
    try:
        return _run_seed_discovery(self, seed_id)
    except Retry:
        retrying = True
        raise
    finally:
        if not retrying:
            _release_seed_queue_lock(seed_id)


def _run_seed_discovery(self, seed_id: int) -> dict:
    """
    Run the full discovery pipeline for one SeedSource.

    Steps:
      1. Load the SeedSource (bail early if missing or inactive)
      2. Call run_discovery(seed) → list of raw article dicts
      3. Filter by keywords, dedup, bulk-insert DiscoveredURLs
      4. Stamp seed.last_crawled_at

    Args:
        seed_id: Primary key of the SeedSource to crawl.

    Returns:
        Summary dict: {seed_id, seed_name, attempted, new,
                       skipped_duplicate, skipped_keyword, status}
    """

    # ── Load seed ──────────────────────────────────────────────────────────
    try:
        seed = SeedSource.objects.get(pk=seed_id, is_active=True)
    except SeedSource.DoesNotExist:
        logger.warning("run_seed_discovery: SeedSource %d not found or inactive", seed_id)
        return {"seed_id": seed_id, "status": "skipped_inactive"}

    if _seed_org_deactivated(seed):
        logger.info("run_seed_discovery: seed %d belongs to a deactivated organisation", seed_id)
        return {"seed_id": seed_id, "status": "skipped_org_deactivated"}

    logger.info("run_seed_discovery START seed=%d (%s)", seed_id, seed.name)

    # ── Discover ───────────────────────────────────────────────────────────
    try:
        items = run_discovery(seed)
    except Exception as exc:
        logger.exception("run_seed_discovery: discovery failed for seed %d", seed_id)
        raise self.retry(exc=exc)

    # ── Store ──────────────────────────────────────────────────────────────
    # Social posts arrive fully-formed and are materialised directly into
    # ParsedArticles; every other source type stores PENDING DiscoveredURLs for
    # the fetcher to pick up. A search_api seed can opt into the same
    # fully-formed path via meta["ingest_as_social"] — see
    # _search_result_to_social_post's docstring for why (Facebook et al.
    # reached via search results hit the exact same "no parseable date/body"
    # problem native social posts do, so they need the same bypass).
    if seed.source_type == SourceType.SOCIAL:
        summary = _ingest_social_posts(seed, items)
    elif seed.source_type == SourceType.SEARCH_API and (seed.meta or {}).get("ingest_as_social"):
        default_platform = (seed.meta or {}).get("platform", "facebook")
        group_urls = (seed.meta or {}).get("group_urls")
        filtered_items = items
        if group_urls:
            filtered_items = [i for i in items if _matches_group_urls(i.get("url", ""), group_urls)]
            logger.info(
                "run_seed_discovery: seed=%d group_urls filter kept %d/%d result(s)",
                seed_id, len(filtered_items), len(items),
            )
        social_items = [_search_result_to_social_post(item, default_platform) for item in filtered_items]
        summary = _ingest_social_posts(seed, social_items)
    else:
        summary = _store_discovered_urls(seed, items)

    # ── Stamp ──────────────────────────────────────────────────────────────
    seed.mark_crawled()

    result = {
        "seed_id":           seed_id,
        "seed_name":         seed.name,
        "status":            "ok",
        **summary,
    }
    logger.info("run_seed_discovery END seed=%d — %s", seed_id, result)
    return result


# ── Task 2 — all seeds ────────────────────────────────────────────────────────

def _deactivated_org_ids() -> set[str]:
    """Platform organisations that staff have deactivated (archived).

    Seeds created for one organisation carry meta["organization_id"]; those are
    skipped while the organisation is deactivated and pick up again on their own
    once it is reactivated. Seeds for an organisation that no longer exists are
    left alone here.
    """
    from platform_sync.models import Organization
    try:
        return {str(pk) for pk in Organization.objects.filter(status="inactive").values_list("id", flat=True)}
    except Exception:
        logger.exception("could not read deactivated organisations; running every seed")
        return set()


def _seed_org_deactivated(seed, deactivated=None) -> bool:
    org_id = (seed.meta or {}).get("organization_id")
    if not org_id:
        return False
    if deactivated is None:
        deactivated = _deactivated_org_ids()
    return str(org_id) in deactivated


@shared_task(name="discovery.run_all_seeds")
def run_all_seeds() -> dict:
    """
    Periodic task that fans out run_seed_discovery for every active seed
    that is due for a crawl.

    Meant to run every 5 minutes via django-celery-beat.
    Each individual seed controls its own cadence via crawl_interval.

    Returns:
        {"dispatched": [seed_ids ...], "total": N}
    """
    dispatched = []
    deactivated = _deactivated_org_ids()

    for seed in SeedSource.objects.filter(is_active=True).exclude(crawl_interval=0):
        if _seed_org_deactivated(seed, deactivated):
            continue
        if seed.is_due:
            if not _claim_seed_queue_lock(seed):
                continue   # a copy of this seed is already waiting in the queue
            run_seed_discovery.delay(seed.pk)
            dispatched.append(seed.pk)
            logger.info("run_all_seeds: dispatched seed=%d (%s)", seed.pk, seed.name)

    logger.info("run_all_seeds: %d task(s) dispatched", len(dispatched))
    return {"dispatched": dispatched, "total": len(dispatched)}


# ── Task 3 — LLM search-query refinement ────────────────────────────────────
#
# Reads each org's existing searxng search_api seeds + how they've actually
# performed (discovered / pushed-to-platform / relevancy), asks
# query_planner.plan_queries() for a refreshed set of narrow queries, and
# creates any that don't already exist as new SeedSources.
#
# Deliberately does NOT deactivate or delete existing seeds automatically —
# auto-pruning production monitoring sources without a human looking at the
# performance numbers first is a bigger blast radius than this task should
# have. It surfaces the data (via the returned summary / logs); pruning
# stale seeds is a manual call, same as reviewing any other seed in admin.

def _gather_org_context(org) -> dict:
    """Shape one platform_sync Organization's keywords/competitors for the planner."""
    from platform_sync.models import Competitor, Keyword

    keywords = Keyword.objects.filter(organization=org)
    return {
        "name": org.name,
        "industry": org.industry,  # used by geo_context_planner; harmless extra key for query_planner
        "country": org.country,    # ditto
        "brand_keywords": list(keywords.filter(category="brand").values_list("keyword", flat=True)),
        "personnel": list(keywords.filter(category="personnel").values_list("keyword", flat=True)),
        "competitors": list(Competitor.objects.filter(organization=org).values_list("name", flat=True)),
    }


def _gather_seed_performance(seed: SeedSource) -> dict:
    """
    Summarise one searxng SeedSource's track record for the planner's feedback
    loop. "discovered" is already post local-keyword-filter (every stored
    DiscoveredURL already passed _matches_keywords at discovery time) —
    what matters most for the planner is how many of those actually made it
    to the platform with a real relevancy score.
    """
    from platform_sync.models import OnlineArticle

    urls = list(seed.discovered_urls.values_list("url", flat=True))
    pushed_qs = OnlineArticle.objects.filter(url__in=urls) if urls else OnlineArticle.objects.none()
    avg_relevancy = pushed_qs.aggregate(avg=Avg("relevancy"))["avg"] or 0

    return {
        "query":         (seed.meta or {}).get("query", ""),
        "discovered":    len(urls),
        "pushed":        pushed_qs.count(),
        "avg_relevancy": round(avg_relevancy, 1),
    }


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


@shared_task(name="discovery.refine_search_queries")
def refine_search_queries(org_name: str | None = None, apply: bool = False) -> dict:
    """
    Run the LLM query planner for one org (or every org with an existing
    searxng seed, if org_name is omitted) and optionally create new
    SeedSources for whatever it proposes.

    Args:
        org_name: Exact Organization.name to refine, or None for all orgs
                   that currently have at least one provider="searxng"
                   search_api seed.
        apply:     If False (default — safe for manual/dry-run calls), only
                   returns what the planner proposed without touching the
                   database. If True (used by the scheduled periodic task),
                   creates a SeedSource for each proposed query that doesn't
                   already exist (matched on the placeholder URL derived
                   from org + query text, so re-running never duplicates).

    Returns:
        {"orgs": [{"org": name, "proposed": [...], "created": [seed_ids]}]}
    """
    from platform_sync.models import Organization

    seeds_qs = SeedSource.objects.filter(
        source_type=SourceType.SEARCH_API, meta__provider="searxng",
    ).exclude(meta__planned_by="geo_context_ai")  # keep the two planners' feedback loops separate

    if org_name:
        orgs = list(Organization.objects.filter(name=org_name))
        if not orgs:
            logger.warning("refine_search_queries: no organisation named '%s'", org_name)
            return {"orgs": []}
    else:
        org_ids = {s.meta.get("organization_id") for s in seeds_qs if s.meta.get("organization_id")}
        # Deactivated (archived) organisations get no AI query planning.
        orgs = list(Organization.objects.filter(id__in=org_ids, status="active"))

    results = []
    for org in orgs:
        org_context = _gather_org_context(org)
        org_seeds = [s for s in seeds_qs if s.meta.get("organization_id") == str(org.id)]
        performance_context = [_gather_seed_performance(s) for s in org_seeds]

        proposed = plan_queries(org_context, performance_context)
        created = []

        if apply:
            exclude_pattern = next(
                (s.meta.get("exclude_url_pattern") for s in org_seeds if s.meta.get("exclude_url_pattern")),
                None,
            )
            for q in proposed:
                slug = _slugify(f"{org.name}-{q['query']}")
                url = f"https://searxng.search/{slug}-{hashlib.sha256(q['query'].encode()).hexdigest()[:8]}"
                seed, was_created = SeedSource.objects.get_or_create(
                    url=url,
                    defaults=dict(
                        name=f"SearXNG — {org.name} — {q['query'][:60]}",
                        source_type=SourceType.SEARCH_API,
                        is_active=True,
                        crawl_interval=240,
                        keyword_filter=", ".join(q["keyword_filter"]) or q["query"],
                        meta={
                            "provider":            "searxng",
                            "query":               q["query"],
                            "count":               20,
                            "categories":          "general",
                            "time_range":          "month",
                            "exclude_url_pattern": exclude_pattern,
                            "organization_id":     str(org.id),
                            "planned_by":          "query_planner",
                            "rationale":           q["rationale"],
                        },
                    ),
                )
                if was_created:
                    created.append(seed.id)
                    logger.info("refine_search_queries: created seed=%d for '%s': %r",
                                seed.id, org.name, q["query"])

        results.append({"org": org.name, "proposed": proposed, "created": created})

    return {"orgs": results}


# ── Task 4 — geopolitical/regional context search-query planning ───────────
#
# Sibling to refine_search_queries above, same shape and same safety
# posture (dry-run by default, never prunes existing seeds, idempotent
# get_or_create keyed off a hash of org+query), but backed by
# geo_context_planner.plan_geo_context_queries instead of query_planner.
# plan_queries — this planner reasons about the org's *surroundings*
# (country/industry/region) rather than its own name, catching coverage a
# brand-name query would never match: a neighbouring country's export
# policy shift, a regional currency crisis, a trade-bloc regulatory change.
#
# Kept as a separate task (not folded into refine_search_queries) so the two
# planners' cadences, cost, and feedback loops stay independent — see the
# meta__planned_by="geo_context_ai" exclusion added to refine_search_queries
# above. Intended cadence: weekly (see setup_beat.py) — geopolitical context
# doesn't shift hour to hour the way brand mentions do, and each run costs a
# small Haiku call per org, not free.

@shared_task(name="discovery.refine_geo_context_queries")
def refine_geo_context_queries(org_name: str | None = None, apply: bool = False) -> dict:
    """
    Run the geo-context planner for one org (or every org that currently has
    at least one meta__planned_by="geo_context_ai" seed, if org_name is
    omitted — so a brand-new org needs one explicit org_name=... bootstrap
    run before it's picked up automatically, same bootstrap requirement as
    refine_search_queries) and optionally create new SeedSources for
    whatever it proposes.

    Args:
        org_name: Exact Organization.name to refine, or None for every org
                   with an existing geo-context seed.
        apply:     If False (default), only returns what the planner
                   proposed without touching the database. If True, creates
                   a SeedSource for each proposed query that doesn't already
                   exist (matched on a placeholder URL derived from org +
                   query text, so re-running never duplicates).

    Returns:
        {"orgs": [{"org": name, "proposed": [...], "created": [seed_ids]}]}
    """
    from platform_sync.models import Organization

    seeds_qs = SeedSource.objects.filter(
        source_type=SourceType.SEARCH_API, meta__planned_by="geo_context_ai",
    )

    if org_name:
        orgs = list(Organization.objects.filter(name=org_name))
        if not orgs:
            logger.warning("refine_geo_context_queries: no organisation named '%s'", org_name)
            return {"orgs": []}
    else:
        org_ids = {s.meta.get("organization_id") for s in seeds_qs if s.meta.get("organization_id")}
        # Deactivated (archived) organisations get no AI query planning.
        orgs = list(Organization.objects.filter(id__in=org_ids, status="active"))

    results = []
    for i, org in enumerate(orgs):
        if i > 0:
            # Groq's free tier rate-limits back-to-back requests — confirmed
            # live 2026-08-28: running all 8 orgs with no pacing hit 429 on
            # 6 of them. 15s keeps every org's plan_geo_context_queries call
            # under that limit; worth revisiting if the org count grows large
            # enough to bump into CELERY_TASK_SOFT_TIME_LIMIT (240s).
            time.sleep(15)

        org_context = _gather_org_context(org)
        org_seeds = [s for s in seeds_qs if s.meta.get("organization_id") == str(org.id)]
        performance_context = [_gather_seed_performance(s) for s in org_seeds]

        proposed = plan_geo_context_queries(org_context, performance_context)
        created = []

        if apply:
            for q in proposed:
                slug = _slugify(f"{org.name}-geo-{q['query']}")
                url = f"https://searxng.search/{slug}-{hashlib.sha256(q['query'].encode()).hexdigest()[:8]}"
                seed, was_created = SeedSource.objects.get_or_create(
                    url=url,
                    defaults=dict(
                        name=f"SearXNG — Geo — {org.name} — {q['query'][:60]}",
                        source_type=SourceType.SEARCH_API,
                        is_active=True,
                        # Longer interval than brand seeds (query_planner's default 240) —
                        # regional/geopolitical coverage doesn't need re-checking as often
                        # as direct brand mentions do.
                        crawl_interval=360,
                        keyword_filter=", ".join(q["keyword_filter"]) or q["query"],
                        meta={
                            "provider":            "searxng",
                            "query":               q["query"],
                            "count":               20,
                            "categories":          "general",
                            "time_range":          "month",
                            "organization_id":     str(org.id),
                            "planned_by":          "geo_context_ai",
                            "rationale":           q["rationale"],
                            "source_url":          q.get("source_url", ""),
                        },
                    ),
                )
                if was_created:
                    created.append(seed.id)
                    logger.info("refine_geo_context_queries: created seed=%d for '%s': %r",
                                seed.id, org.name, q["query"])

        results.append({"org": org.name, "proposed": proposed, "created": created})

    return {"orgs": results}