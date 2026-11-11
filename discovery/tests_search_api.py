"""
Tests for discovery/services/search_api.py
Mocks all HTTP calls and settings — no real API keys needed.
"""
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings
from django.utils import timezone

from discovery.services.search_api import (
    search_bing, search_google, search_serper, search_searxng, search_tavily, search,
    _parse_social_relative_date,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

BING_RESPONSE = {
    "value": [
        {
            "url":           "https://news.example.com/gold-prices",
            "name":          "Gold prices hit record",
            "description":   "Gold reached an all-time high on Tuesday.",
            "datePublished": "2025-04-22T08:00:00Z",
        },
        {
            "url":           "https://news.example.com/mining-output",
            "name":          "Mining output rises 12%",
            "description":   "Southern African mining output increased sharply.",
            "datePublished": "2025-04-21T10:00:00Z",
        },
    ]
}

GOOGLE_RESPONSE = {
    "items": [
        {
            "link":    "https://news.example.com/lithium-supply",
            "title":   "Lithium supply chain report",
            "snippet": "Analysts warn of global lithium shortfall.",
        },
    ]
}

BING_SETTINGS = {
    "BING_API_KEY":        "fake-bing-key",
    "GOOGLE_NEWS_API_KEY": "",
    "GOOGLE_CSE_ID":       "",
    "USER_AGENT":          "TestBot/1.0",
    "REQUEST_TIMEOUT":     10,
    "MAX_LINKS_PER_PAGE":  50,
    "POLITENESS_DELAY":    0,
}

GOOGLE_SETTINGS = {
    "BING_API_KEY":        "",
    "GOOGLE_NEWS_API_KEY": "fake-google-key",
    "GOOGLE_CSE_ID":       "fake-cse-id",
    "USER_AGENT":          "TestBot/1.0",
    "REQUEST_TIMEOUT":     10,
    "MAX_LINKS_PER_PAGE":  50,
    "POLITENESS_DELAY":    0,
}

SERPER_RESPONSE = {
    "news": [
        {
            "link":    "https://news.example.com/load-shedding-update",
            "title":   "BPC load shedding update",
            "snippet": "Botswana Power Corporation announced a new schedule.",
            "date":    "2 hours ago",
        },
    ]
}

SERPER_SETTINGS = {
    "BING_API_KEY":        "",
    "GOOGLE_NEWS_API_KEY": "",
    "GOOGLE_CSE_ID":       "",
    "SERPER_API_KEY":      "fake-serper-key",
    "USER_AGENT":          "TestBot/1.0",
    "REQUEST_TIMEOUT":     10,
    "MAX_LINKS_PER_PAGE":  50,
    "POLITENESS_DELAY":    0,
}


SEARXNG_RESPONSE = {
    "results": [
        {
            "url":           "https://news.example.com/diamond-exports",
            "title":         "Diamond exports rebound",
            "content":       "Botswana diamond exports rose in the second quarter.",
            "publishedDate": "2025-04-22T08:00:00",
        },
    ]
}

SEARXNG_SETTINGS = {
    "SEARXNG_URL":         "http://searxng:8080",
    "USER_AGENT":          "TestBot/1.0",
    "REQUEST_TIMEOUT":     10,
    "MAX_LINKS_PER_PAGE":  50,
    "POLITENESS_DELAY":    0,
}


# Real content shape confirmed against a live Tavily Facebook-lead result
# (Yarona FM News's post announcing BPC restored power after an unplanned
# nationwide outage) — Tavily supplied no published_date at all for it.
FACEBOOK_POST_CONTENT = """## Yarona FM News's post

### Yarona FM News

2d  ·

BPC RESTORES POWER TO MOST AREAS AFTER UNPLANNED NATIONWIDE OUTAGE

Lights went out across parts of Botswana this morning, leaving many households and businesses without electricity."""

TAVILY_RESPONSE = {
    "results": [
        {
            "url":            "https://www.facebook.com/YaronaFMnewstherealstory/posts/bpc-restores-power",
            "title":          "Yarona FM News - BPC RESTORES POWER TO MOST AREAS AFTER...",
            "content":        FACEBOOK_POST_CONTENT,
            "published_date": "",
        },
    ]
}

TAVILY_SETTINGS = {
    "TAVILY_API_KEY":      "fake-tavily-key",
    "USER_AGENT":          "TestBot/1.0",
    "REQUEST_TIMEOUT":     10,
    "MAX_LINKS_PER_PAGE":  50,
    "POLITENESS_DELAY":    0,
}

TAVILY_TWO_KEY_SETTINGS = {**TAVILY_SETTINGS, "TAVILY_API_KEY_2": "fake-tavily-key-2"}


def _mock_response(data: dict) -> MagicMock:
    mock = MagicMock()
    mock.json.return_value = data
    return mock


# ── search_bing ───────────────────────────────────────────────────────────────

class SearchBingTests(TestCase):

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_returns_articles(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(BING_RESPONSE)):
            results = search_bing("gold mining")
        self.assertEqual(len(results), 2)

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_article_has_all_keys(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(BING_RESPONSE)):
            result = search_bing("gold mining")[0]
        for key in ("url", "title", "snippet", "published_at", "source_type"):
            self.assertIn(key, result)

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_source_type_is_search_api(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(BING_RESPONSE)):
            result = search_bing("gold mining")[0]
        self.assertEqual(result["source_type"], "search_api")

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_date_parsed_correctly(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(BING_RESPONSE)):
            result = search_bing("gold mining")[0]
        self.assertIsNotNone(result["published_at"])
        self.assertEqual(result["published_at"].year, 2025)

    @override_settings(CRAWLER={**BING_SETTINGS, "BING_API_KEY": ""})
    def test_returns_empty_when_no_api_key(self):
        results = search_bing("gold mining")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_returns_empty_on_network_failure(self):
        with patch("discovery.services.search_api.safe_get", return_value=None):
            results = search_bing("gold mining")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_entries_without_url_are_skipped(self):
        bad_response = {"value": [{"name": "No URL here", "description": "..."}]}
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(bad_response)):
            results = search_bing("gold")
        self.assertEqual(results, [])


