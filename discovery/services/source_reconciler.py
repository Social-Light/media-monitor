"""
discovery/services/source_reconciler.py
──────────────────────────────────────────
Finds and ingests the full original article for a social-media post that
came from a tracked print/online outlet's own social page.

Problem this solves: an outlet's Facebook Page (e.g. Mmegi's) posts a short
teaser/caption linking to a story that actually lives on the outlet's own
website (or in its print edition). Ingested as-is (fetcher/social_ingest.py),
that post becomes a SocialMediaPost carrying only the FB caption — often a
fragment, sometimes missing the byline, most of the body, or even the real
headline. The underlying story deserves to be captured as real coverage too,
in full, the same way the crawler would capture it had it found the outlet's
website directly — "so it fully reflects" the actual reporting, not just the
social teaser.

Two-step, same search-then-reason shape as query_planner.py /
geo_context_planner.py:
  1. Search — restrict an existing search_api provider (SearXNG by default,
     free/self-hosted — see search_api.py's module docstring) to the
     outlet's own configured website domain(s), using a query derived from
     the social post's own text.
  2. Reason — hand the post + candidate results to source_reconciler_ai's
     LLM judge, which decides whether any candidate is genuinely the same
     underlying story (see that module for the grounding/precision
     discipline — a wrong match is worse than no match here, since it would
     misattribute one story's full text to a different post).

On a confident match, the matched URL is run through the exact same
fetch_and_parse() pipeline as any other discovered URL — dedup, NLP,
relevancy, country detection, is_news_article(), the platform bridge — so
the resulting coverage (a real OnlineArticle/CompetitorArticle) is
indistinguishable from anything the crawler discovered on its own, and gets
the platform's normal AI relevancy/sentiment treatment rather than any
hand-rolled score. The two ParsedArticles are cross-referenced in
ParsedArticle.signals for traceability — deliberately crawler-DB-only
bookkeeping, NOT a new field/migration on the shared platform DB (see
platform_sync's mirror models: they must match the platform schema exactly,
and this feature doesn't need a platform-side change to be useful).

Print reconciliation (searching an outlet's e-paper/print archive, e.g. via
article-extractor's OCR endpoint — see the agreed-but-unimplemented OCR
fallback plan) is a natural Phase 2 for this same entry point but is not
built here: it needs the same per-outlet provisioning gap that plan already
flagged (mapping a platform Organization to article-extractor's own
Organisation id) sorted out first. `_search_outlet` below only ever searches
the web.

Opt-in, per seed: only seeds whose meta explicitly asks for this run any of
it — most social seeds are personal/executive brand mentions, not an
outlet's own page, and reconciliation would be wasted search+LLM cost on
those. Gated further at the call site (fetcher/social_ingest.py): even on an
opted-in seed, this only runs for a post that push_social_to_platform()
already matched to at least one tracked Organization — the real relevance
gate — not on every post an unfiltered outlet-page seed captures (a
newspaper's own page posts its entire daily output, most of it irrelevant to
any org being tracked). Meta keys, set on the SOCIAL (or search_api
ingest_as_social) seed for an outlet's own page:

    reconcile_source     (bool, required)   — opt in to this feature at all.
    outlet_domains        (list[str], required) — the outlet's real website
                           domain(s), e.g. ["mmegi.bw"]. Matching is
                           host-suffix based (a result on
                           "www.mmegi.bw" or "news.mmegi.bw" both count).
    reconcile_provider    (str, optional)   — which search_api provider to
                           use for the domain-restricted search: "searxng"
                           (default, free/self-hosted), "tavily", "serper",
                           "google", or "bing". See search_api.py.

Fails open like every other AI-adjacent module in this codebase: any missing
config, a search/LLM outage, or no confident match just means nothing is
reconciled this run — the original social post is already safely ingested
regardless of any of this, this only ever adds to it.
"""
import logging
import re
from urllib.parse import urlparse

from core.models import URLStatusChoices
from discovery.models import DiscoveredURL
from discovery.services.search_api import search
from discovery.services.source_reconciler_ai import pick_matching_article
from fetcher.models import ParsedArticle

logger = logging.getLogger(__name__)

# One search per configured outlet domain, capped this low per domain — this
# runs once per matching social post, on top of whatever else that post's
# ingest already costs, so it stays cheap even for a high-volume Page.
MAX_CANDIDATES_PER_DOMAIN = 5

