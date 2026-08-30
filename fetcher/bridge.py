"""
fetcher/bridge.py
──────────────────
Push parsed crawler articles into the media-monitoring **platform**.

Two entry points, both called at the end of fetcher.services.parse_page():

  push_to_platform(parsed_article) -> list[OnlineArticle]
      For each active Organization, match the article against the org's keywords
      and, on a hit, create an OnlineArticle (the org's own coverage).

  push_competitor_to_platform(parsed_article) -> list[CompetitorArticle]
      For each Competitor of each active Organization, match the article against
      Competitor.match_terms() and, on a hit, create a CompetitorArticle.

Routing/DB selection is transparent: in production these models are routed to the
shared 'platform' database; in dev/test they live in the default DB. See
platform_sync.routers.PlatformRouter.

Capture decision: an article is linked to an org when one of its tracked terms
appears in the title or body (case-insensitive). The stored relevancy, however,
is computed with the platform's own 0–100 scorer (fetcher/relevancy.py, vendored
from monitor/relevancy.py) over the headline + summary — so crawler-written
coverage ranks identically to coverage the platform ingests itself.

Existing coverage is never duplicated — (organization, url) is checked first.
"""
import logging
import re

from django.conf import settings
from django.utils import timezone

from fetcher.online_metrics import calculate_online_ave
from fetcher.relevancy import compute_relevancy
from platform_sync.models import (
    CompetitorArticle,
    OnlineArticle,
    Organization,
    SocialMediaPost,
)

logger = logging.getLogger(__name__)

VALID_SENTIMENTS = {"positive", "negative", "neutral", "mixed"}

# Geofence: only push articles fetcher/country.py resolved to the ORG'S OWN
# home country, to Botswana (Social Light's own base — always contextually
# relevant), or where it couldn't resolve a specific country at all
# ("International" — see fetcher/country.py's docstring, its guaranteed
# no-match fallback).
# Added 2026-08-30 after a full-org search backfill filled every org with
# false-positive matches on short/generic keywords (Botswana Oil's "BOL"/
# "BERA" pulling in a Sudanese basketball player, a Belgian athlete, a crypto
# token; Launch Comms' "BPC"/"NESC" pulling in Indian esports, peptide
# supplements, Congolese banking) — none of that carried country="Botswana".
# First applied as a flat Botswana-only filter for every org, which also
# silently gutted genuinely good coverage for non-Botswana clients (US
# Embassy Ghana's real Ghana political coverage, L'Oréal South Africa's real
# brand coverage). Loosened same day to be per-org instead, using
# Organization.country (already on the model) — e.g. US Embassy Ghana keeps
# "Ghana"+"Botswana"+"International", Botswana Oil keeps just
# "Botswana"+"International" (its own country is Botswana already).
def _passes_geofence(country: str, org) -> bool:
    allowed = {"Botswana", "International"}
    org_country = (getattr(org, "country", "") or "").strip()
    if org_country:
        allowed.add(org_country)
    return (country or "").strip() in allowed

# Map the crawler's internal platform key → the value the platform stores in
# SocialMediaPost.platform (note: X is stored as "Twitter"). Unknown → "Other".
PLATFORM_VALUE_MAP = {
    "x":              "Twitter",
    "twitter":        "Twitter",
    "facebook":       "Facebook",
    "instagram":      "Instagram",
    "linkedin":       "LinkedIn",
    "youtube":        "YouTube",
    "tiktok":         "TikTok",
    "facebook_group": "Facebook Group",
}


def _social_ave(reach: int) -> float:
    """
    Advertising Value Equivalent for a social post: AVE = reach * AVE_RATE.
    reach is the page/author follower count; AVE_RATE (settings.CRAWLER["AVE_RATE"],
    default 0.35) mirrors the rate the platform's own social data uses. Computed
    in the background so social coverage carries an AVE without manual entry.
    """
    rate = settings.CRAWLER.get("AVE_RATE", 0.35)
    return round(reach * rate, 2)


def _resolve_sentiment(parsed_article) -> str:
    """Pull sentiment from the article's NLP signals, defaulting to 'neutral'."""
    sentiment = (parsed_article.signals or {}).get("sentiment", "neutral")
    return sentiment if sentiment in VALID_SENTIMENTS else "neutral"


def _published_date(parsed_article):
    """OnlineArticle.date_published is required; fall back to today when unknown."""
    published = parsed_article.published_at
    return published.date() if published else timezone.now().date()