# ── search_google ─────────────────────────────────────────────────────────────

class SearchGoogleTests(TestCase):

    @override_settings(CRAWLER=GOOGLE_SETTINGS)
    def test_returns_articles(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(GOOGLE_RESPONSE)):
            results = search_google("lithium")
        self.assertEqual(len(results), 1)

    @override_settings(CRAWLER=GOOGLE_SETTINGS)
    def test_source_type_is_search_api(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(GOOGLE_RESPONSE)):
            result = search_google("lithium")[0]
        self.assertEqual(result["source_type"], "search_api")

    @override_settings(CRAWLER={**GOOGLE_SETTINGS, "GOOGLE_NEWS_API_KEY": ""})
    def test_returns_empty_when_no_api_key(self):
        results = search_google("lithium")
        self.assertEqual(results, [])

    @override_settings(CRAWLER={**GOOGLE_SETTINGS, "GOOGLE_CSE_ID": ""})
    def test_returns_empty_when_no_cse_id(self):
        results = search_google("lithium")
        self.assertEqual(results, [])


# ── search_serper ─────────────────────────────────────────────────────────────

class SearchSerperTests(TestCase):

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_returns_articles(self):
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(SERPER_RESPONSE)):
            results = search_serper("BPC load shedding")
        self.assertEqual(len(results), 1)

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_source_type_is_search_api(self):
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(SERPER_RESPONSE)):
            result = search_serper("BPC load shedding")[0]
        self.assertEqual(result["source_type"], "search_api")

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_relative_date_parsed_correctly(self):
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(SERPER_RESPONSE)):
            result = search_serper("BPC load shedding")[0]
        self.assertIsNotNone(result["published_at"])
        # SERPER_RESPONSE's "date": "2 hours ago" should resolve to ~2h before now.
        delta = timezone.now() - result["published_at"]
        self.assertAlmostEqual(delta.total_seconds(), 2 * 3600, delta=60)

    @override_settings(CRAWLER={**SERPER_SETTINGS, "SERPER_API_KEY": ""})
    def test_returns_empty_when_no_api_key(self):
        results = search_serper("BPC load shedding")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_returns_empty_on_network_failure(self):
        with patch("discovery.services.search_api.safe_post", return_value=None):
            results = search_serper("BPC load shedding")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_entries_without_url_are_skipped(self):
        bad_response = {"news": [{"title": "No link here", "snippet": "..."}]}
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(bad_response)):
            results = search_serper("BPC")
        self.assertEqual(results, [])


