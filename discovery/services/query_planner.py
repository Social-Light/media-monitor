"""
discovery/services/query_planner.py
────────────────────────────────────
An LLM-driven planner that turns "monitor Organisation X" into a set of
narrow, single-topic search queries — instead of one broad OR-chain query.

Why this exists: in production testing of the SearXNG search_api provider,
broad multi-clause OR queries (e.g. 'FNBB OR "First National Bank Botswana"
OR "Dr Mbako Mbo" OR ... 6 more personnel names') returned almost nothing
usable — federated/metasearch engines don't parse complex boolean queries
reliably. Narrow single-topic queries ("Khoemacau Copper Mining", "L'Oréal
South Africa") returned real, on-topic results. This module asks an LLM to
decompose an org's monitoring surface (brand names, personnel, competitors)
into several such narrow queries, using each existing query's recent
performance (raw/kept/pushed counts, relevancy of anything actually pushed)
to drop what isn't working and propose new angles instead.

Provider: Groq's OpenAI-compatible chat completions API running an open
Llama model — no SDK dependency, plain requests via core.utils like every
other discovery service. Deliberately provider-swappable: nothing here is
Groq-specific except the endpoint URL and auth header, so pointing this at
a different OpenAI-compatible host (OpenAI itself, another Groq model, a
self-hosted vLLM/Ollama server) is a constant-only change.
"""
import json
import logging

from django.conf import settings

from core.utils import get_session, safe_post

logger = logging.getLogger(__name__)

GROQ_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
# NOTE: Groq's Llama chat models (e.g. llama-3.3-70b-versatile) are not on
# this account's model catalog as of 2026-08 — GET /openai/v1/models returned
# no meta-llama/* chat model at all, only whisper/orpheus (audio) and prompt-
# guard (classifier, not generative). gpt-oss-120b is OpenAI's own open-weight
# model, hosted on Groq's infra like everything else here — closest fit to
# "free/open model on Groq" that's actually available. Re-check
# GET https://api.groq.com/openai/v1/models before assuming this is still
# correct; Groq's hosted lineup changes.
DEFAULT_MODEL = "openai/gpt-oss-120b"

_SYSTEM_PROMPT = """You are a search-query planner for a media monitoring system \
tracking press/web coverage of specific organisations in Botswana and neighbouring \
countries. Given an organisation's profile and how its current search queries have \
been performing, propose a short list of NARROW, single-topic search queries.

Hard rules, learned from production testing of this exact system:
- Prefer ONE distinctive phrase per query (e.g. "Khoemacau Copper Mining"). \
Federated/metasearch engines do not reliably parse complex boolean queries.
- NEVER build a query out of many terms OR'd together (e.g. \
'FNBB OR "First National Bank Botswana" OR "Dr Mbako Mbo" OR ...') — these \
return almost nothing usable in practice.
- Bare short acronyms (e.g. "BPC", "BOL") as a sole query term cause \
false-positive substring matches on unrelated text — avoid using an acronym \
alone as a query; pair it with a qualifying word, or use the spelled-out name.
- Each proposed query should target ONE distinct thing: the org's own name, ONE \
key executive, ONE competitor, or ONE notable project/product — not a bundle.
- Drop (do not repeat) any query whose recent performance shows it returning \
nothing kept/relevant, unless you have a genuinely different angle to try.
- Propose at most 6 queries total for one organisation.

Respond with ONLY a JSON object of the form:
{"queries": [{"query": "...", "keyword_filter": ["...", "..."], "rationale": "..."}]}

keyword_filter is the list of lowercase terms used to locally verify a result is \
actually about this topic (title/url/snippet must contain at least one)."""


def _build_user_prompt(org_context: dict, performance_context: list[dict]) -> str:
    lines = [
        f"Organisation: {org_context['name']}",
        f"Brand keywords: {', '.join(org_context.get('brand_keywords', [])) or '(none)'}",
        f"Personnel: {', '.join(org_context.get('personnel', [])) or '(none)'}",
        f"Competitors: {', '.join(org_context.get('competitors', [])) or '(none)'}",
        "",
        "Recent query performance:",
    ]
    if not performance_context:
        lines.append("  (no existing queries yet — this is a first pass)")
    for p in performance_context:
        lines.append(
            f"  - query={p['query']!r} discovered={p['discovered']} "
            f"pushed_to_platform={p['pushed']} avg_relevancy_of_pushed={p['avg_relevancy']}"
        )
    return "\n".join(lines)


def plan_queries(org_context: dict, performance_context: list[dict] | None = None,
                  model: str = DEFAULT_MODEL) -> list[dict]:
    """
    Ask the LLM to propose a set of narrow search queries for one organisation.

    Args:
        org_context: {"name": str, "brand_keywords": [...], "personnel": [...],
                      "competitors": [...]}.
        performance_context: list of {"query", "discovered", "pushed",
                      "avg_relevancy"} dicts describing how this org's existing
                      queries have performed. Empty/None for a first pass.
        model: Groq model id. Defaults to a Llama 3.3 70B instruct model —
                      strong enough for this task, cheap, fast on Groq's LPUs.

    Returns:
        List of {"query": str, "keyword_filter": [str, ...], "rationale": str}
        dicts, capped at 6. Empty list if GROQ_API_KEY isn't set or the call
        fails for any reason — never raises, so a planner outage never blocks
        discovery (the existing seeds just keep running unchanged).
    """
    api_key = settings.CRAWLER.get("GROQ_API_KEY", "")
    if not api_key:
        logger.warning("GROQ_API_KEY not set — skipping query planning for '%s'",
                        org_context.get("name"))
        return []

    session = get_session()
    session.headers["Authorization"] = f"Bearer {api_key}"
    session.headers["Content-Type"] = "application/json"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(org_context, performance_context or [])},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }

    logger.info("query_planner: requesting queries for '%s'", org_context.get("name"))
    response = safe_post(GROQ_ENDPOINT, session=session, json=payload)
    if response is None:
        return []

    try:
        content = response.json()["choices"][0]["message"]["content"]
        queries = json.loads(content).get("queries", [])
    except (KeyError, IndexError, ValueError) as exc:
        logger.error("query_planner: couldn't parse Groq response for '%s': %s",
                     org_context.get("name"), exc)
        return []

    # Defensive cleanup — never trust the model to perfectly follow the schema.
    cleaned = []
    for q in queries:
        if not isinstance(q, dict):
            continue
        query_text = str(q.get("query", "")).strip()
        if not query_text:
            continue
        cleaned.append({
            "query": query_text,
            "keyword_filter": [str(k).strip().lower()
                                for k in q.get("keyword_filter", []) if str(k).strip()],
            "rationale": str(q.get("rationale", "")).strip(),
        })

    logger.info("query_planner: got %d queries for '%s'", len(cleaned), org_context.get("name"))
    return cleaned[:6]
