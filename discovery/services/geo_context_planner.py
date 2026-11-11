"""
discovery/services/geo_context_planner.py
───────────────────────────────────────────
Proposes search queries for geopolitical / regional developments an org
should be watching but that no brand-name query would ever surface — a
neighbouring country's export policy shift, a regional currency crisis, a
trade-bloc regulatory change, and the like. Sibling to query_planner.py
(which only ever reasons about the org's own name/personnel/competitors);
this module adds the "what's happening in the world that touches this org"
half — the gap that makes a monitoring platform miss stories that would be
obvious to a human watching the region.

Two-step, entirely free at the provider level:
  1. Search — a handful of broad, org-agnostic discovery queries (the org's
     own country + SADC neighbours + industry) run through SearXNG
     (self-hosted, no per-query billing — see search_api.py's module
     docstring).
  2. Reason — the resulting snippets, plus the org's profile and how its
     existing geo-context seeds have performed, go to Groq (same
     free/very-cheap hosted model query_planner.py already uses — see that
     module's docstring for why Groq/gpt-oss-120b specifically) to judge
     which snippets are genuinely relevant to this org and propose narrow
     follow-up queries for the existing search_api providers.

Originally built on Claude Haiku (Anthropic) instead of Groq — switched
2026-08-28 at Tony's request to avoid any per-call API cost, reusing the
GROQ_API_KEY already configured for query_planner.py rather than needing a
funded Anthropic account. Same output contract, same grounding discipline;
only the reasoning backend changed. Groq is a plainly weaker judge of
relevance than Claude was in testing (see git history for the Haiku-era
version if a comparison is ever needed), which is exactly why the grounding
check below is not optional — every proposal must trace back to a snippet
that was actually fetched.

Same output contract as query_planner.plan_queries(): a list of
{"query", "keyword_filter", "rationale"} dicts (plus "source_url" here, for
grounding — see below), so discovery.tasks.refine_geo_context_queries can
feed this planner's output through the same SeedSource-creation shape
refine_search_queries already uses for query_planner's output.

Grounding discipline, matching every other AI module in this codebase
(report_ai.py, sector_ai.py, issue_report_ai.py in the platform repo): the
model is only allowed to build proposals from snippets it was actually
given — it is never asked to recall or invent regional events from its own
training data — and every proposal must cite the snippet URL it came from.
A proposal citing a URL that wasn't actually in the snippet set is dropped
rather than trusted.

Fails open like every other AI module in this codebase: a missing API key,
no usable search snippets, or any call failure returns [] and logs a
warning — a planner outage never blocks discovery, it just means no new
geo-context seeds get proposed on that run.
"""
import json
import logging

from django.conf import settings

from core.utils import get_session, safe_post
from discovery.services.query_planner import DEFAULT_MODEL as GROQ_MODEL, GROQ_ENDPOINT
from discovery.services.search_api import search_searxng

logger = logging.getLogger(__name__)

MAX_QUERIES = 5
MAX_SNIPPETS = 20

# Botswana's SADC neighbours — the same set monitor/sector_ai.py (platform
# repo) already treats as the region of interest for its own sector/
# commodity coverage. Not exhaustive of every org's actual footprint; just a
# sensible default so the broad-search step has somewhere to start beyond
# the org's own country.
_NEIGHBOURING_COUNTRIES = ["South Africa", "Namibia", "Zambia", "Zimbabwe"]

SYSTEM_PROMPT = """You help a media-intelligence platform decide what geopolitical or regional \
news an organisation should be watching, beyond coverage that already mentions it by name. You \
are given real search-result snippets — you may only reason about what is actually in them, \
never recall or invent events from your own knowledge. Every proposal must cite the exact URL of \
the snippet it is grounded in. If nothing in the snippets is plausibly relevant to the \
organisation, return an empty list — that is a correct answer, not a failure.

When you do propose a query, follow the same hard rules a sibling query planner already learned \
from production use of this system:
- Prefer ONE distinctive phrase per query. Federated/metasearch engines do not reliably parse \
complex boolean queries.
- NEVER build a query out of many terms OR'd together.
- Never use a bare short acronym alone as a query term.
- Propose at most 5 queries total.

Respond with ONLY a JSON object of the form:
{"queries": [{"query": "...", "keyword_filter": ["...", "..."], "rationale": "...", "source_url": "..."}]}

keyword_filter is the list of lowercase terms used to locally verify a result is actually about \
this topic (title/url/snippet must contain at least one). source_url must be copied exactly from \
one of the snippet URLs given below — never a URL you weren't given."""


def _broad_queries(country: str, industry: str) -> list[str]:
    """A handful of org-agnostic discovery queries — country + SADC region +
    industry — kept single-topic (no OR chains) per query_planner.py's
    hard-won rule that federated search engines don't parse boolean queries
    reliably."""
    others = [c for c in _NEIGHBOURING_COUNTRIES if c != country][:2]
    queries = [
        f"{country} politics economy news this week",
        f"{country} trade policy regulation news",
        "SADC regional economic policy news",
    ]
    if industry:
        queries.append(f"{industry} sector news Southern Africa")
    queries += [f"{c} economic policy news" for c in others]
    return queries


