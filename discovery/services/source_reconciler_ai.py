"""
discovery/services/source_reconciler_ai.py
─────────────────────────────────────────────
The "reasoning" half of source reconciliation (see source_reconciler.py for
the full picture and the search half). Given one social-media post and a
short list of real candidate search results pulled from the outlet's own
website, decides whether any candidate is genuinely the same underlying news
story the post is teasing — not just the same publisher, not just a related
topic.

Same shape as query_planner.py / geo_context_planner.py: a single Groq
chat-completions call, JSON mode, fails open (returns None) on any missing
config or call failure. Grounding discipline matches geo_context_planner.py's
source_url check — the model may only pick a URL it was actually given, and
a claim citing anything else is dropped rather than trusted.

Precision over recall, deliberately: a missed match costs nothing (the
social post is already safely ingested on its own either way — see
fetcher/social_ingest.py), but a wrong match would attribute one story's
full text to a different social post, corrupting relevancy/sentiment scoring
and the platform bridge for both records. The prompt says so explicitly, and
this module only ever accepts "high"/"medium" confidence — a "low"
confidence or unmatched response is treated as no match.
"""
import json
import logging

from django.conf import settings

from core.utils import get_session, safe_post
from discovery.services.query_planner import DEFAULT_MODEL as GROQ_MODEL, GROQ_ENDPOINT

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You help a media-intelligence platform reconcile a short social-media post \
from a news outlet's own Facebook/social page with the full article it is teasing on that \
outlet's own website. You are given the social post's text and a list of real candidate search \
results from the outlet's own site — you may only choose a URL from these candidates, never \
invent or recall one from your own knowledge.

Only report a match when a candidate is clearly reporting the SAME underlying story as the \
social post — the same specific event, people, figures, or announcement, not merely the same \
publisher or a related/similar topic. For example, a post about a court ruling must not be \
matched to a candidate about the same court hearing a different case. When genuinely unsure, or \
when nothing in the candidates is clearly the same story, report no match — a missed match costs \
nothing here, a wrong match corrupts the record.

Respond with ONLY a JSON object of one of these two forms:
  {"match": true, "url": "...", "confidence": "high"|"medium"|"low", "reasoning": "..."}
  {"match": false, "reasoning": "..."}

url must be copied exactly from one of the candidate URLs given below — never a URL you weren't \
given. Use confidence "low" (not "match": false) only when a candidate is plausible but you are \
not confident enough to commit — it will be treated the same as no match, so prefer "low" over a \
forced high/medium guess whenever you are unsure."""


def _build_user_prompt(post: dict, candidates: list[dict]) -> str:
    lines = [
        f"Social post ({post.get('platform', 'unknown') or 'unknown'}):",
        f"  Title: {post.get('title', '') or '(none)'}",
        f"  Text: {(post.get('text', '') or '')[:1000] or '(empty)'}",
        "",
        f"Candidate articles from the outlet's own site ({len(candidates)} total):",
    ]
    for c in candidates:
        lines.append(f"  - [{c['url']}] {c.get('title', '')}: {(c.get('snippet', '') or '')[:300]}")
    return "\n".join(lines)


def pick_matching_article(post: dict, candidates: list[dict], model: str = GROQ_MODEL) -> dict | None:
    """
    Ask the LLM whether any candidate is the same story as the social post.

    Args:
        post:       {"url", "platform", "title", "text"} — the ingested
                    social post (see fetcher/social_ingest.py's shape).
        candidates: list of {"url", "title", "snippet"} — real search
                    results, already domain-restricted to the outlet's own
                    site by source_reconciler.py. Never mutated.
        model:      Groq model id. Defaults to the same model
                    query_planner.py/geo_context_planner.py use.

    Returns:
        {"url": str, "confidence": "high"|"medium", "reasoning": str} for a
        confident, grounded match. None if GROQ_API_KEY isn't set, there are
        no candidates, the call fails, the model reports no match, or the
        model's claim isn't grounded in the given candidates (wrong URL, or
        confidence below "medium") — never raises.
    """
    if not candidates:
        return None

    api_key = settings.CRAWLER.get("GROQ_API_KEY", "")
    if not api_key:
        logger.warning("GROQ_API_KEY not set — skipping source-reconciliation match for %s",
                        post.get("url"))
        return None

    session = get_session()
    session.headers["Authorization"] = f"Bearer {api_key}"
    session.headers["Content-Type"] = "application/json"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(post, candidates)},
        ],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }

    logger.info("source_reconciler_ai: judging %d candidate(s) for social post %s",
                len(candidates), post.get("url"))
    response = safe_post(GROQ_ENDPOINT, session=session, json=payload)
    if response is None:
        return None

    try:
        content = response.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        logger.error("source_reconciler_ai: couldn't parse Groq response for %s: %s",
                     post.get("url"), exc)
        return None

    if not isinstance(data, dict) or not data.get("match"):
        return None

    url = str(data.get("url", "")).strip()
    confidence = str(data.get("confidence", "")).strip().lower()
    known_urls = {c["url"] for c in candidates}

    if url not in known_urls:
        # Ungrounded claim — no real candidate backs it. Drop rather than
        # trust an unverifiable URL, same discipline as
        # geo_context_planner.py's source_url check.
        logger.warning("source_reconciler_ai: model returned a URL not in the candidate set for %s — dropped (%s)",
                        post.get("url"), url or "<empty>")
        return None

    if confidence not in ("high", "medium"):
        logger.info("source_reconciler_ai: match for %s below confidence threshold (%s) — treated as no match",
                     post.get("url"), confidence or "<none>")
        return None

    return {
        "url": url,
        "confidence": confidence,
        "reasoning": str(data.get("reasoning", "")).strip(),
    }
