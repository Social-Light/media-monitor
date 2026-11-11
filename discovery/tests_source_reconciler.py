"""
Tests for discovery/services/source_reconciler.py

The LLM judge (source_reconciler_ai.pick_matching_article) and the search
dispatcher (search_api.search) are mocked throughout — this module's own job
is the gating, query-building, candidate-filtering, and fetch/cross-link
orchestration around those two, not re-testing either of them (see
tests_source_reconciler_ai.py and tests_search_api.py for that).
"""
from unittest.mock import patch

from django.test import TestCase

from core.models import URLStatusChoices
from discovery.models import DiscoveredURL, SeedSource, SourceType
from discovery.services.source_reconciler import (
    _build_query,
    _url_matches_domain,
    reconcile_social_post,
)
from fetcher.models import FetchedPage, ParsedArticle

_counter = 0


def _uid():
    global _counter
    _counter += 1
    return _counter


def make_outlet_seed(**kwargs):
    uid = _uid()
    defaults = dict(
        name=f"Outlet Page {uid}",
        url=f"https://apify.example/social/{uid}",
        source_type=SourceType.SOCIAL,
        meta={"reconcile_source": True, "outlet_domains": ["mmegi.bw"]},
    )
    defaults.update(kwargs)
    return SeedSource.objects.create(**defaults)


def make_parsed_article(seed, url: str, text: str = "short caption", signals=None) -> ParsedArticle:
    uid = _uid()
    discovered = DiscoveredURL.objects.create(
        seed=seed, url=url, status=URLStatusChoices.PARSED,
    )
    fetched = FetchedPage.objects.create(
        discovered_url=discovered, status_code=200, raw_html=text,
    )
    return ParsedArticle.objects.create(
        fetched_page=fetched, title=f"Post {uid}", body_text=text, summary=text,
        source_domain="facebook.com", signals=signals or {},
    )


def make_post(**kwargs):
    post = {
        "url":      "https://facebook.com/mmegi/posts/1",
        "platform": "facebook",
        "title":    "",
        "text":     "Government unveils new mining royalty framework",
    }
    post.update(kwargs)
    return post


CANDIDATES = [
    {"url": "https://mmegi.bw/business/gov-mining-royalty-framework/",
     "title": "Government unveils new mining royalty framework",
     "snippet": "..."},
]
DECISION = {"url": CANDIDATES[0]["url"], "confidence": "high", "reasoning": "Same story."}


def _fake_fetch_and_parse(discovered_url):
    """Stand-in for fetcher.services.fetch_and_parse — creates the
    FetchedPage/ParsedArticle chain a real fetch/parse run would, without any
    network call or newspaper3k dependency."""
    fetched = FetchedPage.objects.create(discovered_url=discovered_url, status_code=200, raw_html="<html></html>")
    ParsedArticle.objects.create(
        fetched_page=fetched, title="Government unveils new mining royalty framework",
        body_text="Full article body from mmegi.bw...", source_domain="mmegi.bw",
    )
    return {"url": discovered_url.url, "status": "ok", "title": "...", "words": 500}


class BuildQueryTests(TestCase):
    def test_prefers_real_title(self):
        post = make_post(title="Government unveils new mining royalty framework")
        self.assertEqual(_build_query(post), "Government unveils new mining royalty framework")

    def test_falls_back_to_first_sentence_of_text(self):
        post = make_post(title="", text="Big news today. #mining #botswana https://fb.com/x 🎉")
        self.assertEqual(_build_query(post), "Big news today.")

    def test_strips_hashtags_urls_and_emoji_before_falling_back(self):
        post = make_post(title="", text="mining botswana https://fb.com/x 🎉 #royalty framework announced")
        query = _build_query(post)
        self.assertNotIn("#", query)
        self.assertNotIn("http", query)

    def test_empty_post_yields_empty_query(self):
        self.assertEqual(_build_query(make_post(title="", text="")), "")


class UrlMatchesDomainTests(TestCase):
    def test_exact_and_subdomain_match(self):
        self.assertTrue(_url_matches_domain("https://mmegi.bw/x", "mmegi.bw"))
        self.assertTrue(_url_matches_domain("https://www.mmegi.bw/x", "mmegi.bw"))
        self.assertTrue(_url_matches_domain("https://news.mmegi.bw/x", "mmegi.bw"))

    def test_unrelated_domain_does_not_match(self):
        self.assertFalse(_url_matches_domain("https://notmmegi.bw/x", "mmegi.bw"))
        self.assertFalse(_url_matches_domain("https://example.com/mmegi.bw", "mmegi.bw"))


