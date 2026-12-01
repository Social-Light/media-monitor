"""
Tests for discovery/services/google_news.py — all HTTP is mocked.
"""
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from discovery.services import google_news as gn
from discovery.services.search_api import search

FEED = b"""<?xml version="1.0"?><rss><channel>
<item><title>BSB net loans surge to P4.19 billion - The Patriot On Sunday</title>
<link>https://news.google.com/rss/articles/CBMiabc</link>
<pubDate>Tue, 24 Nov 2026 08:00:00 GMT</pubDate>
<source url="https://thepatriot.co.bw">The Patriot On Sunday</source></item>
<item><title>FNBB graduates FirstPreneur Cohort - Mmegi Online</title>
<link>https://news.google.com/rss/articles/CBMidef</link>
<pubDate>Wed, 25 Nov 2026 08:00:00 GMT</pubDate>
<source url="https://www.mmegi.bw">Mmegi Online</source></item>
</channel></rss>"""

HOME = """<html><body>
<a href="/business/bsb-net-loans-surge-to-p4-19-billion">BSB’s net loans surge to P4.19 billion</a>
<a href="/sport/zebras-win">Zebras win</a>
<a href="https://other.example.com/bsb-net-loans-surge">elsewhere</a>
</body></html>"""


def _resp(text="", status=200, content=None, url="https://thepatriot.co.bw/", ctype="text/html"):
    r = MagicMock()
    r.text, r.status_code, r.ok, r.url = text, status, status < 400, url
    r.content = content if content is not None else text.encode()
    r.headers = {"Content-Type": ctype}
    r.raise_for_status = MagicMock()
    return r


class HelpersTests(SimpleTestCase):
    def test_clean_title_strips_outlet_suffix(self):
        self.assertEqual(gn.clean_title("Big story - Mmegi Online", "Mmegi Online"), "Big story")
        self.assertEqual(gn.clean_title("Big story - Some Outlet"), "Big story")

    def test_similarity_ignores_case_punctuation_and_stopwords(self):
        self.assertGreaterEqual(gn._similarity("BSB’s net loans surge to P4.19 billion",
                                               "bsb s net loans surge to p4 19 billion"), 0.8)
        self.assertLess(gn._similarity("BSB net loans surge", "Zebras win the cup"), 0.2)


class FeedTests(SimpleTestCase):
    def test_fetch_feed_parses_items(self):
        session = MagicMock()
        session.get.return_value = _resp(content=FEED, ctype="application/rss+xml")
        items = gn.fetch_feed('"Botswana Savings Bank"', gl="bw", session=session)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "BSB net loans surge to P4.19 billion")
        self.assertEqual(items[0]["source_url"], "https://thepatriot.co.bw")
        params = session.get.call_args.kwargs["params"]
        self.assertEqual(params["gl"], "BW")
        self.assertEqual(params["ceid"], "BW:en")
        self.assertTrue(params["q"].endswith("when:2d"))


class LocateTests(SimpleTestCase):
    item = {"title": "BSB net loans surge to P4.19 billion", "source_name": "The Patriot",
            "source_url": "https://thepatriot.co.bw", "published_at": None}

    def test_finds_article_link_on_outlet_homepage_same_host_only(self):
        session = MagicMock()
        session.get.side_effect = lambda url, **kw: (
            _resp(HOME) if url.rstrip("/") == "https://thepatriot.co.bw" else _resp("", 404))
        url = gn.locate_article(self.item, session, {})
        self.assertEqual(url, "https://thepatriot.co.bw/business/bsb-net-loans-surge-to-p4-19-billion")

    def test_blocked_site_is_skipped_without_further_requests(self):
        session = MagicMock()
        session.get.return_value = _resp("forbidden", 403)
        self.assertIsNone(gn.locate_article(self.item, session, {}))
        self.assertEqual(session.get.call_count, 1)

    def test_social_sources_are_skipped(self):
        session = MagicMock()
        item = dict(self.item, source_url="https://www.facebook.com")
        self.assertIsNone(gn.locate_article(item, session, {}))
        session.get.assert_not_called()


class SearchTests(SimpleTestCase):
    @patch.object(gn, "_already_have", side_effect=lambda title, published: "FirstPreneur" in title)
    @patch.object(gn, "locate_article", return_value="https://thepatriot.co.bw/business/bsb-net-loans")
    @patch.object(gn, "fetch_feed")
    def test_known_stories_skipped_new_ones_located(self, fetch_feed, locate, have):
        fetch_feed.return_value = [
            {"title": "BSB net loans surge to P4.19 billion", "source_name": "The Patriot",
             "source_url": "https://thepatriot.co.bw", "published_at": None},
            {"title": "FNBB graduates FirstPreneur Cohort", "source_name": "Mmegi",
             "source_url": "https://www.mmegi.bw", "published_at": None},
        ]
        out = search("q", provider="google_news", gl="BW", when="2d")
        self.assertEqual([r["url"] for r in out], ["https://thepatriot.co.bw/business/bsb-net-loans"])
        self.assertEqual(out[0]["source_type"], "search_api")
        self.assertEqual(locate.call_count, 1)