def _gather_snippets(country: str, industry: str) -> list[dict]:
    """Run the broad discovery queries through SearXNG and return a deduped,
    capped list of {title, snippet, url} dicts — the only material the
    reasoning step is allowed to build proposals from. Returns [] (not an
    exception) if SearXNG isn't configured or every query comes back empty —
    that's search_searxng's own fail-open behaviour, just propagated."""
    seen_urls = set()
    snippets = []
    for q in _broad_queries(country, industry):
        try:
            results = search_searxng(q, count=8, time_range="week", categories="news")
        except Exception:
            logger.warning("geo_context_planner: search failed for %r", q, exc_info=True)
            continue
        for r in results:
            url = r.get("url")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            snippets.append({"title": r.get("title", ""), "snippet": r.get("snippet", ""), "url": url})
            if len(snippets) >= MAX_SNIPPETS:
                return snippets
    return snippets


def _build_user_prompt(org_context: dict, performance_context: list[dict], snippets: list[dict]) -> str:
    lines = [
        f"Organisation: {org_context['name']}",
        f"Industry: {org_context.get('industry') or '(not set)'}",
        f"Country: {org_context.get('country') or '(not set)'}",
        f"Brand keywords: {', '.join(org_context.get('brand_keywords', [])) or '(none)'}",
        f"Competitors: {', '.join(org_context.get('competitors', [])) or '(none)'}",
        "",
        "Recent geo-context query performance:",
    ]
    if not performance_context:
        lines.append("  (no existing geo-context queries yet — this is a first pass)")
    for p in performance_context:
        lines.append(
            f"  - query={p['query']!r} discovered={p['discovered']} "
            f"pushed_to_platform={p['pushed']} avg_relevancy_of_pushed={p['avg_relevancy']}"
        )
    lines.append("")
    lines.append(f"Real search snippets from the last week ({len(snippets)} total):")
    for s in snippets:
        lines.append(f"  - [{s['url']}] {s['title']}: {s['snippet'][:300]}")
    return "\n".join(lines)


def plan_geo_context_queries(org_context: dict, performance_context: list[dict] | None = None,
                              model: str = GROQ_MODEL) -> list[dict]:
    """
    Propose up to MAX_QUERIES geopolitical/regional search queries for one
    organisation, grounded in real snippets found via SearXNG this run.

    Args:
        org_context: {"name", "industry", "country", "brand_keywords",
                      "competitors"} — see discovery.tasks._gather_org_context.
        performance_context: list of {"query", "discovered", "pushed",
                      "avg_relevancy"} dicts for this org's existing
                      geo-context seeds. Empty/None for a first pass.
        model: Groq model id. Defaults to the same model query_planner.py
                      uses — see that module for why.

    Returns:
        List of {"query", "keyword_filter", "rationale", "source_url"}
        dicts, capped at MAX_QUERIES. Empty list if SearXNG has nothing this
        run, GROQ_API_KEY isn't set, or the call fails for any reason —
        never raises, so a planner outage never blocks discovery.
    """
    # Cheap/local check first — an unconfigured AI step shouldn't cost the
    # self-hosted SearXNG instance a round of queries it can't use.
    api_key = settings.CRAWLER.get('GROQ_API_KEY', '')
    if not api_key:
        logger.warning("GROQ_API_KEY not set — skipping geo-context planning for '%s'",
                        org_context.get('name'))
        return []

    snippets = _gather_snippets(org_context.get('country') or 'Botswana', org_context.get('industry') or '')
    if not snippets:
        logger.info("geo_context_planner: no snippets found for '%s' — nothing to reason about",
                     org_context.get('name'))
        return []

    session = get_session()
    session.headers["Authorization"] = f"Bearer {api_key}"
    session.headers["Content-Type"] = "application/json"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(org_context, performance_context or [], snippets)},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }

    logger.info("geo_context_planner: requesting queries for '%s' (%d snippets)",
                org_context.get('name'), len(snippets))
    response = safe_post(GROQ_ENDPOINT, session=session, json=payload)
    if response is None:
        return []

    try:
        content = response.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        logger.error("geo_context_planner: couldn't parse Groq response for '%s': %s",
                     org_context.get('name'), exc)
        return []

    known_urls = {s['url'] for s in snippets}
    cleaned = []
    for q in data.get('queries', []):
        if not isinstance(q, dict):
            continue
        query_text = str(q.get('query', '')).strip()
        source_url = str(q.get('source_url', '')).strip()
        if not query_text or source_url not in known_urls:
            # Ungrounded proposal — no real snippet backs it. Drop rather
            # than trust an unverifiable claim, same discipline as
            # issue_report_ai.py's "only select from real DB rows" contract.
            # Worth watching in practice: Groq is a weaker instruction-
            # follower than Claude was here, so expect this to fire more
            # often — that's the check doing its job, not a bug.
            continue
        cleaned.append({
            'query': query_text,
            'keyword_filter': [str(k).strip().lower() for k in q.get('keyword_filter', []) if str(k).strip()],
            'rationale': str(q.get('rationale', '')).strip(),
            'source_url': source_url,
        })

    logger.info("geo_context_planner: proposed %d queries for '%s' from %d snippets",
                len(cleaned), org_context.get('name'), len(snippets))
    return cleaned[:MAX_QUERIES]
