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
appears in the title or body (case-insensitive). The stored relevancy is
computed with the platform's own 0–100 scorer (fetcher/relevancy.py, vendored
from monitor/relevancy.py) over the headline + summary + body — the same scope
as the capture decision above, so a term that only appears in the body still
scores instead of silently sitting at 0.

Acronym gate: when a match's ONLY matched term(s) are Keyword.is_acronym=True
(a bare short form prone to false-positive collisions, e.g. "EFF"), a
synchronous Groq disambiguation check (fetcher/relevancy_ai.py) runs BEFORE
the row is created — see _passes_acronym_check(). A rejected match is never
created at all, rather than created and left for the platform's scheduled
post-hoc relevancy_ai pass to hide later. Ordinary (non-acronym-only) matches
are unaffected and keep going through that scheduled pass as before.

Existing coverage is never duplicated — (organization, url) is checked first.
"""
import logging
import re

from django.conf import settings
from django.utils import timezone

from fetcher.online_metrics import calculate_online_ave, estimate_online_reach
from fetcher.social_metrics import estimate_social_reach
from fetcher.relevancy import compute_relevancy
from fetcher.relevancy_ai import disambiguate_acronym_match
from fetcher.summary import build_summary, fix_mojibake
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
# Scope: push_to_platform (OnlineArticle) and push_competitor_to_platform
# (CompetitorArticle) only — both work from fetcher/country.py's real
# geo-resolution. NOT push_social_to_platform (SocialMediaPost) — see that
# function's docstring for why social is exempt (2026-08-31).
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


#  South African orgs (Organization.country == "South Africa") want AVE reported
# in Rand, not Pula — mirrors monitor/online_metrics.py's BASE_RATE/ZAR_BASE_RATE
# split. Same BWP->ZAR spot rate (~1.19 as of 2026-09-18) carried across since no
# differentiated ZAR rate exists for social either.
BWP_TO_ZAR = 1.19


def _social_ave(reach: int, org_country: str = "") -> float:
    """
    Advertising Value Equivalent for a social post: AVE = reach * AVE_RATE.
    reach is the page/author follower count; AVE_RATE (settings.CRAWLER["AVE_RATE"],
    default 0.35) mirrors the rate the platform's own social data uses, converted to
    ZAR when org_country is "South Africa". Computed in the background so social
    coverage carries an AVE without manual entry.
    """
    rate = settings.CRAWLER.get("AVE_RATE", 0.35)
    if (org_country or "").strip() == "South Africa":
        rate *= BWP_TO_ZAR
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


def _acronym_only_match(keywords, matched) -> bool:
    """True when every matched term is a Keyword.is_acronym=True term — never
    true for an empty match, or one where at least one matched term is an
    ordinary keyword (a real match alongside the acronym is already a strong
    enough signal; no need to slow down ingest with an AI call)."""
    if not matched:
        return False
    acronym_terms = {kw.keyword for kw in keywords if kw.is_acronym}
    if not acronym_terms:
        return False
    return all(term in acronym_terms for term in matched)


def _org_context(org, keywords) -> str:
    """Country + the org's non-acronym brand names, so the acronym check knows
    e.g. that "FNB" coverage in Botswana IS the monitored "FNBB" (its brand
    keywords include "FNB Botswana" / "First National Bank Botswana")."""
    parts = []
    country = (getattr(org, "country", "") or "").strip()
    if country:
        parts.append(f"based in {country}")
    names = [kw.keyword for kw in keywords
             if not kw.is_acronym and getattr(kw, "category", "") == "brand"][:12]
    if names:
        parts.append("also known as / brands: " + ", ".join(names))
    return "; ".join(parts)



def _summary(parsed_article):
    """Real summary for a platform row: meta description if usable, else the
    body's lead, plus any upcoming-date sentences (see fetcher/summary.py)."""
    return build_summary(
        parsed_article.title, parsed_article.summary, parsed_article.body_text,
        parsed_article.published_at or timezone.now(),
    )