class ReconcileSocialPostGatingTests(TestCase):
    def test_disabled_seed_is_a_noop(self):
        seed = make_outlet_seed(meta={})
        article = make_parsed_article(seed, "https://facebook.com/mmegi/posts/1")
        with patch("discovery.services.source_reconciler.search") as mock_search:
            result = reconcile_social_post(seed, make_post(), article)
        mock_search.assert_not_called()
        self.assertEqual(result, {"reconciled": False, "reason": "not_enabled"})

    def test_missing_outlet_domains_is_a_noop(self):
        seed = make_outlet_seed(meta={"reconcile_source": True})
        article = make_parsed_article(seed, "https://facebook.com/mmegi/posts/1")
        with patch("discovery.services.source_reconciler.search") as mock_search:
            result = reconcile_social_post(seed, make_post(), article)
        mock_search.assert_not_called()
        self.assertEqual(result["reason"], "no_outlet_domains")

    def test_already_substantial_post_is_skipped(self):
        seed = make_outlet_seed()
        article = make_parsed_article(seed, "https://facebook.com/mmegi/posts/1")
        long_post = make_post(text="x" * 700)
        with patch("discovery.services.source_reconciler.search") as mock_search:
            result = reconcile_social_post(seed, long_post, article)
        mock_search.assert_not_called()
        self.assertEqual(result["reason"], "post_already_substantial")

    def test_no_candidates_found(self):
        seed = make_outlet_seed()
        article = make_parsed_article(seed, "https://facebook.com/mmegi/posts/1")
        with patch("discovery.services.source_reconciler.search", return_value=[]):
            result = reconcile_social_post(seed, make_post(), article)
        self.assertEqual(result, {"reconciled": False, "reason": "no_candidates"})

    def test_llm_finds_no_confident_match(self):
        seed = make_outlet_seed()
        article = make_parsed_article(seed, "https://facebook.com/mmegi/posts/1")
        with patch("discovery.services.source_reconciler.search", return_value=CANDIDATES), \
             patch("discovery.services.source_reconciler.pick_matching_article", return_value=None):
            result = reconcile_social_post(seed, make_post(), article)
        self.assertEqual(result, {"reconciled": False, "reason": "no_confident_match"})


class ReconcileSocialPostMatchTests(TestCase):
    def setUp(self):
        self.seed = make_outlet_seed()
        self.post = make_post()
        self.article = make_parsed_article(self.seed, self.post["url"], text=self.post["text"])

    def test_confident_match_fetches_and_cross_links(self):
        with patch("discovery.services.source_reconciler.search", return_value=CANDIDATES), \
             patch("discovery.services.source_reconciler.pick_matching_article", return_value=DECISION), \
             patch("fetcher.services.fetch_and_parse", side_effect=_fake_fetch_and_parse):
            result = reconcile_social_post(self.seed, self.post, self.article)

        self.assertTrue(result["reconciled"])
        self.assertEqual(result["matched_url"], CANDIDATES[0]["url"])
        self.assertFalse(result["reused_existing"])

        new_article = ParsedArticle.objects.get(pk=result["new_article_id"])
        self.assertEqual(new_article.source_domain, "mmegi.bw")
        self.assertEqual(new_article.signals["reconciled_from_social_post_id"], self.article.pk)
        self.assertEqual(new_article.signals["reconciled_from_social_post_url"], self.post["url"])

        self.article.refresh_from_db()
        self.assertEqual(self.article.signals["reconciled_article_id"], new_article.pk)
        self.assertEqual(self.article.signals["reconciled_article_url"], CANDIDATES[0]["url"])
        self.assertEqual(self.article.signals["reconciled_confidence"], "high")

        self.assertTrue(DiscoveredURL.objects.filter(url=CANDIDATES[0]["url"], seed=self.seed).exists())

    def test_fetch_failure_is_reported_not_raised(self):
        with patch("discovery.services.source_reconciler.search", return_value=CANDIDATES), \
             patch("discovery.services.source_reconciler.pick_matching_article", return_value=DECISION), \
             patch("fetcher.services.fetch_and_parse", return_value={"url": CANDIDATES[0]["url"],
                                                                       "status": "fetch_failed"}):
            result = reconcile_social_post(self.seed, self.post, self.article)

        self.assertFalse(result["reconciled"])
        self.assertEqual(result["reason"], "fetch_failed")

    def test_already_known_url_is_linked_without_refetching(self):
        # Some other seed/run already captured this exact URL — reconciliation
        # should link to it, not fetch it a second time.
        other_seed = make_outlet_seed(source_type=SourceType.RSS, meta={})
        existing_article = make_parsed_article(other_seed, CANDIDATES[0]["url"], text="already-known full text")

        with patch("discovery.services.source_reconciler.search", return_value=CANDIDATES), \
             patch("discovery.services.source_reconciler.pick_matching_article", return_value=DECISION), \
             patch("fetcher.services.fetch_and_parse") as mock_fetch:
            result = reconcile_social_post(self.seed, self.post, self.article)

        mock_fetch.assert_not_called()
        self.assertTrue(result["reconciled"])
        self.assertTrue(result["reused_existing"])
        self.assertEqual(result["new_article_id"], existing_article.pk)

        self.article.refresh_from_db()
        self.assertEqual(self.article.signals["reconciled_article_id"], existing_article.pk)

    def test_already_known_but_unparsed_url_is_left_alone(self):
        DiscoveredURL.objects.create(
            seed=self.seed, url=CANDIDATES[0]["url"], status=URLStatusChoices.PENDING,
        )
        with patch("discovery.services.source_reconciler.search", return_value=CANDIDATES), \
             patch("discovery.services.source_reconciler.pick_matching_article", return_value=DECISION), \
             patch("fetcher.services.fetch_and_parse") as mock_fetch:
            result = reconcile_social_post(self.seed, self.post, self.article)

        mock_fetch.assert_not_called()
        self.assertFalse(result["reconciled"])
        self.assertEqual(result["reason"], "already_known_unparsed")
