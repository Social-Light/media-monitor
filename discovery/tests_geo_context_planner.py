"""
Tests for discovery/services/geo_context_planner.py
Mocks the SearXNG search call and the Groq HTTP call (via safe_post, same
pattern as tests_search_api.py) — no real API keys or network calls needed.
"""
import json
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from discovery.services.geo_context_planner import plan_geo_context_queries


ORG_CONTEXT = {
    "name": "Acme Bank",
    "industry": "Banking & Financial Services",
    "country": "Botswana",
    "brand_keywords": ["Acme Bank"],
    "competitors": ["Rival Bank"],
}

SNIPPETS = [
    {"title": "Zimbabwe currency devalued again", "snippet": "The Zimbabwean dollar fell sharply this week.",
     "url": "https://news.example.com/zim-currency"},
    {"title": "SADC ministers meet on trade policy", "snippet": "Regional finance ministers discussed tariffs.",
     "url": "https://news.example.com/sadc-trade"},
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


class PlanGeoContextQueriesTests(TestCase):

    @override_settings(CRAWLER=NO_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_no_api_key_returns_empty_without_calling_groq(self, mock_gather):
        with patch("discovery.services.geo_context_planner.safe_post") as mock_post:
            result = plan_geo_context_queries(ORG_CONTEXT)
        mock_post.assert_not_called()
        self.assertEqual(result, [])

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=[])
    def test_no_snippets_returns_empty_without_calling_groq(self, mock_gather):
        # No search results this run — nothing to reason about, and no API
        # call should be attempted at all (nothing to spend tokens on).
        with patch("discovery.services.geo_context_planner.safe_post") as mock_post:
            result = plan_geo_context_queries(ORG_CONTEXT)
        mock_post.assert_not_called()
        self.assertEqual(result, [])

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_grounded_proposal_is_kept(self, mock_gather):
        payload = {
            "queries": [{
                "query": "Zimbabwe currency Botswana retailers",
                "keyword_filter": ["zimbabwe", "currency"],
                "rationale": "A weaker Zim dollar affects cross-border retail exposure.",
                "source_url": "https://news.example.com/zim-currency",
            }]
        }
        with patch("discovery.services.geo_context_planner.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = plan_geo_context_queries(ORG_CONTEXT)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["query"], "Zimbabwe currency Botswana retailers")
        self.assertEqual(result[0]["source_url"], "https://news.example.com/zim-currency")

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_ungrounded_proposal_is_dropped(self, mock_gather):
        # source_url doesn't match anything actually in SNIPPETS — the model
        # invented or misattributed it, so this must not survive. This is
        # the check that matters most now that the reasoning model (Groq)
        # is a weaker instruction-follower than Claude was.
        payload = {
            "queries": [{
                "query": "Some invented development",
                "keyword_filter": ["invented"],
                "rationale": "Not backed by a real snippet.",
                "source_url": "https://not-a-real-snippet.example.com/",
            }]
        }
        with patch("discovery.services.geo_context_planner.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = plan_geo_context_queries(ORG_CONTEXT)

        self.assertEqual(result, [])

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_network_failure_returns_empty(self, mock_gather):
        with patch("discovery.services.geo_context_planner.safe_post", return_value=None):
            result = plan_geo_context_queries(ORG_CONTEXT)
        self.assertEqual(result, [])

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_malformed_response_returns_empty(self, mock_gather):
        bad_response = MagicMock()
        bad_response.json.return_value = {"unexpected": "shape"}
        with patch("discovery.services.geo_context_planner.safe_post", return_value=bad_response):
            result = plan_geo_context_queries(ORG_CONTEXT)
        self.assertEqual(result, [])

    @override_settings(CRAWLER=WITH_KEY_SETTINGS)
    @patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS)
    def test_non_json_content_returns_empty(self, mock_gather):
        bad_response = MagicMock()
        bad_response.json.return_value = {"choices": [{"message": {"content": "not json at all"}}]}
        with patch("discovery.services.geo_context_planner.safe_post", return_value=bad_response):
            result = plan_geo_context_queries(ORG_CONTEXT)
        self.assertEqual(result, [])

    def test_results_capped_at_max_queries(self):
        from discovery.services import geo_context_planner as mod

        payload = {
            "queries": [
                {
                    "query": f"topic {i}",
                    "keyword_filter": ["x"],
                    "rationale": "r",
                    "source_url": SNIPPETS[0]["url"],
                }
                for i in range(mod.MAX_QUERIES + 3)
            ]
        }
        with override_settings(CRAWLER=WITH_KEY_SETTINGS), \
             patch("discovery.services.geo_context_planner._gather_snippets", return_value=SNIPPETS), \
             patch("discovery.services.geo_context_planner.safe_post",
                   return_value=_mock_groq_response(payload)):
            result = plan_geo_context_queries(ORG_CONTEXT)

        self.assertEqual(len(result), mod.MAX_QUERIES)


class GatherSnippetsTests(TestCase):

    @patch("discovery.services.geo_context_planner.search_searxng")
    def test_dedupes_and_caps_across_broad_queries(self, mock_search):
        # Same URL turns up under two different broad queries — must only
        # appear once in the final snippet set.
        mock_search.return_value = [
            {"title": "T", "snippet": "S", "url": "https://news.example.com/dup"},
        ]
        from discovery.services.geo_context_planner import _gather_snippets

        snippets = _gather_snippets("Botswana", "Banking & Financial Services")
        urls = [s["url"] for s in snippets]
        self.assertEqual(len(urls), len(set(urls)))

    @patch("discovery.services.geo_context_planner.search_searxng", side_effect=Exception("network error"))
    def test_search_failure_does_not_raise(self, mock_search):
        from discovery.services.geo_context_planner import _gather_snippets

        snippets = _gather_snippets("Botswana", "Banking & Financial Services")
        self.assertEqual(snippets, [])
