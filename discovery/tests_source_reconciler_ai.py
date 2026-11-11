"""
Tests for discovery/services/source_reconciler_ai.py
Mocks the Groq HTTP call (via safe_post), same pattern as
tests_geo_context_planner.py — no real API keys or network calls needed.
"""
import json
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from discovery.services.source_reconciler_ai import pick_matching_article

POST = {
    "url":      "https://facebook.com/mmegi/posts/123",
    "platform": "facebook",
    "title":    "",
    "text":     "BREAKING: Government announces new mining royalty framework",
}

CANDIDATES = [
    {"url": "https://mmegi.bw/business/gov-mining-royalty-framework/",
     "title": "Government unveils new mining royalty framework",
     "snippet": "The Ministry of Minerals today announced a revised royalty framework for the mining sector."},
    {"url": "https://mmegi.bw/sport/local-football-roundup/",
     "title": "Local football roundup",
     "snippet": "This week's football results from the Premier League."},
]

_BASE_SETTINGS = {
    "USER_AGENT":         "TestBot/1.0",
    "REQUEST_TIMEOUT":    10,
    "MAX_LINKS_PER_PAGE": 50,
    "POLITENESS_DELAY":   0,
}
NO_KEY_SETTINGS = {**_BASE_SETTINGS, "GROQ_API_KEY": ""}
WITH_KEY_SETTINGS = {**_BASE_SETTINGS, "GROQ_API_KEY": "fake-groq-key"}


def _mock_groq_response(payload: dict) -> MagicMock:
    mock = MagicMock()
    mock.json.return_value = {"choices": [{"message": {"content": json.dumps(payload)}}]}
    return mock


class PickMatchingArticleTests(TestCase):

    @override_settings(CRAWLER=NO_KEY_SETTINGS)
    def test_no_api_key_returns_none_without_calling_groq(self):
        with patch("discovery.services.source_reconciler_ai.safe_post") as mock_post:
            result = pick_matching_article(POST, CANDIDATES)
        mock_post.assert_not_called()
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_no_candidates_returns_none_without_calling_groq(self):
        with patch("discovery.services.source_reconciler_ai.safe_post") as mock_post:
            result = pick_matching_article(POST, [])
        mock_post.assert_not_called()
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_confident_grounded_match_is_kept(self):
        payload = {"match": True, "url": CANDIDATES[0]["url"], "confidence": "high",
                   "reasoning": "Same royalty framework announcement, same ministry."}
        with patch("discovery.services.source_reconciler_ai.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = pick_matching_article(POST, CANDIDATES)

        self.assertIsNotNone(result)
        self.assertEqual(result["url"], CANDIDATES[0]["url"])
        self.assertEqual(result["confidence"], "high")

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_no_match_is_none(self):
        payload = {"match": False, "reasoning": "Nothing here is the same story."}
        with patch("discovery.services.source_reconciler_ai.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = pick_matching_article(POST, CANDIDATES)
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_ungrounded_url_is_dropped(self):
        # The model cited a URL that wasn't actually in the candidate set —
        # this is the check that matters most, same discipline as
        # geo_context_planner.py's source_url grounding check.
        payload = {"match": True, "url": "https://mmegi.bw/made-up-article/", "confidence": "high",
                   "reasoning": "..."}
        with patch("discovery.services.source_reconciler_ai.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = pick_matching_article(POST, CANDIDATES)
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_low_confidence_match_is_treated_as_no_match(self):
        payload = {"match": True, "url": CANDIDATES[0]["url"], "confidence": "low",
                   "reasoning": "Plausible but not sure."}
        with patch("discovery.services.source_reconciler_ai.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = pick_matching_article(POST, CANDIDATES)
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_call_failure_returns_none(self):
        with patch("discovery.services.source_reconciler_ai.safe_post", return_value=None):
            result = pick_matching_article(POST, CANDIDATES)
        self.assertIsNone(result)

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    def test_unparseable_response_returns_none(self):
        mock = MagicMock()
        mock.json.return_value = {"choices": [{"message": {"content": "not json"}}]}
        with patch("discovery.services.source_reconciler_ai.safe_post", return_value=mock):
            result = pick_matching_article(POST, CANDIDATES)
        self.assertIsNone(result)
