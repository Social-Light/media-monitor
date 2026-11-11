"""
fetcher/relevancy_ai.py
────────────────────────
Synchronous, pre-push relevancy disambiguation for acronym-only keyword matches.

monitor/relevancy.py's compute_relevancy() (vendored here as fetcher/relevancy.py)
is a deterministic \\b-bounded substring match — it can't tell a real hit on an
org's tracked term from a same-spelling collision with something unrelated. The
platform's own monitor/relevancy_ai.py runs a Groq disambiguation pass on a
30-minute schedule AFTER a mention already exists, which is fine for an ordinary
keyword match but not for a match that only cleared the filter via a bare
acronym (e.g. "EFF") — those collide often enough (Electronic Frontier
Foundation, plain slang) that Tony asked this crawler check BEFORE pushing such
a match to the platform at all, instead of create-then-hide-later.

Scope: this exists ONLY for the acronym-only check inside fetcher/bridge.py. It
is NOT a replacement for the general relevancy-AI pass — that stays a
platform-side, post-hoc, scheduled job (monitor/relevancy_ai.py +
analyze_relevancy) for every ordinary keyword match, per that module's own
explicit "never inline in the ingest path" reasoning. Only a match whose sole
matched term(s) are Keyword.is_acronym=True reaches this function; see
bridge.py's push_to_platform/push_social_to_platform.

Provider: Groq, same endpoint/model/no-SDK convention as
discovery/services/query_planner.py — plain requests via core.utils, not the
groq SDK package (not installed in this project). Primary key is the same
GROQ_API_KEY the query planners use, plus optional GROQ_API_KEY_2/_3 fallbacks
(_groq_api_keys() below) that ONLY this module's disambiguate_acronym_match()
draws on — see _pace_before_call() for why a mass ingest also needs
self-pacing that a normal real-time crawl never triggers.

Mass-ingest incident, 2026-09-18: bulk-importing an external tweet dataset for
Economic Freedom Fighters fired this function ~4700 times in ~7 minutes (nearly
every tweet matched only the bare "EFF" acronym, since that's what the dataset
was scraped on). The actual Groq error was a 200,000-tokens/DAY cap on this
model — shared with query_planner.py/geo_context_planner.py's routine traffic
on the same key — not the 8000-tokens/minute figure it first looked like; that
per-minute number was real but wasn't the persistent blocker, which is why
calls kept failing for the full ~7 minutes with no recovery. 4704 of 4708
calls got HTTP 429, and none retried (core.utils's retry adapter excludes POST
from status_forcelist, by design, to avoid double-submitting a non-idempotent
request). Nothing was lost — disambiguate_acronym_match() fails open on any
error — but almost none of that ingest's acronym-only matches got the inline
check they were supposed to get, and at least one confirmed false positive
("Corp-EFF Insurance Co.") reached OnlineArticle unchecked as a direct result.
Added the GROQ_API_KEY_2/_3 fallback (this module) and the pacer (below) in
response; pacing alone can't fix an already-exhausted DAILY cap, only a
fallback key can.
"""
import json
import logging
import threading
import time
from collections import deque

from django.conf import settings

from core.utils import get_session, safe_post
from discovery.services.query_planner import DEFAULT_MODEL, GROQ_ENDPOINT

logger = logging.getLogger(__name__)

# ── Mass-ingest pacing ──────────────────────────────────────────────────────
# A sliding-window limiter that only ever sleeps once recent call volume is
# already high — a normal real-time crawl calls this at most a handful of
# times an hour, so _call_log never holds more than a token or two of recent
# history and _pace_before_call() returns immediately, unchanged from before
# this existed. Only a burst of many calls within one _WINDOW_SECONDS window
# (a bulk backfill/import, not a live crawl) ever accumulates enough logged
# usage to make this wait — which is exactly the failure mode above, and
# exactly the case a single Groq key can't otherwise survive.
_call_log_lock = threading.Lock()
_call_log = deque()  # (call_time, estimated_tokens) for calls still inside the window

_WINDOW_SECONDS = 60.0
# Stays under Groq's 8000-tokens/minute cap for this key with headroom to
# spare for whatever a concurrent real-time crawl is doing on the same key.
_SAFE_TOKENS_PER_WINDOW = 6000
# System + user prompt (up to the ~2000-char body excerpt) + the reserved
# max_tokens=600 completion budget, rounded up — Groq counts the reservation
# against the limit up front, not just actual usage.
_ESTIMATED_TOKENS_PER_CALL = 900


def _pace_before_call():
    """Block until making one more ~_ESTIMATED_TOKENS_PER_CALL-token call would
    stay under _SAFE_TOKENS_PER_WINDOW in the trailing _WINDOW_SECONDS.

    Returns immediately (no sleep) whenever there's already room — which is
    every call during normal, sparse, real-time usage. Only sleeps when a
    sustained high call rate (a mass ingest) has already used up the window's
    budget, and then only long enough for the oldest logged call to age out.
    """
    while True:
        with _call_log_lock:
            now = time.monotonic()
            while _call_log and now - _call_log[0][0] > _WINDOW_SECONDS:
                _call_log.popleft()
            used = sum(tokens for _, tokens in _call_log)
            if used + _ESTIMATED_TOKENS_PER_CALL <= _SAFE_TOKENS_PER_WINDOW:
                _call_log.append((now, _ESTIMATED_TOKENS_PER_CALL))
                return
            wait_until = _call_log[0][0] + _WINDOW_SECONDS + 0.05
        sleep_for = max(wait_until - time.monotonic(), 0.05)
        logger.info(
            "relevancy_ai: pacing for mass ingest — sleeping %.1fs to stay under "
            "Groq's per-minute token budget (%d/%d used)",
            sleep_for, used, _SAFE_TOKENS_PER_WINDOW,
        )
        time.sleep(sleep_for)


