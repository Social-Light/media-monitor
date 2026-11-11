"""
Tests for fetcher/relevancy_ai.py (disambiguate_acronym_match) and bridge.py's
_acronym_only_match / _passes_acronym_check gate.

Mocks the Groq HTTP call via safe_post, same pattern as
discovery/tests_geo_context_planner.py — no real API keys or network calls.
"""
import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

import fetcher.relevancy_ai as relevancy_ai
from fetcher.bridge import _acronym_only_match, _passes_acronym_check
from fetcher.relevancy_ai import disambiguate_acronym_match

_BASE_SETTINGS = {"REQUEST_TIMEOUT": 10, "USER_AGENT": "TestBot/1.0"}
NO_KEY_SETTINGS = {**_BASE_SETTINGS, "GROQ_API_KEY": ""}
WITH_KEY_SETTINGS = {**_BASE_SETTINGS, "GROQ_API_KEY": "fake-groq-key"}
WITH_FALLBACK_SETTINGS = {
    **_BASE_SETTINGS, "GROQ_API_KEY": "fake-groq-key", "GROQ_API_KEY_2": "fake-groq-key-2",
}


def _mock_groq_response(payload: dict) -> MagicMock:
    mock = MagicMock()
    mock.json.return_value = {"choices": [{"message": {"content": json.dumps(payload)}}]}
    return mock


class _KW:
    def __init__(self, keyword, is_acronym=False):
        self.keyword = keyword
        self.is_acronym = is_acronym


class DisambiguateAcronymMatchTests(SimpleTestCase):

    def setUp(self):
        relevancy_ai._call_log.clear()

    @override_settings(CRAWLER=NO_KEY_SETTINGS)
    def test_no_api_key_returns_none_without_calling_groq(self):
        with patch("fetcher.relevancy_ai.safe_post") as mock_post:
            result = disambiguate_acronym_match("EFF", ["EFF"], "Some headline")
        mock_post.assert_not_called()
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_no_matched_terms_returns_none_without_calling_groq(self):
        with patch("fetcher.relevancy_ai.safe_post") as mock_post:
            result = disambiguate_acronym_match("EFF", [], "Some headline")
        mock_post.assert_not_called()
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_relevant_verdict_parsed(self):
        payload = {"relevant": True, "rationale": "Coverage is about the EFF political party."}
        with patch("fetcher.relevancy_ai.safe_post", return_value=_mock_groq_response(payload)):
            result = disambiguate_acronym_match(
                "Economic Freedom Fighters", ["EFF"],
                "EFF condemns municipal collapse", "", "The EFF said today...",
            )
        self.assertEqual(result, {"relevant": True, "rationale": payload["rationale"]})

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_false_positive_verdict_parsed(self):
        payload = {"relevant": False, "rationale": "This is about the Electronic Frontier Foundation."}
        with patch("fetcher.relevancy_ai.safe_post", return_value=_mock_groq_response(payload)):
            result = disambiguate_acronym_match(
                "Economic Freedom Fighters", ["EFF"],
                "EFF sues over digital privacy law", "", "The Electronic Frontier Foundation...",
            )
        self.assertEqual(result["relevant"], False)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_http_failure_returns_none(self):
        with patch("fetcher.relevancy_ai.safe_post", return_value=None):
            result = disambiguate_acronym_match("EFF", ["EFF"], "Some headline")
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_malformed_response_returns_none(self):
        mock = MagicMock()
        mock.json.return_value = {"choices": [{"message": {"content": "not json"}}]}
        with patch("fetcher.relevancy_ai.safe_post", return_value=mock):
            result = disambiguate_acronym_match("EFF", ["EFF"], "Some headline")
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_FALLBACK_SETTINGS)
    def test_falls_back_to_second_key_when_first_fails(self):
        # This is the exact scenario the 2026-09-18 incident needed: the
        # primary key's daily cap is exhausted, but a second key still works.
        payload = {"relevant": True, "rationale": "Genuinely about the EFF."}
        with patch("fetcher.relevancy_ai.safe_post",
                   side_effect=[None, _mock_groq_response(payload)]) as mock_post:
            result = disambiguate_acronym_match("EFF", ["EFF"], "EFF headline", "", "body")
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(result, {"relevant": True, "rationale": payload["rationale"]})

    @override_settings(CRAWLER=WITH_FALLBACK_SETTINGS)
    def test_returns_none_when_every_key_fails(self):
        with patch("fetcher.relevancy_ai.safe_post", side_effect=[None, None]) as mock_post:
            result = disambiguate_acronym_match("EFF", ["EFF"], "EFF headline", "", "body")
        self.assertEqual(mock_post.call_count, 2)
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_no_fallback_configured_makes_exactly_one_attempt(self):
        with patch("fetcher.relevancy_ai.safe_post", return_value=None) as mock_post:
            disambiguate_acronym_match("EFF", ["EFF"], "EFF headline", "", "body")
        self.assertEqual(mock_post.call_count, 1)


class AcronymOnlyMatchTests(SimpleTestCase):

    def test_all_matched_terms_are_acronyms(self):
        keywords = [_KW("EFF", is_acronym=True), _KW("Julius Malema")]
        self.assertTrue(_acronym_only_match(keywords, ["EFF"]))

    def test_mixed_match_is_not_acronym_only(self):
        keywords = [_KW("EFF", is_acronym=True), _KW("Julius Malema")]
        self.assertFalse(_acronym_only_match(keywords, ["EFF", "Julius Malema"]))

    def test_no_acronym_keywords_at_all(self):
        keywords = [_KW("Julius Malema")]
        self.assertFalse(_acronym_only_match(keywords, ["Julius Malema"]))

    def test_empty_match(self):
        keywords = [_KW("EFF", is_acronym=True)]
        self.assertFalse(_acronym_only_match(keywords, []))