# ── search_searxng ────────────────────────────────────────────────────────────

class SearchSearxngTests(TestCase):

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_returns_articles(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(SEARXNG_RESPONSE)):
            results = search_searxng("diamonds")
        self.assertEqual(len(results), 1)

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_source_type_is_search_api(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(SEARXNG_RESPONSE)):
            result = search_searxng("diamonds")[0]
        self.assertEqual(result["source_type"], "search_api")

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_absolute_date_parsed_correctly(self):
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(SEARXNG_RESPONSE)):
            result = search_searxng("diamonds")[0]
        self.assertIsNotNone(result["published_at"])

    @override_settings(CRAWLER={**SEARXNG_SETTINGS, "SEARXNG_URL": ""})
    def test_returns_empty_when_no_instance_url(self):
        results = search_searxng("diamonds")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_returns_empty_on_network_failure(self):
        with patch("discovery.services.search_api.safe_get", return_value=None):
            results = search_searxng("diamonds")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_entries_without_url_are_skipped(self):
        bad_response = {"results": [{"title": "No link here", "content": "..."}]}
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(bad_response)):
            results = search_searxng("diamonds")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_result_count_is_truncated_client_side(self):
        many = {"results": [
            {"url": f"https://news.example.com/{i}", "title": "t", "content": "c"}
            for i in range(5)
        ]}
        with patch("discovery.services.search_api.safe_get",
                   return_value=_mock_response(many)):
            results = search_searxng("diamonds", count=2)
        self.assertEqual(len(results), 2)


# ── search_tavily ────────────────────────────────────────────────────────────

class SearchTavilyTests(TestCase):

    @override_settings(CRAWLER=TAVILY_SETTINGS)
    def test_returns_articles(self):
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(TAVILY_RESPONSE)):
            results = search_tavily("BPC")
        self.assertEqual(len(results), 1)

    @override_settings(CRAWLER=TAVILY_SETTINGS)
    def test_facebook_post_with_no_published_date_falls_back_to_content_timestamp(self):
        # This is the exact bug found investigating why a real BPC nationwide
        # power-outage post looked like it happened "today" in the platform:
        # Tavily gave no published_date at all, and without this fallback the
        # result reaches fetcher/bridge.py's _published_date() with nothing
        # to go on, which silently stamps it as today.
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(TAVILY_RESPONSE)):
            result = search_tavily("BPC")[0]
        self.assertIsNotNone(result["published_at"])
        delta = timezone.now() - result["published_at"]
        self.assertAlmostEqual(delta.total_seconds(), 2 * 86400, delta=60)

    @override_settings(CRAWLER={**TAVILY_SETTINGS, "TAVILY_API_KEY": ""})
    def test_returns_empty_when_no_api_key(self):
        results = search_tavily("BPC")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=TAVILY_SETTINGS)
    def test_returns_empty_on_network_failure(self):
        with patch("discovery.services.search_api.safe_post", return_value=None):
            results = search_tavily("BPC")
        self.assertEqual(results, [])

    @override_settings(CRAWLER=TAVILY_TWO_KEY_SETTINGS)
    def test_falls_back_to_second_key_when_first_fails(self):
        # First call (primary key) fails — e.g. HTTP 432, quota exceeded —
        # second call (TAVILY_API_KEY_2) succeeds.
        with patch("discovery.services.search_api.safe_post",
                   side_effect=[None, _mock_response(TAVILY_RESPONSE)]) as mock_post:
            results = search_tavily("BPC")
        self.assertEqual(len(results), 1)
        self.assertEqual(mock_post.call_count, 2)

    @override_settings(CRAWLER=TAVILY_TWO_KEY_SETTINGS)
    def test_returns_empty_when_both_keys_fail(self):
        with patch("discovery.services.search_api.safe_post",
                   side_effect=[None, None]) as mock_post:
            results = search_tavily("BPC")
        self.assertEqual(results, [])
        self.assertEqual(mock_post.call_count, 2)

    @override_settings(CRAWLER=TAVILY_SETTINGS)
    def test_single_key_configured_only_tries_once(self):
        with patch("discovery.services.search_api.safe_post",
                   return_value=_mock_response(TAVILY_RESPONSE)) as mock_post:
            search_tavily("BPC")
        self.assertEqual(mock_post.call_count, 1)