def _matched_terms(terms, title: str, body: str) -> list:
    """
    Return the original-cased terms found (case-insensitively, on a word
    boundary) in title or body.

    Word-boundary, not plain substring: a naive `needle in haystack` check
    means a short keyword silently matches inside an unrelated longer word —
    confirmed live: Launch Comms' keyword "NESC" was matching every post
    mentioning UNESCO, misattributing L'Oréal-UNESCO content to BPC. Several
    other orgs carry equally short, equally exploitable terms (e.g. Botswana
    Oil's "BOL", which collides with "bolt"/"symbol"/etc.) — \b makes the
    match require the term to stand on its own, not sit inside a longer word.
    """
    haystack = f"{title}\n{body}"
    matched = []
    for term in terms:
        needle = term.strip()
        if not needle:
            continue
        pattern = r"\b" + re.escape(needle.lower()) + r"\b"
        if re.search(pattern, haystack):
            matched.append(term)
    return matched


def push_to_platform(parsed_article) -> list:
    """
    Create OnlineArticle rows for every active organisation whose keywords match
    this article. Returns the list of newly created OnlineArticle instances.
    """
    created: list = []

    title = (parsed_article.title or "").lower()
    body = (parsed_article.body_text or "").lower()
    if not title and not body:
        return created

    url = parsed_article.url
    sentiment = _resolve_sentiment(parsed_article)
    date_published = _published_date(parsed_article)
    source = (parsed_article.source_domain or "")[:200]
    country = (parsed_article.country or "")[:100]

    for org in Organization.objects.filter(status="active"):
        if not _passes_geofence(country, org):
            continue

        keywords = list(org.keywords.all())
        matched = _matched_terms([kw.keyword for kw in keywords], title, body)
        if not matched:
            continue

        if OnlineArticle.objects.filter(organization=org, url=url).exists():
            continue

        # Score on headline + summary with the platform's own 0–100 scorer so
        # crawler coverage ranks like platform-ingested coverage. Competitors
        # count toward relevancy too (a competitor mention is relevant coverage).
        competitors = list(org.competitors.all())
        relevancy = compute_relevancy(
            parsed_article.title, parsed_article.summary,
            keywords=keywords, competitors=competitors,
        )

        article = OnlineArticle.objects.create(
            organization=org,
            source=source,
            headline=parsed_article.title or "",
            summary=parsed_article.summary or "",
            url=url[:2000],
            date_published=date_published,
            country=country,
            sentiment=sentiment,
            coverage="Earned",
            relevancy=relevancy,
            ave=calculate_online_ave(source or url, sentiment),
        )
        logger.info(
            "Bridge: OnlineArticle for org '%s' from %s (relevancy=%.2f, ave=%s, terms=%s)",
            org.name, url, relevancy, article.ave, matched,
        )
        created.append(article)

    return created


def push_article_for_org(parsed_article, org, coverage: str = "Earned"):
    """
    Force-create an OnlineArticle for ONE specific organisation, bypassing keyword
    matching. Used for curated / manual back-fill (e.g. `ingest_urls`), where the
    operator has already decided the article is about the org — the curation IS the
    match, so this does not depend on the org's keywords (which may be missing,
    contaminated, or simply absent from the article body).

    Relevancy is still scored the same way (0 if no tracked term appears in the
    headline/summary — consistent with the platform's own scorer). Dedup on
    (organization, url). Returns the new OnlineArticle, or None if it already
    existed. Never raises.
    """
    url = parsed_article.url
    if not url:
        return None
    if OnlineArticle.objects.filter(organization=org, url=url).exists():
        return None

    keywords = list(org.keywords.all())
    competitors = list(org.competitors.all())
    relevancy = compute_relevancy(
        parsed_article.title, parsed_article.summary,
        keywords=keywords, competitors=competitors,
    )

    source = (parsed_article.source_domain or "")[:200]
    sentiment = _resolve_sentiment(parsed_article)
    article = OnlineArticle.objects.create(
        organization=org,
        source=source,
        headline=parsed_article.title or "",
        summary=parsed_article.summary or "",
        url=url[:2000],
        date_published=_published_date(parsed_article),
        country=(parsed_article.country or "")[:100],
        sentiment=sentiment,
        coverage=coverage,
        relevancy=relevancy,
        ave=calculate_online_ave(source or url, sentiment),
    )
    logger.info(
        "Bridge: forced OnlineArticle for org '%s' from %s (relevancy=%.2f, ave=%s)",
        org.name, url, relevancy, article.ave,
    )
    return article