class _Org:
    def __init__(self, name):
        self.name = name


class PassesAcronymCheckTests(SimpleTestCase):

    def test_non_acronym_match_skips_ai_call_entirely(self):
        keywords = [_KW("Julius Malema")]
        with patch("fetcher.bridge.disambiguate_acronym_match") as mock_check:
            allow, ai_relevant, ai_rationale = _passes_acronym_check(
                _Org("EFF"), keywords, ["Julius Malema"], "headline", "summary", "body",
            )
        mock_check.assert_not_called()
        self.assertTrue(allow)
        self.assertIsNone(ai_relevant)
        self.assertEqual(ai_rationale, "")

    def test_acronym_only_match_rejected_blocks_creation(self):
        keywords = [_KW("EFF", is_acronym=True)]
        with patch("fetcher.bridge.disambiguate_acronym_match",
                   return_value={"relevant": False, "rationale": "Electronic Frontier Foundation."}):
            allow, ai_relevant, ai_rationale = _passes_acronym_check(
                _Org("Economic Freedom Fighters"), keywords, ["EFF"], "h", "s", "b",
            )
        self.assertFalse(allow)
        self.assertFalse(ai_relevant)
        self.assertEqual(ai_rationale, "Electronic Frontier Foundation.")

    def test_acronym_only_match_confirmed_allows_creation(self):
        keywords = [_KW("EFF", is_acronym=True)]
        with patch("fetcher.bridge.disambiguate_acronym_match",
                   return_value={"relevant": True, "rationale": "Genuinely about the party."}):
            allow, ai_relevant, ai_rationale = _passes_acronym_check(
                _Org("Economic Freedom Fighters"), keywords, ["EFF"], "h", "s", "b",
            )
        self.assertTrue(allow)
        self.assertTrue(ai_relevant)
        self.assertEqual(ai_rationale, "Genuinely about the party.")

    def test_ai_check_failure_fails_open(self):
        keywords = [_KW("EFF", is_acronym=True)]
        with patch("fetcher.bridge.disambiguate_acronym_match", return_value=None):
            allow, ai_relevant, ai_rationale = _passes_acronym_check(
                _Org("Economic Freedom Fighters"), keywords, ["EFF"], "h", "s", "b",
            )
        self.assertTrue(allow)
        self.assertIsNone(ai_relevant)
        self.assertEqual(ai_rationale, "")


class PaceBeforeCallTests(SimpleTestCase):
    """
    _pace_before_call() must be a no-op under normal, sparse, real-time usage
    and only ever sleep once a mass ingest has burned through the per-minute
    budget — see the 2026-09-18 incident in relevancy_ai.py's module docstring.
    """

    def setUp(self):
        relevancy_ai._call_log.clear()

    def tearDown(self):
        relevancy_ai._call_log.clear()

    def test_light_load_never_sleeps(self):
        # A handful of calls, as a real-time crawl would make, must never sleep.
        with patch("fetcher.relevancy_ai.time.sleep") as mock_sleep:
            for _ in range(5):
                relevancy_ai._pace_before_call()
        mock_sleep.assert_not_called()

    def test_heavy_burst_paces_instead_of_bursting(self):
        # Enough back-to-back calls to exceed _SAFE_TOKENS_PER_WINDOW must
        # trigger at least one sleep — this is the mass-ingest case that
        # caused the 2026-09-18 429 storm. Uses a fake clock that only
        # advances when "slept", so a real sleep is never actually taken but
        # the wait-for-budget loop still converges instead of spinning.
        calls_to_exceed_budget = (
            relevancy_ai._SAFE_TOKENS_PER_WINDOW // relevancy_ai._ESTIMATED_TOKENS_PER_CALL
        ) + 1
        fake_now = [1_000_000.0]

        def fake_sleep(seconds):
            fake_now[0] += seconds

        with patch("fetcher.relevancy_ai.time.monotonic", side_effect=lambda: fake_now[0]), \
             patch("fetcher.relevancy_ai.time.sleep", side_effect=fake_sleep) as mock_sleep:
            for _ in range(calls_to_exceed_budget):
                relevancy_ai._pace_before_call()
        mock_sleep.assert_called()

    def test_reserved_budget_tracked_immediately(self):
        # Each accepted call must be logged so the NEXT call sees it — not
        # just checked-and-forgotten (that would let a burst all pass through
        # before any of them are accounted for).
        relevancy_ai._pace_before_call()
        self.assertEqual(len(relevancy_ai._call_log), 1)
        relevancy_ai._pace_before_call()
        self.assertEqual(len(relevancy_ai._call_log), 2)

    def test_old_entries_age_out_of_the_window(self):
        # A call logged just outside the window must not count against budget.
        stale_time = __import__("time").monotonic() - relevancy_ai._WINDOW_SECONDS - 1
        relevancy_ai._call_log.append((stale_time, relevancy_ai._SAFE_TOKENS_PER_WINDOW))
        with patch("fetcher.relevancy_ai.time.sleep") as mock_sleep:
            relevancy_ai._pace_before_call()
        mock_sleep.assert_not_called()
        # The stale entry should have been evicted, leaving only the new one.
        self.assertEqual(len(relevancy_ai._call_log), 1)
