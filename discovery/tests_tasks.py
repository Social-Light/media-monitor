"""
Tests for discovery/tasks.py

Tasks are run synchronously with .apply() so no broker is needed.
All service calls are patched so no network access is required.
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from core.models import URLStatusChoices
from discovery.models import SeedSource, DiscoveredURL, SourceType
from discovery.tasks import (
    run_seed_discovery, run_all_seeds, _matches_keywords, _store_discovered_urls,
    _search_result_to_social_post, _matches_group_urls,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def make_seed(**kwargs) -> SeedSource:
    defaults = dict(
        name="Test Feed",
        url="https://example.com/feed",
        source_type=SourceType.RSS,
        is_active=True,
        crawl_interval=60,
    )
    defaults.update(kwargs)
    return SeedSource.objects.create(**defaults)


def fake_articles(n=3, base_url="https://example.com/article/") -> list[dict]:
    return [
        {
            "url":          f"{base_url}{i}",
            "title":        f"Article {i}",
            "snippet":      f"Snippet for article {i}",
            "published_at": None,
            "source_type":  "rss",
        }
        for i in range(1, n + 1)
    ]


# ── _matches_keywords ─────────────────────────────────────────────────────────

class MatchesKeywordsTests(TestCase):

    def test_no_keywords_always_matches(self):
        item = {"url": "https://example.com/article", "title": "Anything", "snippet": ""}
        self.assertTrue(_matches_keywords(item, []))

    def test_keyword_in_title_matches(self):
        item = {"url": "https://example.com/a", "title": "Gold prices surge", "snippet": ""}
        self.assertTrue(_matches_keywords(item, ["gold"]))

    def test_keyword_in_url_matches(self):
        item = {"url": "https://example.com/gold-strike", "title": "Story", "snippet": ""}
        self.assertTrue(_matches_keywords(item, ["gold"]))

    def test_keyword_in_snippet_matches(self):
        item = {"url": "https://example.com/a", "title": "Story", "snippet": "Mining output rises"}
        self.assertTrue(_matches_keywords(item, ["mining"]))

    def test_no_keyword_match_returns_false(self):
        item = {"url": "https://example.com/politics", "title": "Election results", "snippet": ""}
        self.assertFalse(_matches_keywords(item, ["gold", "mining"]))

    def test_case_insensitive(self):
        item = {"url": "https://example.com/a", "title": "GOLD MINING", "snippet": ""}
        self.assertTrue(_matches_keywords(item, ["gold"]))


# ── _store_discovered_urls ────────────────────────────────────────────────────

class StoreDiscoveredURLsTests(TestCase):

    def setUp(self):
        self.seed = make_seed()

    def test_stores_new_articles(self):
        articles = fake_articles(3)
        result = _store_discovered_urls(self.seed, articles)
        self.assertEqual(result["new"], 3)
        self.assertEqual(DiscoveredURL.objects.count(), 3)

    def test_stored_urls_have_pending_status(self):
        _store_discovered_urls(self.seed, fake_articles(1))
        du = DiscoveredURL.objects.first()
        self.assertEqual(du.status, URLStatusChoices.PENDING)

    def test_stored_urls_linked_to_seed(self):
        _store_discovered_urls(self.seed, fake_articles(1))
        du = DiscoveredURL.objects.first()
        self.assertEqual(du.seed, self.seed)

    def test_deduplicates_within_batch(self):
        # Same URL twice in one batch — only one should be stored
        articles = [
            {"url": "https://example.com/dupe", "title": "A", "snippet": "", "published_at": None, "source_type": "rss"},
            {"url": "https://example.com/dupe", "title": "B", "snippet": "", "published_at": None, "source_type": "rss"},
        ]
        result = _store_discovered_urls(self.seed, articles)
        self.assertEqual(DiscoveredURL.objects.count(), 1)
        self.assertEqual(result["skipped_duplicate"], 1)

    def test_ignores_already_stored_urls(self):
        # Store once, then try to store the same URLs again
        articles = fake_articles(2)
        _store_discovered_urls(self.seed, articles)
        result = _store_discovered_urls(self.seed, articles)
        # Second call should add 0 new records
        self.assertEqual(result["new"], 0)
        self.assertEqual(DiscoveredURL.objects.count(), 2)

    def test_keyword_filter_skips_non_matching(self):
        self.seed.keyword_filter = "gold"
        self.seed.save()
        articles = [
            {"url": "https://example.com/gold-strike",  "title": "Gold strike!", "snippet": "", "published_at": None, "source_type": "rss"},
            {"url": "https://example.com/politics-news","title": "Politics",     "snippet": "", "published_at": None, "source_type": "rss"},
        ]
        result = _store_discovered_urls(self.seed, articles)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["skipped_keyword"], 1)
        self.assertEqual(DiscoveredURL.objects.first().url, "https://example.com/gold-strike")

    def test_skips_items_with_no_url(self):
        articles = [{"url": "", "title": "No URL", "snippet": "", "published_at": None, "source_type": "rss"}]
        result = _store_discovered_urls(self.seed, articles)
        self.assertEqual(result["new"], 0)
        self.assertEqual(DiscoveredURL.objects.count(), 0)


# ── run_seed_discovery task ───────────────────────────────────────────────────

class RunSeedDiscoveryTaskTests(TestCase):

    def setUp(self):
        self.seed = make_seed()

    def _run(self, articles=None):
        """Run the task synchronously, patching run_discovery."""
        if articles is None:
            articles = fake_articles(3)
        with patch("discovery.tasks.run_discovery", return_value=articles):
            return run_seed_discovery.apply(args=[self.seed.pk])

    def test_task_succeeds(self):
        result = self._run()
        self.assertEqual(result.status, "SUCCESS")

    def test_returns_summary_dict(self):
        result = self._run(fake_articles(3))
        self.assertEqual(result.result["status"],    "ok")
        self.assertEqual(result.result["seed_id"],   self.seed.pk)
        self.assertEqual(result.result["seed_name"], self.seed.name)
        self.assertEqual(result.result["new"],       3)

    def test_creates_discovered_url_records(self):
        self._run(fake_articles(4))
        self.assertEqual(DiscoveredURL.objects.count(), 4)

    def test_stamps_last_crawled_at(self):
        self.assertIsNone(self.seed.last_crawled_at)
        self._run()
        self.seed.refresh_from_db()
        self.assertIsNotNone(self.seed.last_crawled_at)

    def test_skips_inactive_seed(self):
        self.seed.is_active = False
        self.seed.save()
        result = run_seed_discovery.apply(args=[self.seed.pk])
        self.assertEqual(result.result["status"], "skipped_inactive")
        self.assertEqual(DiscoveredURL.objects.count(), 0)

    def test_skips_missing_seed(self):
        result = run_seed_discovery.apply(args=[99999])
        self.assertEqual(result.result["status"], "skipped_inactive")

    def test_deduplicates_across_runs(self):
        articles = fake_articles(3)
        with patch("discovery.tasks.run_discovery", return_value=articles):
            run_seed_discovery.apply(args=[self.seed.pk])
            result2 = run_seed_discovery.apply(args=[self.seed.pk])
        # Second run should find 0 new URLs
        self.assertEqual(result2.result["new"], 0)
        self.assertEqual(DiscoveredURL.objects.count(), 3)


# ── run_seed_discovery — social branch ────────────────────────────────────────

class RunSeedDiscoverySocialTests(TestCase):
    """A SOCIAL seed ingests posts directly instead of storing PENDING URLs."""

    def setUp(self):
        self.seed = make_seed(
            source_type=SourceType.SOCIAL,
            url="https://apify.example/social/1",
            meta={"platform": "x"},
        )

    def _posts(self, n=2):
        return [
            {
                "url": f"https://x.com/u/status/{i}",
                "platform": "x",
                "text": f"Post {i} mentioning gold",
                "title": f"Post {i} mentioning gold",
                "snippet": f"Post {i} mentioning gold",
                "source_type": "social",
            }
            for i in range(1, n + 1)
        ]

    def test_social_seed_uses_ingest_path(self):
        posts = self._posts(2)
        with patch("discovery.tasks.run_discovery", return_value=posts), \
             patch("discovery.tasks.ingest_social_post", return_value=object()) as mock_ingest:
            result = run_seed_discovery.apply(args=[self.seed.pk])

        self.assertEqual(result.result["status"], "ok")
        self.assertEqual(result.result["new"], 2)
        self.assertEqual(mock_ingest.call_count, 2)
        # No DiscoveredURLs are created via the news path for social seeds.
        self.assertEqual(DiscoveredURL.objects.count(), 0)

    def test_social_keyword_filter_skips_non_matching(self):
        self.seed.keyword_filter = "diamond"
        self.seed.save()
        posts = self._posts(2)  # texts mention "gold", not "diamond"
        with patch("discovery.tasks.run_discovery", return_value=posts), \
             patch("discovery.tasks.ingest_social_post") as mock_ingest:
            result = run_seed_discovery.apply(args=[self.seed.pk])

        mock_ingest.assert_not_called()
        self.assertEqual(result.result["skipped_keyword"], 2)
        self.assertEqual(result.result["new"], 0)

    def test_from_orgs_seed_ignores_seed_keyword_filter(self):
        # An org-driven seed must NOT re-filter on its own keyword_filter, or it
        # would drop posts found via other org keywords.
        self.seed.meta = {"platform": "linkedin", "from_orgs": True}
        self.seed.keyword_filter = "diamond"   # would otherwise skip "gold" posts
        self.seed.save()
        posts = self._posts(2)  # texts mention "gold", not "diamond"
        with patch("discovery.tasks.run_discovery", return_value=posts), \
             patch("discovery.tasks.ingest_social_post", return_value=object()) as mock_ingest:
            result = run_seed_discovery.apply(args=[self.seed.pk])

        self.assertEqual(mock_ingest.call_count, 2)
        self.assertEqual(result.result["skipped_keyword"], 0)
        self.assertEqual(result.result["new"], 2)

    def test_social_counts_already_seen_as_skipped(self):
        posts = self._posts(2)
        with patch("discovery.tasks.run_discovery", return_value=posts), \
             patch("discovery.tasks.ingest_social_post", return_value=None):
            result = run_seed_discovery.apply(args=[self.seed.pk])
        # ingest returning None means "already seen / no URL".
        self.assertEqual(result.result["new"], 0)
        self.assertEqual(result.result["skipped_duplicate"], 2)


# ── run_all_seeds task ────────────────────────────────────────────────────────

class RunAllSeedsTaskTests(TestCase):

    def test_dispatches_due_seeds(self):
        # Two seeds: both never crawled (is_due=True)
        seed1 = make_seed(name="Feed A", url="https://a.com/feed")
        seed2 = make_seed(name="Feed B", url="https://b.com/feed")

        with patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            result = run_all_seeds.apply()

        self.assertEqual(result.result["total"], 2)
        dispatched_ids = result.result["dispatched"]
        self.assertIn(seed1.pk, dispatched_ids)
        self.assertIn(seed2.pk, dispatched_ids)
        self.assertEqual(mock_delay.call_count, 2)

    def test_skips_recently_crawled_seed(self):
        make_seed(
            name="Fresh Feed",
            url="https://fresh.com/feed",
            last_crawled_at=timezone.now() - timedelta(minutes=5),
            crawl_interval=60,   # not due for another 55 minutes
        )
        with patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            result = run_all_seeds.apply()

        self.assertEqual(result.result["total"], 0)
        mock_delay.assert_not_called()

    def test_skips_inactive_seeds(self):
        make_seed(name="Inactive", url="https://off.com/feed", is_active=False)
        with patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            result = run_all_seeds.apply()

        self.assertEqual(result.result["total"], 0)
        mock_delay.assert_not_called()

    def test_skips_zero_interval_seeds(self):
        make_seed(name="Manual", url="https://manual.com/feed", crawl_interval=0)
        with patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            result = run_all_seeds.apply()

        self.assertEqual(result.result["total"], 0)
        mock_delay.assert_not_called()

    def test_empty_db_returns_zero(self):
        result = run_all_seeds.apply()
        self.assertEqual(result.result["total"], 0)


# ── queued-seed lock (no duplicate enqueues while the queue is backed up) ─────

class _FakeRedis:
    def __init__(self):
        self.store = {}
    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = (value, ex)
        return True
    def delete(self, key):
        self.store.pop(key, None)


class SeedQueueLockTests(TestCase):

    def setUp(self):
        self.fake = _FakeRedis()
        p = patch("discovery.tasks._lock_redis", return_value=self.fake)
        p.start()
        self.addCleanup(p.stop)

    def test_due_seed_is_not_enqueued_twice_while_waiting(self):
        seed = make_seed(name="Feed A", url="https://a.com/feed")
        with patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            first = run_all_seeds.apply().result
            second = run_all_seeds.apply().result   # next 5-min tick, task not run yet
        self.assertEqual(first["dispatched"], [seed.pk])
        self.assertEqual(second["dispatched"], [])
        self.assertEqual(mock_delay.call_count, 1)

    def test_lock_ttl_is_at_least_six_hours_or_the_interval(self):
        short = make_seed(name="Short", url="https://s.com/feed", crawl_interval=60)
        long_ = make_seed(name="Long", url="https://l.com/feed", crawl_interval=1440)
        with patch("discovery.tasks.run_seed_discovery.delay"):
            run_all_seeds.apply()
        self.assertEqual(self.fake.store[f"media_monitor:seed_queued:{short.pk}"][1], 6 * 3600)
        self.assertEqual(self.fake.store[f"media_monitor:seed_queued:{long_.pk}"][1], 1440 * 60)

    def test_finished_task_releases_lock(self):
        seed = make_seed(name="Feed A", url="https://a.com/feed")
        with patch("discovery.tasks.run_seed_discovery.delay"):
            run_all_seeds.apply()
        self.assertIn(f"media_monitor:seed_queued:{seed.pk}", self.fake.store)
        with patch("discovery.tasks.run_discovery", return_value=[]):
            run_seed_discovery.apply(args=[seed.pk])
        self.assertNotIn(f"media_monitor:seed_queued:{seed.pk}", self.fake.store)

    def test_failed_task_releases_lock_after_last_retry(self):
        seed = make_seed(name="Feed A", url="https://a.com/feed")
        self.fake.set(f"media_monitor:seed_queued:{seed.pk}", "1", nx=True, ex=60)
        with patch("discovery.tasks.run_discovery", side_effect=RuntimeError("boom")):
            run_seed_discovery.apply(args=[seed.pk])   # eager: retries run inline, then fail
        self.assertNotIn(f"media_monitor:seed_queued:{seed.pk}", self.fake.store)

    def test_redis_outage_fails_open(self):
        seed = make_seed(name="Feed A", url="https://a.com/feed")
        broken = MagicMock()
        broken.set.side_effect = ConnectionError("redis down")
        with patch("discovery.tasks._lock_redis", return_value=broken), \
             patch("discovery.tasks.run_seed_discovery.delay") as mock_delay:
            result = run_all_seeds.apply().result
        self.assertEqual(result["dispatched"], [seed.pk])
        mock_delay.assert_called_once()


# ── _search_result_to_social_post (Tavily-etc. "ingest_as_social" bridge) ──────

class SearchResultToSocialPostTests(TestCase):
    """
    Covers the Apify-free route to Facebook Group commentary: a search_api
    seed (provider="tavily", meta={"ingest_as_social": True, "platform":
    "facebook_group", "include_domains": ["facebook.com"], "topic": "general"})
    reshapes search-engine results into the same social-post shape a native
    SOCIAL seed produces — see run_discovery's docstring, "social" meta,
    platform, for the full tradeoff vs. the Apify "facebook_group" provider.
    """

    def test_recognised_domain_overrides_default_platform(self):
        item = {"url": "https://x.com/user/status/1", "title": "t", "snippet": "s"}
        post = _search_result_to_social_post(item, default_platform="facebook")
        self.assertEqual(post["platform"], "x")

    def test_unrecognised_domain_falls_back_to_default_platform(self):
        item = {"url": "https://news.example.com/a", "title": "t", "snippet": "s"}
        post = _search_result_to_social_post(item, default_platform="facebook")
        self.assertEqual(post["platform"], "facebook")

    def test_facebook_page_url_tagged_facebook(self):
        item = {"url": "https://facebook.com/somepage/posts/123", "title": "t", "snippet": "s"}
        post = _search_result_to_social_post(item, default_platform="facebook_group")
        self.assertEqual(post["platform"], "facebook")

    def test_facebook_group_url_tagged_facebook_group(self):
        item = {"url": "https://facebook.com/groups/mining-talk/posts/999",
                 "title": "t", "snippet": "commentary about the mine"}
        post = _search_result_to_social_post(item, default_platform="facebook")
        self.assertEqual(post["platform"], "facebook_group")

    def test_facebook_group_url_with_www_still_detected(self):
        item = {"url": "https://www.facebook.com/groups/123456/permalink/789/",
                 "title": "t", "snippet": "s"}
        post = _search_result_to_social_post(item, default_platform="facebook")
        self.assertEqual(post["platform"], "facebook_group")

    def test_maps_search_result_fields_onto_social_shape(self):
        item = {"url": "https://facebook.com/groups/1/posts/2",
                 "title": "Debswana debate", "snippet": "Community reacts to the news",
                 "published_at": "2026-08-20"}
        post = _search_result_to_social_post(item, default_platform="facebook")
        self.assertEqual(post["title"], "Debswana debate")
        self.assertEqual(post["text"], "Community reacts to the news")
        self.assertEqual(post["snippet"], "Community reacts to the news")
        self.assertEqual(post["published_at"], "2026-08-20")
        self.assertEqual(post["source_type"], "social")
        self.assertEqual(post["followers"], 0)
        self.assertEqual(post["engagement"], {})


# ── _matches_group_urls ("select the groups I'm interested in" filter) ────────

class MatchesGroupUrlsTests(TestCase):
    def test_matches_exact_group_url(self):
        self.assertTrue(_matches_group_urls(
            "https://facebook.com/groups/123", ["https://facebook.com/groups/123"],
        ))

    def test_matches_post_under_configured_group(self):
        self.assertTrue(_matches_group_urls(
            "https://facebook.com/groups/123/posts/999",
            ["https://facebook.com/groups/123"],
        ))

    def test_scheme_and_www_are_ignored(self):
        self.assertTrue(_matches_group_urls(
            "http://www.facebook.com/groups/123/posts/999",
            ["facebook.com/groups/123"],
        ))

    def test_different_group_does_not_match(self):
        self.assertFalse(_matches_group_urls(
            "https://facebook.com/groups/456/posts/1",
            ["https://facebook.com/groups/123"],
        ))

    def test_page_url_does_not_match_group_filter(self):
        self.assertFalse(_matches_group_urls(
            "https://facebook.com/somepage/posts/1",
            ["https://facebook.com/groups/123"],
        ))

    def test_matches_any_of_multiple_configured_groups(self):
        group_urls = ["https://facebook.com/groups/123", "https://facebook.com/groups/456"]
        self.assertTrue(_matches_group_urls("https://facebook.com/groups/456/posts/1", group_urls))

    def test_empty_group_urls_matches_nothing(self):
        self.assertFalse(_matches_group_urls("https://facebook.com/groups/123", []))

    def test_prefix_does_not_false_positive_on_similar_id(self):
        # "/groups/123" must not match "/groups/1234" — startswith on the
        # normalised URL alone would wrongly do this without a boundary check.
        self.assertFalse(_matches_group_urls(
            "https://facebook.com/groups/1234/posts/1",
            ["https://facebook.com/groups/123"],
        ))


# ── run_seed_discovery: group_urls filter on a Tavily-driven facebook_group seed ──

class RunSeedDiscoveryGroupUrlsFilterTests(TestCase):
    """
    A SEARCH_API seed with ingest_as_social + group_urls narrows a broad
    Tavily facebook.com search down to only the configured Groups before
    ingesting — see discovery/tasks.py's _matches_group_urls.
    """

    def setUp(self):
        self.seed = make_seed(
            source_type=SourceType.SEARCH_API,
            url="https://tavily.example/facebook-groups",
            meta={
                "provider": "tavily", "ingest_as_social": True,
                "platform": "facebook_group",
                "include_domains": ["facebook.com"],
                "group_urls": ["https://facebook.com/groups/123"],
            },
        )

    def _results(self):
        return [
            {"url": "https://facebook.com/groups/123/posts/1",
             "title": "In group", "snippet": "Debswana commentary"},
            {"url": "https://facebook.com/groups/999/posts/2",
             "title": "Wrong group", "snippet": "Debswana commentary"},
            {"url": "https://facebook.com/somepage/posts/3",
             "title": "A page, not a group", "snippet": "Debswana commentary"},
        ]

    def test_only_configured_group_results_are_ingested(self):
        with patch("discovery.tasks.run_discovery", return_value=self._results()), \
             patch("discovery.tasks.ingest_social_post", return_value=object()) as mock_ingest:
            result = run_seed_discovery.apply(args=[self.seed.pk])

        self.assertEqual(mock_ingest.call_count, 1)
        ingested_post = mock_ingest.call_args[0][1]
        self.assertEqual(ingested_post["url"], "https://facebook.com/groups/123/posts/1")
        self.assertEqual(result.result["new"], 1)

    def test_no_group_urls_ingests_everything_matching_domain(self):
        self.seed.meta = {**self.seed.meta, "group_urls": None}
        self.seed.save()
        with patch("discovery.tasks.run_discovery", return_value=self._results()), \
             patch("discovery.tasks.ingest_social_post", return_value=object()) as mock_ingest:
            run_seed_discovery.apply(args=[self.seed.pk])

        self.assertEqual(mock_ingest.call_count, 3)