def _passes_acronym_check(org, keywords, matched, headline, summary, body):
    """
    For a match whose ONLY matched term(s) are acronym-flagged keywords, run a
    synchronous Groq disambiguation check (fetcher/relevancy_ai.py) BEFORE the
    caller creates a row — instead of creating it and waiting for the
    platform's scheduled post-hoc relevancy_ai pass to hide it later. See
    Keyword.is_acronym's help_text for why acronym-only matches get this
    special-cased inline check while every ordinary keyword match doesn't.

    Returns (allow, ai_relevant, ai_rationale). allow=False means the caller
    must not create a row at all. When ai_relevant is not None, the caller
    should store it (+ai_rationale) on the row it creates so the platform's
    scheduled pass doesn't spend a second AI call re-checking it.
    """
    if not _acronym_only_match(keywords, matched):
        return True, None, ""

    verdict = disambiguate_acronym_match(
        org.name, matched, headline, summary, body,
        org_context=_org_context(org, keywords),
    )
    if verdict is None:
        return True, None, ""  # couldn't check — fail open, per the module's contract
    if not verdict["relevant"]:
        logger.info(
            "Bridge: skipped acronym-only match for org '%s' (%s) — AI disambiguation "
            "rejected it: %s",
            org.name, ", ".join(matched), verdict["rationale"],
        )
        return False, False, verdict["rationale"]
    return True, True, verdict["rationale"]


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

        allow, ai_relevant, ai_rationale = _passes_acronym_check(
            org, keywords, matched,
            parsed_article.title, parsed_article.summary, parsed_article.body_text,
        )
        if not allow:
            continue

        # Score on headline + summary + body with the platform's own 0–100 scorer
        # so crawler coverage ranks like platform-ingested coverage. Competitors
        # count toward relevancy too (a competitor mention is relevant coverage).
        competitors = list(org.competitors.all())
        relevancy = compute_relevancy(
            parsed_article.title, parsed_article.summary, parsed_article.body_text,
            keywords=keywords, competitors=competitors,
        )

        article = OnlineArticle.objects.create(
            organization=org,
            source=source,
            headline=fix_mojibake(parsed_article.title or ""),
            summary=_summary(parsed_article),
            url=url[:2000],
            date_published=date_published,
            country=country,
            sentiment=sentiment,
            coverage="Earned",
            relevancy=relevancy,
            reach=estimate_online_reach(source, url),
            ave=calculate_online_ave(source, sentiment, org.country, url=url),
            relevancy_ai_relevant=ai_relevant,
            relevancy_ai_rationale=ai_rationale,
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
    headline/summary/body — consistent with the platform's own scorer). Dedup on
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
        parsed_article.title, parsed_article.summary, parsed_article.body_text,
        keywords=keywords, competitors=competitors,
    )

    source = (parsed_article.source_domain or "")[:200]
    sentiment = _resolve_sentiment(parsed_article)
    article = OnlineArticle.objects.create(
        organization=org,
        source=source,
        headline=fix_mojibake(parsed_article.title or ""),
        summary=_summary(parsed_article),
        url=url[:2000],
        date_published=_published_date(parsed_article),
        country=(parsed_article.country or "")[:100],
        sentiment=sentiment,
        coverage=coverage,
        relevancy=relevancy,
        reach=estimate_online_reach(source, url),
        ave=calculate_online_ave(source, sentiment, org.country, url=url),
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
                headline=fix_mojibake(parsed_article.title or ""),
                summary=_summary(parsed_article),
                url=url[:2000],
                source=source,
                date_published=date_published,
                country=country,
                sentiment=sentiment,
                matched_keywords=", ".join(matched)[:300],
                reach=estimate_online_reach(source, url),
            ave=calculate_online_ave(source, sentiment, org.country, url=url),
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

    Deliberately does NOT geofence — unlike a news article, a social post has no
    real geo-resolved country (fetcher/country.py never runs on it; see
    article_country below), so _passes_geofence() would only ever see a synthetic
    org-country fallback. Filtering on that would silently drop out-of-territory
    mentions an operator is explicitly tracking (e.g. an org's own diaspora/
    international social activity), not just false positives — so geofence here
    is scoped to push_to_platform/push_competitor_to_platform (real articles)
    only. A keyword match is still required below; that's the actual relevance
    gate for social.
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
    if not reach:
        # Scrapers almost never return a follower count; estimate one so the
        # post carries a reach/AVE instead of 0 (see fetcher/social_metrics.py).
        reach = estimate_social_reach(parsed_article.url, platform_value)

    url = parsed_article.url
    sentiment = _resolve_sentiment(parsed_article)
    date_published = _published_date(parsed_article)
    # Social posts carry no country of their own; attribute to the monitored org's.
    article_country = (parsed_article.country or "")[:100]

    for org in Organization.objects.filter(status="active"):
        # No geofence here — see this function's docstring.
        org_country = article_country or (org.country or "")[:100]

        keywords = list(org.keywords.all())
        matched = _matched_terms([kw.keyword for kw in keywords], title, body)
        if not matched:
            continue

        if SocialMediaPost.objects.filter(organization=org, url=url).exists():
            continue

        allow, ai_relevant, ai_rationale = _passes_acronym_check(
            org, keywords, matched,
            parsed_article.title, parsed_article.summary, parsed_article.body_text,
        )
        if not allow:
            continue

        competitors = list(org.competitors.all())
        relevancy = compute_relevancy(
            parsed_article.title, parsed_article.summary, parsed_article.body_text,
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
            country=org_country,
            sentiment=sentiment,
            relevancy=relevancy,
            reach=reach,
            ave=_social_ave(reach, org.country),
            relevancy_ai_relevant=ai_relevant,
            relevancy_ai_rationale=ai_rationale,
        )
        logger.info(
            "Bridge: SocialMediaPost (%s) for org '%s' from %s (relevancy=%.2f, terms=%s)",
            platform_value, org.name, url, relevancy, matched,
        )
        created.append(post)

    return created


def push_social_for_org(parsed_article, org) -> "SocialMediaPost | None":
    """
    Force-create a SocialMediaPost for ONE specific organisation, bypassing keyword
    matching — the social-post mirror of push_article_for_org() above, for the same
    reason: a curator (human or manual back-fill) has already decided this post is
    about the org, so the match doesn't depend on org.keywords actually appearing
    in the post text. Needed in practice for an org's own branded posts whose text
    fuses the org's name into a hashtag (e.g. "#BPCRadioBotswanaRoadshow") — no
    word-boundary keyword match is possible there, by design (see _matched_terms'
    docstring on why matching stays word-boundary-strict), yet the post is
    obviously on-topic since it came from the org's own page.

    Relevancy and sentiment are still scored/resolved the same way as every other
    path here (compute_relevancy, _resolve_sentiment) — never hand-overridden, so a
    curator asserts *that* a post belongs to an org, never *how relevant* it is.
    Dedup on (organization, url). Returns the new SocialMediaPost, or None if it
    already existed or the article carries no signals (not a social post). Never
    raises.
    """
    url = parsed_article.url
    if not url:
        return None
    if SocialMediaPost.objects.filter(organization=org, url=url).exists():
        return None

    signals = parsed_article.signals or {}
    platform_key = (signals.get("platform") or "").lower()
    platform_value = PLATFORM_VALUE_MAP.get(platform_key, "Other")
    page_name = (parsed_article.author or "")

    try:
        reach = int(signals.get("followers") or 0)
    except (TypeError, ValueError):
        reach = 0
    if not reach:
        # Scrapers almost never return a follower count; estimate one so the
        # post carries a reach/AVE instead of 0 (see fetcher/social_metrics.py).
        reach = estimate_social_reach(url, platform_value)
    ave = _social_ave(reach, org.country)

    keywords = list(org.keywords.all())
    competitors = list(org.competitors.all())
    relevancy = compute_relevancy(
        parsed_article.title, parsed_article.summary, parsed_article.body_text,
        keywords=keywords, competitors=competitors,
    )
    sentiment = _resolve_sentiment(parsed_article)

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
        date_published=_published_date(parsed_article),
        country=(parsed_article.country or "")[:100] or (org.country or "")[:100],
        sentiment=sentiment,
        relevancy=relevancy,
        reach=reach,
        ave=ave,
    )
    logger.info(
        "Bridge: forced SocialMediaPost (%s) for org '%s' from %s (relevancy=%.2f, ave=%s)",
        platform_value, org.name, url, relevancy, ave,
    )
    return post