# A post whose own text is already this long is treated as already
# substantially reflecting the story (some Pages do paste full text) — not
# worth spending a search + LLM call to go find a fuller version.
SKIP_IF_TEXT_LONGER_THAN = 600

_URL_RE = re.compile(r"https?://\S+")
_HASHTAG_RE = re.compile(r"#(\w+)")
# Common pictographic/symbol ranges Facebook captions are full of — stripped
# so they don't dilute the search query. Not exhaustive of all of Unicode's
# emoji ranges; good enough to clean the common case without touching
# accented letters in real names (unlike a naive "drop all non-ASCII").
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]+"
)


def _clean_text(text: str) -> str:
    text = _URL_RE.sub("", text or "")
    text = _HASHTAG_RE.sub(r"\1", text)
    text = _EMOJI_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _build_query(post: dict) -> str:
    """
    Derive a short, distinctive search phrase from a noisy social post.

    Prefers post["title"] when present and non-trivial (a search_api result
    reshaped via _search_result_to_social_post can carry a real title); FB
    posts from apify usually don't, so the fallback takes the first
    sentence-ish chunk of the cleaned caption — in practice the part before
    hashtags/CTAs, and often the headline itself or a close paraphrase of it.
    """
    title = _clean_text(post.get("title", "") or "")
    if len(title) >= 12:
        return title[:150]

    text = _clean_text(post.get("text", "") or "")
    if not text:
        return ""
    first_chunk = re.split(r"(?<=[.!?])\s|\n", text, maxsplit=1)[0]
    return first_chunk[:150].strip()


def _url_matches_domain(url: str, domain: str) -> bool:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    domain = domain.lower().strip().removeprefix("www.")
    return bool(domain) and (host == domain or host.endswith("." + domain))


def _domain_restricted_search(query: str, domain: str, provider: str) -> list[dict]:
    """
    Run one search restricted to a single outlet domain, dispatched to
    whichever search_api provider is configured. Tavily has a real
    include_domains parameter (see search_api.search_tavily); every other
    provider here (searxng/serper/google/bing) gets the same effect via a
    "site:" operator appended to the query text, which all of their
    underlying engines understand.
    """
    if provider == "tavily":
        return search(query, provider="tavily", count=MAX_CANDIDATES_PER_DOMAIN,
                       topic="news", include_domains=[domain])
    if provider == "searxng":
        return search(f"{query} site:{domain}", provider="searxng",
                       count=MAX_CANDIDATES_PER_DOMAIN, categories="news", time_range="month")
    return search(f"{query} site:{domain}", provider=provider, count=MAX_CANDIDATES_PER_DOMAIN)


def _search_outlet(query: str, outlet_domains: list[str], provider: str) -> list[dict]:
    """
    Search every configured outlet domain for `query`, returning a deduped
    list of {"url", "title", "snippet"} candidates — verified to actually be
    on one of the configured domains (never trust a provider's own
    domain-restriction blindly; _url_matches_domain re-checks every result).
    """
    candidates: list[dict] = []
    seen: set[str] = set()

    for domain in outlet_domains:
        try:
            results = _domain_restricted_search(query, domain, provider)
        except Exception:
            logger.warning("source_reconciler: search failed for %r on %s", query, domain, exc_info=True)
            continue

        for r in results:
            url = r.get("url", "")
            if not url or url in seen or not _url_matches_domain(url, domain):
                continue
            seen.add(url)
            candidates.append({"url": url, "title": r.get("title", ""), "snippet": r.get("snippet", "")})
            if len(candidates) >= MAX_CANDIDATES_PER_DOMAIN:
                break

    return candidates


def _cross_link(social_article: ParsedArticle, new_article: ParsedArticle, matched_url: str, decision: dict) -> None:
    """Record the link both ways in ParsedArticle.signals — crawler-DB-only
    bookkeeping, see this module's docstring for why nothing is added to the
    shared platform schema for this."""
    social_signals = dict(social_article.signals or {})
    social_signals["reconciled_article_id"] = new_article.pk
    social_signals["reconciled_article_url"] = matched_url
    social_signals["reconciled_confidence"] = decision.get("confidence", "")
    social_article.signals = social_signals
    social_article.save(update_fields=["signals"])

    new_signals = dict(new_article.signals or {})
    new_signals["reconciled_from_social_post_id"] = social_article.pk
    new_signals["reconciled_from_social_post_url"] = (
        social_article.fetched_page.discovered_url.url
    )
    new_article.signals = new_signals
    new_article.save(update_fields=["signals"])