def push_competitor_to_platform(parsed_article) -> list:
    """
    Create CompetitorArticle rows for every competitor (of an active org) whose
    match_terms() appear in this article. Returns the new CompetitorArticles.
    """
    created: list = []

    title = (parsed_article.title or "").lower()
    body = (parsed_article.body_text or "").lower()
    if not title and not body:
        return created

    url = parsed_article.url
    sentiment = _resolve_sentiment(parsed_article)
    date_published = _published_date(parsed_article)
    source = (parsed_article.source_domain or "")[:200]
    country = (parsed_article.country or "")[:100]

    for org in Organization.objects.filter(status="active"):
        if not _passes_geofence(country, org):
            continue

        for competitor in org.competitors.all():
            matched = _matched_terms(competitor.match_terms(), title, body)
            if not matched:
                continue

            if CompetitorArticle.objects.filter(
                organization=org, competitor=competitor, url=url
            ).exists():
                continue

            article = CompetitorArticle.objects.create(
                organization=org,
                competitor=competitor,
                company_name=competitor.name[:200],
                headline=parsed_article.title or "",
                summary=parsed_article.summary or "",
                url=url[:2000],
                source=source,
                date_published=date_published,
                country=country,
                sentiment=sentiment,
                matched_keywords=", ".join(matched)[:300],
                ave=calculate_online_ave(source or url, sentiment),
            )
            logger.info(
                "Bridge: CompetitorArticle for competitor '%s' (org '%s') from %s (ave=%s, terms=%s)",
                competitor.name, org.name, url, article.ave, matched,
            )
            created.append(article)

    return created


def push_social_to_platform(parsed_article) -> list:
    """
    Create SocialMediaPost rows for every active organisation whose keywords match
    this social post. The platform lists these under 'Social Media Posts' (distinct
    from OnlineArticle), so crawler-captured social mentions must land here.

    Mirrors push_to_platform's matching/relevancy, but writes SocialMediaPost and
    maps the post's platform to the value the platform stores. Returns the list of
    newly created SocialMediaPost instances.
    """
    created: list = []

    title = (parsed_article.title or "").lower()
    body = (parsed_article.body_text or "").lower()
    if not title and not body:
        return created

    signals = parsed_article.signals or {}
    platform_key = (signals.get("platform") or "").lower()
    platform_value = PLATFORM_VALUE_MAP.get(platform_key, "Other")
    page_name = (parsed_article.author or "")

    # reach = author/page follower count (audience); ave is auto-computed from it.
    # Reactions/comments/shares remain in signals.engagement for reference.
    try:
        reach = int(signals.get("followers") or 0)
    except (TypeError, ValueError):
        reach = 0
    ave = _social_ave(reach)

    url = parsed_article.url
    sentiment = _resolve_sentiment(parsed_article)
    date_published = _published_date(parsed_article)
    # Social posts carry no country of their own; attribute to the monitored org's.
    article_country = (parsed_article.country or "")[:100]

    for org in Organization.objects.filter(status="active"):
        if not _passes_geofence(article_country, org):
            continue

        keywords = list(org.keywords.all())
        matched = _matched_terms([kw.keyword for kw in keywords], title, body)
        if not matched:
            continue

        if SocialMediaPost.objects.filter(organization=org, url=url).exists():
            continue

        competitors = list(org.competitors.all())
        relevancy = compute_relevancy(
            parsed_article.title, parsed_article.summary,
            keywords=keywords, competitors=competitors,
        )

        # A Group comment is commentary on a post, not a headline in its own
        # right — tag it in the title so it reads distinctly from the
        # group's own posts (and from Page posts) in the platform's list.
        headline = parsed_article.title or ""
        if signals.get("is_comment") and not headline.startswith("[Comment]"):
            headline = f"[Comment] {headline}".strip()

        post = SocialMediaPost.objects.create(
            organization=org,
            platform=platform_value,
            page_name=page_name,
            headline=headline,
            summary=parsed_article.summary or "",
            url=url[:2000],
            date_published=date_published,
            country=article_country or (org.country or "")[:100],
            sentiment=sentiment,
            relevancy=relevancy,
            reach=reach,
            ave=ave,
        )
        logger.info(
            "Bridge: SocialMediaPost (%s) for org '%s' from %s (relevancy=%.2f, terms=%s)",
            platform_value, org.name, url, relevancy, matched,
        )
        created.append(post)

    return created