_SYSTEM_PROMPT = (
    "You are a media-monitoring analyst. A keyword-matching system flagged a piece "
    "of coverage as possibly about a monitored organisation, based on a literal "
    "text match on a bare acronym. Bare acronyms collide often with unrelated "
    "entities or slang that happen to share the same letters (for example, a "
    "tracked acronym \"EFF\" could genuinely mean the monitored organisation, or "
    "it could be an unrelated match like the Electronic Frontier Foundation, or "
    "the word used as casual profanity). Read the coverage and judge whether this "
    "is ACTUALLY about the monitored organisation, or a false-positive collision "
    "on the same letters. When the text gives too little context to tell, prefer "
    "relevant=true — this check only exists to catch confident false positives, "
    "not to second-guess genuinely ambiguous cases. Respond with ONLY a single "
    "JSON object — no markdown, no prose, no code fences."
)

_VALID = {True, False}


def _groq_api_keys() -> list[str]:
    """GROQ_API_KEY plus any configured GROQ_API_KEY_2.. fallback keys, blanks
    dropped. Only this function's caller (disambiguate_acronym_match) uses the
    fallbacks — query_planner.py/geo_context_planner.py still read
    GROQ_API_KEY alone, unaffected by this."""
    keys = []
    for attr in ("GROQ_API_KEY", "GROQ_API_KEY_2", "GROQ_API_KEY_3"):
        key = (settings.CRAWLER.get(attr, "") or "").strip()
        if key:
            keys.append(key)
    return keys


def disambiguate_acronym_match(org_name, matched_terms, headline, summary="", body="",
                               org_context=""):
    """Return {"relevant": bool, "rationale": str} or None on any failure (no
    key, HTTP error, malformed response, or nothing to check).

    None means "couldn't check" and callers must fail OPEN (push as normal) —
    never treat None as a false-positive verdict. matched_terms should be the
    acronym term(s) that triggered the match, so the model reasons about the
    actual collision instead of guessing what matched.
    org_context is optional extra identity (country, full brand names) — without
    it the model only sees e.g. "FNBB" and wrongly rejects "FNB" coverage from
    Botswana as "First National Bank, not FNBB" (seen 2026-10-05).
    """
    api_keys = _groq_api_keys()
    if not api_keys:
        logger.warning("GROQ_API_KEY not set — skipping acronym disambiguation for '%s'", org_name)
        return None

    headline = (headline or "").strip()
    summary = (summary or "").strip()
    body = (body or "").strip()
    terms = [t for t in (matched_terms or []) if t and t.strip()]
    if not terms or (not headline and not summary and not body):
        return None

    # Same-order-of-magnitude excerpt cap as the platform's relevancy_ai.py —
    # a disambiguation judgment needs only a slice of a long crawled article.
    body_excerpt = body[:2000]
    user_prompt = (
        f"Organisation being monitored: {org_name}\n"
        + (f"About this organisation: {org_context.strip()}\n" if (org_context or "").strip() else "")
        + 
        f"Tracked acronym term(s) that matched: {', '.join(terms)}\n\n"
        f"Headline: {headline or '(none)'}\n"
        f"Summary: {summary or '(none provided)'}\n"
        f"Body excerpt: {body_excerpt or '(none provided)'}\n\n"
        "Return a JSON object with exactly these keys:\n"
        "{\n"
        '  "relevant": true | false,\n'
        '  "rationale": "<one sentence explaining why, naming what the matched term actually refers to here>"\n'
        "}"
    )

    payload = {
        "model": DEFAULT_MODEL,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }

    logger.info("relevancy_ai: checking acronym-only match (%s) for org '%s'",
                ', '.join(terms), org_name)
    _pace_before_call()

    # Try each configured key in order, falling back to the next on ANY
    # failure — same pattern as discovery/services/search_api.py's Tavily
    # fallback. In practice this is Groq's per-key/per-model daily token cap
    # (see the mass-ingest incident in this module's docstring), but a
    # revoked or network-flaky key degrades the same way, so there's no need
    # to special-case the status code.
    response = None
    for i, api_key in enumerate(api_keys):
        session = get_session()
        session.headers["Authorization"] = f"Bearer {api_key}"
        session.headers["Content-Type"] = "application/json"
        response = safe_post(GROQ_ENDPOINT, session=session, json=payload)
        if response is not None:
            break
        if i < len(api_keys) - 1:
            logger.warning("relevancy_ai: Groq request failed on key #%d — retrying with next configured key", i + 1)
    if response is None:
        return None

    try:
        content = response.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("relevancy_ai: couldn't parse Groq response for org '%s': %s", org_name, exc)
        return None

    relevant = data.get("relevant")
    if relevant not in _VALID:
        return None
    rationale = (data.get("rationale") or "").strip()[:500]
    return {"relevant": relevant, "rationale": rationale}