# ── _parse_social_relative_date ─────────────────────────────────────────────

class ParseSocialRelativeDateTests(TestCase):

    def test_parses_days(self):
        result = _parse_social_relative_date("Some Page\n\n2d  ·\n\nPost text here.")
        delta = timezone.now() - result
        self.assertAlmostEqual(delta.total_seconds(), 2 * 86400, delta=60)

    def test_parses_hours(self):
        result = _parse_social_relative_date("Some Page\n\n5h  ·\n\nPost text here.")
        delta = timezone.now() - result
        self.assertAlmostEqual(delta.total_seconds(), 5 * 3600, delta=60)

    def test_parses_weeks(self):
        result = _parse_social_relative_date("Some Page\n\n3w\n\nPost text here.")
        delta = timezone.now() - result
        self.assertAlmostEqual(delta.total_seconds(), 3 * 7 * 86400, delta=60)

    def test_no_match_returns_none(self):
        self.assertIsNone(_parse_social_relative_date("A normal article mentioning 2026 and page 4."))

    def test_number_inside_a_sentence_is_not_matched(self):
        # Must not fire on a bare number that merely happens to sit near a
        # single-letter word on its own line elsewhere in the post body.
        self.assertIsNone(_parse_social_relative_date("We raised P100 million over 5 years for this."))

    def test_empty_and_none_return_none(self):
        self.assertIsNone(_parse_social_relative_date(""))
        self.assertIsNone(_parse_social_relative_date(None))


# ── search() dispatcher ───────────────────────────────────────────────────────

class SearchDispatcherTests(TestCase):

    @override_settings(CRAWLER=BING_SETTINGS)
    def test_dispatches_to_bing(self):
        with patch("discovery.services.search_api.search_bing",
                   return_value=[]) as mock_bing:
            search("gold", provider="bing")
        mock_bing.assert_called_once_with("gold")

    @override_settings(CRAWLER=GOOGLE_SETTINGS)
    def test_dispatches_to_google(self):
        with patch("discovery.services.search_api.search_google",
                   return_value=[]) as mock_google:
            search("gold", provider="google")
        mock_google.assert_called_once_with("gold")

    @override_settings(CRAWLER=SERPER_SETTINGS)
    def test_dispatches_to_serper(self):
        with patch("discovery.services.search_api.search_serper",
                   return_value=[]) as mock_serper:
            search("gold", provider="serper")
        mock_serper.assert_called_once_with("gold")

    @override_settings(CRAWLER=SEARXNG_SETTINGS)
    def test_dispatches_to_searxng(self):
        with patch("discovery.services.search_api.search_searxng",
                   return_value=[]) as mock_searxng:
            search("gold", provider="searxng")
        mock_searxng.assert_called_once_with("gold")

    def test_raises_on_unknown_provider(self):
        with self.assertRaises(ValueError):
            search("gold", provider="yahoo")