def reconcile_social_post(seed, post: dict, parsed_article: ParsedArticle) -> dict:
    """
    Best-effort: find the full source article for one ingested social post
    and, on a confident match, capture it through the normal crawl pipeline.

    Args:
        seed:           The SOCIAL (or search_api ingest_as_social) SeedSource
                        the post was discovered from — its meta gates and
                        configures this entirely (see module docstring).
        post:           The normalised social-post dict passed to
                        fetcher.social_ingest.ingest_social_post.
        parsed_article: The ParsedArticle ingest_social_post already created
                        for this post — cross-linked on a match, never
                        modified otherwise.

    Returns:
        A summary dict for logging, always with at least {"reconciled": bool,
        "reason": str}; on success also {"matched_url", "confidence",
        "new_article_id"}. Never raises — every failure mode degrades to
        {"reconciled": False, ...}, same discipline as every other AI/search
        module in this codebase.
    """
    meta = seed.meta or {}
    if not meta.get("reconcile_source"):
        return {"reconciled": False, "reason": "not_enabled"}

    outlet_domains = [d.strip() for d in meta.get("outlet_domains", []) if d and d.strip()]
    if not outlet_domains:
        logger.warning("source_reconciler: seed %d has reconcile_source=True but no outlet_domains configured",
                        seed.pk)
        return {"reconciled": False, "reason": "no_outlet_domains"}

    if len(post.get("text", "") or "") > SKIP_IF_TEXT_LONGER_THAN:
        return {"reconciled": False, "reason": "post_already_substantial"}

    query = _build_query(post)
    if not query:
        return {"reconciled": False, "reason": "no_query"}

    provider = meta.get("reconcile_provider", "searxng")
    candidates = _search_outlet(query, outlet_domains, provider)
    if not candidates:
        logger.info("source_reconciler: no candidates for %r on %s", query, outlet_domains)
        return {"reconciled": False, "reason": "no_candidates"}

    decision = pick_matching_article(post, candidates)
    if not decision:
        return {"reconciled": False, "reason": "no_confident_match"}

    matched_url = decision["url"]
    url_hash = DiscoveredURL.hash_url(matched_url)
    existing = DiscoveredURL.objects.filter(url_hash=url_hash).first()

    if existing is not None:
        # This crawler already captured this URL (another seed, an earlier
        # run) — don't re-fetch it, just cross-link if it made it all the way
        # to a ParsedArticle already.
        existing_parsed = ParsedArticle.objects.filter(fetched_page__discovered_url=existing).first()
        if existing_parsed is None:
            return {"reconciled": False, "reason": "already_known_unparsed", "matched_url": matched_url}
        _cross_link(parsed_article, existing_parsed, matched_url, decision)
        logger.info("source_reconciler: matched %s to already-known article %d — linked without re-fetching",
                     post.get("url"), existing_parsed.pk)
        return {"reconciled": True, "matched_url": matched_url, "confidence": decision["confidence"],
                "new_article_id": existing_parsed.pk, "reused_existing": True}

    discovered = DiscoveredURL.objects.create(
        seed=seed,
        url=matched_url,
        title=next((c["title"] for c in candidates if c["url"] == matched_url), "")[:512],
        status=URLStatusChoices.PENDING,
    )

    # Local import: fetcher.services is the general fetch/parse pipeline,
    # pulled in here rather than at module load time purely to keep this
    # module's import graph shallow (matches fetcher/services.py's own
    # pattern of importing its models lazily inside functions).
    from fetcher.services import fetch_and_parse
    result = fetch_and_parse(discovered)
    if result.get("status") != "ok":
        logger.info("source_reconciler: matched %s but fetch/parse failed (%s)",
                     matched_url, result.get("status"))
        return {"reconciled": False, "reason": result.get("status"), "matched_url": matched_url}

    new_article = ParsedArticle.objects.filter(fetched_page__discovered_url=discovered).first()
    if new_article is None:  # pragma: no cover - defensive, fetch_and_parse "ok" implies this exists
        return {"reconciled": False, "reason": "parsed_article_missing", "matched_url": matched_url}

    _cross_link(parsed_article, new_article, matched_url, decision)
    logger.info("source_reconciler: reconciled social post %s -> %s (confidence=%s, article=%d)",
                post.get("url"), matched_url, decision["confidence"], new_article.pk)
    return {"reconciled": True, "matched_url": matched_url, "confidence": decision["confidence"],
            "new_article_id": new_article.pk, "reused_existing": False}
