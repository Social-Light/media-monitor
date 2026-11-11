"""
Tests for discovery/services/__init__.py  (run_discovery dispatcher)

Each test creates a real SeedSource in the DB and patches the underlying
adapter so no network calls are made.
"""
from unittest.mock import patch

from django.test import TestCase

from discovery.models import SeedSource, SourceType
from discovery.services import run_discovery

# A minimal article dict every mock adapter returns
FAKE_ARTICLE = {
    "url":          "https://example.com/article/1",
    "title":        "Test Article",
    "snippet":      "A snippet.",
    "published_at": None,
    "source_type":  "rss",
}


def make_seed(source_type, url="https://example.com/feed", name=None, **kwargs) -> SeedSource:
    return SeedSource.objects.create(
        name=name or f"Test {source_type}",
        url=url,
        source_type=source_type,
        **kwargs,
    )


class RunDiscoveryDispatcherTests(TestCase):

    # ── RSS ───────────────────────────────────────────────────────────────────

    def test_rss_calls_fetch_feed(self):
        seed = make_seed(SourceType.RSS)
        with patch("discovery.services.fetch_feed", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        mock.assert_called_once_with(seed.url)
        self.assertEqual(results, [FAKE_ARTICLE])

    # ── Sitemap ───────────────────────────────────────────────────────────────

    def test_sitemap_calls_fetch_sitemap_with_default_depth(self):
        seed = make_seed(SourceType.SITEMAP, url="https://example.com/sitemap.xml")
        with patch("discovery.services.fetch_sitemap", return_value=[FAKE_ARTICLE]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with(seed.url, max_depth=3)

    def test_sitemap_passes_max_depth_from_meta(self):
        seed = make_seed(SourceType.SITEMAP,
                         url="https://example.com/sitemap.xml",
                         meta={"max_depth": 1})
        with patch("discovery.services.fetch_sitemap", return_value=[]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with(seed.url, max_depth=1)

    # ── Link extraction ───────────────────────────────────────────────────────

    def test_seed_url_calls_extract_links(self):
        seed = make_seed(SourceType.SEED_URL, url="https://example.com/news/")
        with patch("discovery.services.extract_links", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        mock.assert_called_once()
        self.assertEqual(results, [FAKE_ARTICLE])

    def test_seed_url_passes_keywords_from_seed(self):
        seed = make_seed(SourceType.SEED_URL,
                         url="https://example.com/news/",
                         keyword_filter="gold, mining")
        with patch("discovery.services.extract_links", return_value=[]) as mock:
            run_discovery(seed)
        _, kwargs = mock.call_args
        self.assertEqual(kwargs["keywords"], ["gold", "mining"])

    def test_seed_url_passes_max_links_from_meta(self):
        seed = make_seed(SourceType.SEED_URL,
                         url="https://example.com/news/",
                         meta={"max_links": 10})
        with patch("discovery.services.extract_links", return_value=[]) as mock:
            run_discovery(seed)
        _, kwargs = mock.call_args
        self.assertEqual(kwargs["max_links"], 10)

    def test_seed_url_passes_allowed_domains_from_meta(self):
        seed = make_seed(SourceType.SEED_URL,
                         url="https://example.com/news/",
                         meta={"allowed_domains": ["example.com", "news.example.com"]})
        with patch("discovery.services.extract_links", return_value=[]) as mock:
            run_discovery(seed)
        _, kwargs = mock.call_args
        self.assertEqual(kwargs["allowed_domains"], ["example.com", "news.example.com"])

    # ── Search API ────────────────────────────────────────────────────────────

    def test_search_api_calls_search_with_bing_default(self):
        seed = make_seed(SourceType.SEARCH_API,
                         url="https://api.bing.microsoft.com/",
                         meta={"query": "gold mining Africa"})
        with patch("discovery.services.search", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        mock.assert_called_once_with(
            query="gold mining Africa",
            provider="bing",
            count=20,
        )
        self.assertEqual(results, [FAKE_ARTICLE])

    def test_search_api_uses_google_provider_from_meta(self):
        seed = make_seed(SourceType.SEARCH_API,
                         url="https://googleapis.com/",
                         meta={"provider": "google", "query": "lithium", "count": 5})
        with patch("discovery.services.search", return_value=[]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with(query="lithium", provider="google", count=5)

    def test_search_api_defaults_query_to_keywords(self):
        seed = make_seed(SourceType.SEARCH_API,
                         url="https://api.bing.microsoft.com/",
                         keyword_filter="diamonds, botswana")
        with patch("discovery.services.search", return_value=[]) as mock:
            run_discovery(seed)
        call_kwargs = mock.call_args[1]
        self.assertEqual(call_kwargs["query"], "diamonds botswana")

    def test_search_api_falls_back_to_seed_name_when_no_keywords(self):
        seed = make_seed(SourceType.SEARCH_API,
                         name="My Mining Monitor",
                         url="https://api.bing.microsoft.com/")
        with patch("discovery.services.search", return_value=[]) as mock:
            run_discovery(seed)
        call_kwargs = mock.call_args[1]
        self.assertEqual(call_kwargs["query"], "My Mining Monitor")

    # ── Social (Apify) ────────────────────────────────────────────────────────

    def test_social_calls_fetch_mentions_with_seed_query(self):
        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/1",
                         meta={"platform": "linkedin", "query": "Debswana"})
        with patch("discovery.services.fetch_mentions", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        # Same calling convention as the from_orgs path now (both route through
        # the shared _run_social_search helper) — positional platform/terms.
        mock.assert_called_once_with("linkedin", "Debswana",
                                     max_items=None, actor_input=None,
                                     token=None, task_id=None)
        self.assertEqual(results, [FAKE_ARTICLE])

    def test_social_apify_token_passes_per_seed_override(self):
        # meta["apify_token"] lets one seed run under a different Apify
        # account than its platform's configured default (see
        # discovery/services/apify.py's fetch_mentions token resolution).
        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/2",
                         meta={"platform": "linkedin", "query": "Debswana",
                               "apify_token": "seed-account-token"})
        with patch("discovery.services.fetch_mentions", return_value=[FAKE_ARTICLE]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with("linkedin", "Debswana",
                                     max_items=None, actor_input=None,
                                     token="seed-account-token", task_id=None)

    def test_social_apify_task_id_passes_per_seed_override(self):
        # meta["apify_task_id"] runs a saved Apify Task for just this seed,
        # without repointing every other seed on the same platform (see
        # discovery/services/apify.py's fetch_mentions task_id resolution).
        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/3",
                         meta={"platform": "linkedin", "query": "Debswana",
                               "apify_token": "seed-account-token",
                               "apify_task_id": "myuser/linkedin-task"})
        with patch("discovery.services.fetch_mentions", return_value=[FAKE_ARTICLE]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with("linkedin", "Debswana",
                                     max_items=None, actor_input=None,
                                     token="seed-account-token",
                                     task_id="myuser/linkedin-task")

    def test_social_from_orgs_searches_brand_keywords_only_by_default(self):
        from platform_sync.models import Organization
        org = Organization.objects.create(name="Debswana", status="active")
        org.keywords.create(keyword="Debswana", category="brand")
        org.keywords.create(keyword="Jwaneng", category="brand")
        org.keywords.create(keyword="Koolatotse Koolatotse", category="personnel")  # excluded
        inactive = Organization.objects.create(name="Old Co", status="inactive")
        inactive.keywords.create(keyword="ignore-me", category="brand")

        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/orgs",
                         meta={"platform": "linkedin", "from_orgs": True})
        with patch("discovery.services.fetch_mentions", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)

        # One search per active-org BRAND keyword; personnel + inactive excluded.
        called_terms = [c.args[1] for c in mock.call_args_list]
        self.assertCountEqual(called_terms, [["Debswana"], ["Jwaneng"]])
        self.assertEqual(len(results), 2)

    def test_social_from_orgs_keyword_categories_override_widens(self):
        from platform_sync.models import Organization
        org = Organization.objects.create(name="Debswana", status="active")
        org.keywords.create(keyword="Debswana", category="brand")
        org.keywords.create(keyword="Koolatotse", category="personnel")

        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/orgs2",
                         meta={"platform": "linkedin", "from_orgs": True,
                               "keyword_categories": ["brand", "personnel"]})
        with patch("discovery.services.fetch_mentions", return_value=[FAKE_ARTICLE]) as mock:
            run_discovery(seed)

        called_terms = [c.args[1] for c in mock.call_args_list]
        self.assertCountEqual(called_terms, [["Debswana"], ["Koolatotse"]])

    # ── Social (self-hosted X scraper) ──────────────────────────────────────────

    def test_social_x_scraper_calls_fetch_x_scraper_mentions_with_seed_query(self):
        seed = make_seed(SourceType.SOCIAL, url="https://x.x/1",
                         meta={"platform": "x", "provider": "x_scraper", "query": "Debswana"})
        with patch("discovery.services.fetch_x_scraper_mentions", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        mock.assert_called_once_with("Debswana", max_items=None, storage_state=None)
        self.assertEqual(results, [FAKE_ARTICLE])

    def test_social_x_scraper_passes_per_seed_storage_state(self):
        seed = make_seed(SourceType.SOCIAL, url="https://x.x/2",
                         meta={"platform": "x", "provider": "x_scraper", "query": "Debswana",
                               "storage_state": "/seed/specific/state.json"})
        with patch("discovery.services.fetch_x_scraper_mentions", return_value=[]) as mock:
            run_discovery(seed)
        mock.assert_called_once_with("Debswana", max_items=None,
                                     storage_state="/seed/specific/state.json")

    def test_social_x_scraper_from_orgs_searches_brand_keywords_only_by_default(self):
        from platform_sync.models import Organization
        org = Organization.objects.create(name="Debswana", status="active")
        org.keywords.create(keyword="Debswana", category="brand")
        org.keywords.create(keyword="Jwaneng", category="brand")
        org.keywords.create(keyword="Koolatotse Koolatotse", category="personnel")  # excluded

        seed = make_seed(SourceType.SOCIAL, url="https://x.x/orgs",
                         meta={"platform": "x", "provider": "x_scraper", "from_orgs": True})
        with patch("discovery.services.fetch_x_scraper_mentions", return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)

        called_terms = [c.args[0] for c in mock.call_args_list]
        self.assertCountEqual(called_terms, [["Debswana"], ["Jwaneng"]])
        self.assertEqual(len(results), 2)

    def test_social_x_scraper_rejects_non_x_platform(self):
        seed = make_seed(SourceType.SOCIAL, url="https://x.x/3",
                         meta={"platform": "linkedin", "provider": "x_scraper", "query": "Debswana"})
        with patch("discovery.services.fetch_x_scraper_mentions") as mock:
            results = run_discovery(seed)
        mock.assert_not_called()
        self.assertEqual(results, [])

    # ── Social (Crawlee — self-hosted, no Apify) ─────────────────────────────────

    def test_social_crawlee_linkedin_calls_fetch_with_seed_query(self):
        seed = make_seed(SourceType.SOCIAL, url="https://linkedin.x/crawlee1",
                         meta={"platform": "linkedin", "provider": "crawlee", "query": "Debswana"})
        with patch("discovery.services.fetch_crawlee_linkedin_mentions",
                    return_value=[FAKE_ARTICLE]) as mock:
            results = run_discovery(seed)
        mock.assert_called_once_with("Debswana", max_items=None, storage_state=None)
        self.assertEqual(results, [FAKE_ARTICLE])

    def test_social_crawlee_rejects_unsupported_platform(self):
        seed = make_seed(SourceType.SOCIAL, url="https://x.x/crawlee-bad",
                         meta={"platform": "x", "provider": "crawlee", "query": "Debswana"})
        with patch("discovery.services.fetch_crawlee_linkedin_mentions") as mock_li, \
             patch("discovery.services.fetch_crawlee_group_posts") as mock_fb:
            results = run_discovery(seed)
        mock_li.assert_not_called()
        mock_fb.assert_not_called()
        self.assertEqual(results, [])

    # ── Social (Facebook Group commentary — Crawlee, no Apify) ───────────────────

    def test_social_facebook_group_crawlee_needs_group_url(self):
        seed = make_seed(SourceType.SOCIAL, url="https://fb.x/group0",
                         meta={"platform": "facebook_group", "provider": "crawlee"})
        with patch("discovery.services.fetch_crawlee_group_posts") as mock_posts:
            results = run_discovery(seed)
        mock_posts.assert_not_called()
        self.assertEqual(results, [])

    def test_social_facebook_group_crawlee_does_not_fetch_comments_by_default(self):
        seed = make_seed(SourceType.SOCIAL, url="https://fb.x/group1",
                         meta={"platform": "facebook_group", "provider": "crawlee",
                               "group_url": "https://facebook.com/groups/1"})
        posts = [{**FAKE_ARTICLE, "url": "https://facebook.com/groups/1/posts/1"}]
        with patch("discovery.services.fetch_crawlee_group_posts", return_value=posts) as mock_posts, \
             patch("discovery.services.fetch_crawlee_group_comments") as mock_comments:
            results = run_discovery(seed)
        mock_posts.assert_called_once_with(
            "https://facebook.com/groups/1", max_items=None, storage_state=None,
        )
        mock_comments.assert_not_called()
        self.assertEqual(results, posts)

    def test_social_facebook_group_crawlee_fetch_comments_extends_results(self):
        seed = make_seed(SourceType.SOCIAL, url="https://fb.x/group2",
                         meta={"platform": "facebook_group", "provider": "crawlee",
                               "group_url": "https://facebook.com/groups/2", "fetch_comments": True})
        posts = [{**FAKE_ARTICLE, "url": "https://facebook.com/groups/2/posts/1"}]
        comments = [{**FAKE_ARTICLE, "url": "https://facebook.com/groups/2/posts/1?comment_index=0",
                     "is_comment": True, "parent_url": "https://facebook.com/groups/2/posts/1"}]
        with patch("discovery.services.fetch_crawlee_group_posts", return_value=posts), \
             patch("discovery.services.fetch_crawlee_group_comments", return_value=comments) as mock_comments:
            results = run_discovery(seed)
        mock_comments.assert_called_once_with(
            ["https://facebook.com/groups/2/posts/1"], max_items=None, storage_state=None,
        )
        self.assertEqual(results, posts + comments)

    def test_social_facebook_group_crawlee_multiple_group_urls(self):
        seed = make_seed(SourceType.SOCIAL, url="https://fb.x/group3",
                         meta={"platform": "facebook_group", "provider": "crawlee",
                               "group_urls": ["https://facebook.com/groups/3",
                                              "https://facebook.com/groups/4"]})
        with patch("discovery.services.fetch_crawlee_group_posts",
                    side_effect=[[FAKE_ARTICLE], []]) as mock_posts:
            results = run_discovery(seed)
        self.assertEqual(mock_posts.call_count, 2)
        self.assertEqual(results, [FAKE_ARTICLE])

    # ── Manual / unknown ──────────────────────────────────────────────────────

    def test_manual_source_type_returns_empty_list(self):
        seed = make_seed(SourceType.MANUAL, url="https://example.com/manual")
        results = run_discovery(seed)
        self.assertEqual(results, [])