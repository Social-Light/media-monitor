"""
Tests for discovery/services/x_scraper.py

No real browser/network involved. Playwright is only exercised at the
`_run_search` seam — everything above it (`fetch_mentions`'s guard rails and
normalisation glue) is tested by mocking `_run_search`, and everything below
it (`_extract_tweet_fields`) is tested against a mocked element handle,
mirroring how discovery/tests_apify.py mocks `_run_actor` at the HTTP
boundary rather than the network itself.
"""
import json
import os
import tempfile
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from discovery.services.x_scraper import (
    _diagnose_session,
    _extract_tweet_fields,
    _maybe_send_alert,
    _normalise,
    _parse_count,
    _parse_date,
    fetch_mentions,
)

X_SCRAPER_SETTINGS = {
    "X_SCRAPER_STORAGE_STATE":   "/fake/storage_state.json",
    "X_SCRAPER_MAX_ITEMS":       50,
    "X_SCRAPER_MAX_SCROLLS":     10,
    "X_SCRAPER_SCROLL_PAUSE_MS": 1500,
    "X_SCRAPER_NAV_TIMEOUT_MS":  30000,
}

NO_SESSION_SETTINGS = {**X_SCRAPER_SETTINGS, "X_SCRAPER_STORAGE_STATE": ""}

ALERT_SETTINGS = {
    **X_SCRAPER_SETTINGS,
    "X_SCRAPER_ALERT_EMAIL":          "ops@example.com",
    "X_SCRAPER_ALERT_COOLDOWN_HOURS": 6,
}
NO_ALERT_EMAIL_SETTINGS = {**ALERT_SETTINGS, "X_SCRAPER_ALERT_EMAIL": ""}


# ── _parse_count ──────────────────────────────────────────────────────────────

class ParseCountTests(TestCase):
    def test_plain_number(self):
        self.assertEqual(_parse_count("42"), 42)

    def test_comma_separated(self):
        self.assertEqual(_parse_count("1,204"), 1204)

    def test_thousands_suffix(self):
        self.assertEqual(_parse_count("1.2K"), 1200)

    def test_millions_suffix(self):
        self.assertEqual(_parse_count("3M"), 3000000)

    def test_billions_suffix_lowercase(self):
        self.assertEqual(_parse_count("2b"), 2000000000)

    def test_empty_is_zero(self):
        self.assertEqual(_parse_count(""), 0)

    def test_none_is_zero(self):
        self.assertEqual(_parse_count(None), 0)

    def test_garbage_is_zero(self):
        self.assertEqual(_parse_count("Reply"), 0)


# ── _parse_date ───────────────────────────────────────────────────────────────

class ParseDateTests(TestCase):
    def test_iso_datetime_attr(self):
        dt = _parse_date("2026-04-22T08:00:00.000Z")
        self.assertEqual(dt.year, 2026)

    def test_none_returns_none(self):
        self.assertIsNone(_parse_date(None))

    def test_garbage_returns_none(self):
        self.assertIsNone(_parse_date("not a date"))


# ── _diagnose_session ─────────────────────────────────────────────────────────

def _make_page(*, url="https://x.com/search?q=x", body_text="", has_shell=True):
    page = MagicMock()
    page.url = url
    page.inner_text.return_value = body_text
    page.query_selector.return_value = MagicMock() if has_shell else None
    return page


class DiagnoseSessionTests(TestCase):
    def test_healthy_page_returns_none(self):
        page = _make_page(has_shell=True)
        self.assertIsNone(_diagnose_session(page))

    def test_login_url_is_logged_out(self):
        page = _make_page(url="https://x.com/i/flow/login")
        self.assertEqual(_diagnose_session(page), "logged_out")

    def test_challenge_text_is_challenged(self):
        page = _make_page(body_text="Please confirm your identity to continue.")
        self.assertEqual(_diagnose_session(page), "challenged")

    def test_missing_app_shell_is_logged_out(self):
        page = _make_page(has_shell=False)
        self.assertEqual(_diagnose_session(page), "logged_out")

    def test_diagnosis_error_is_inconclusive(self):
        page = MagicMock()
        page.url = "https://x.com/search?q=x"
        page.inner_text.side_effect = Exception("page closed")
        self.assertIsNone(_diagnose_session(page))


# ── _maybe_send_alert ─────────────────────────────────────────────────────────

class MaybeSendAlertTests(TestCase):
    def setUp(self):
        fd, self.state_path = tempfile.mkstemp(suffix=".alerts.json")
        os.close(fd)
        os.remove(self.state_path)  # start absent, like a fresh install
        self.storage_state = self.state_path.replace(".alerts.json", "")

    def tearDown(self):
        if os.path.isfile(self.state_path):
            os.remove(self.state_path)

    @override_settings(CRAWLER=NO_ALERT_EMAIL_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail")
    def test_no_email_configured_is_noop(self, mock_send_mail):
        _maybe_send_alert("logged_out", "detail", self.storage_state)
        mock_send_mail.assert_not_called()

    @override_settings(CRAWLER=ALERT_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail")
    def test_sends_and_persists_state(self, mock_send_mail):
        _maybe_send_alert("logged_out", "detail", self.storage_state)
        mock_send_mail.assert_called_once()
        self.assertEqual(mock_send_mail.call_args.kwargs["recipient_list"], ["ops@example.com"])

        with open(self.state_path) as f:
            state = json.load(f)
        self.assertIn("logged_out", state)

    @override_settings(CRAWLER=ALERT_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail")
    def test_second_alert_within_cooldown_is_suppressed(self, mock_send_mail):
        _maybe_send_alert("logged_out", "detail", self.storage_state)
        _maybe_send_alert("logged_out", "detail again", self.storage_state)
        mock_send_mail.assert_called_once()

    @override_settings(CRAWLER=ALERT_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail")
    def test_different_reason_not_suppressed_by_other_reasons_cooldown(self, mock_send_mail):
        _maybe_send_alert("logged_out", "detail", self.storage_state)
        _maybe_send_alert("challenged", "detail", self.storage_state)
        self.assertEqual(mock_send_mail.call_count, 2)

    @override_settings(CRAWLER=ALERT_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail")
    def test_alert_resent_after_cooldown_expires(self, mock_send_mail):
        with open(self.state_path, "w") as f:
            stale = datetime.now(dt_timezone.utc) - timedelta(hours=7)
            json.dump({"logged_out": stale.isoformat()}, f)

        _maybe_send_alert("logged_out", "detail", self.storage_state)
        mock_send_mail.assert_called_once()

    @override_settings(CRAWLER=ALERT_SETTINGS)
    @patch("discovery.services.x_scraper.send_mail", side_effect=Exception("smtp down"))
    def test_send_failure_never_raises(self, mock_send_mail):
        _maybe_send_alert("logged_out", "detail", self.storage_state)  # must not raise


# ── _normalise ──────────────────────────────────────────────────────────────────

class NormaliseTests(TestCase):
    def test_full_tweet(self):
        raw = {
            "url": "https://x.com/janedoe/status/123",
            "author": "Jane Doe",
            "handle": "janedoe",
            "text": "Big news about Debswana today",
            "published_raw": "2026-04-22T08:00:00.000Z",
            "replies_raw": "1",
            "retweets_raw": "3",
            "likes_raw": "1.2K",
        }
        post = _normalise(raw)
        self.assertEqual(post["url"], raw["url"])
        self.assertEqual(post["platform"], "x")
        self.assertEqual(post["author"], "Jane Doe")
        self.assertEqual(post["author_handle"], "janedoe")
        self.assertEqual(post["text"], raw["text"])
        self.assertEqual(post["title"], raw["text"])
        self.assertEqual(post["snippet"], raw["text"])
        self.assertEqual(post["engagement"], {"likes": 1200, "shares": 3, "comments": 1})
        self.assertEqual(post["followers"], 0)
        self.assertIsInstance(post["published_at"], datetime)
        self.assertEqual(post["source_type"], "social")

    def test_title_uses_first_line_only(self):
        raw = {"url": "https://x.com/u/status/1", "text": "Line one\nLine two", "handle": "u"}
        post = _normalise(raw)
        self.assertEqual(post["title"], "Line one")

    def test_title_falls_back_to_attribution_when_no_text(self):
        raw = {"url": "https://x.com/u/status/1", "text": "", "author": "", "handle": "u"}
        post = _normalise(raw)
        self.assertEqual(post["title"], "@u on X")

    def test_no_url_returns_none(self):
        self.assertIsNone(_normalise({"url": "", "text": "hello"}))


# ── _extract_tweet_fields ─────────────────────────────────────────────────────

def _make_article(*, href="/janedoe/status/123", datetime_attr="2026-04-22T08:00:00.000Z",
                   text="Big news", name_text="Jane Doe\n@janedoe", counts=("1", "2", "3")):
    """Build a mocked Playwright element handle for one <article data-testid="tweet">."""
    time_el = MagicMock()
    time_el.evaluate.return_value = href
    time_el.get_attribute.return_value = datetime_attr

    text_el = MagicMock()
    text_el.inner_text.return_value = text

    name_el = MagicMock()
    name_el.inner_text.return_value = name_text

    reply_el, retweet_el, like_el = MagicMock(), MagicMock(), MagicMock()
    reply_el.inner_text.return_value, retweet_el.inner_text.return_value, like_el.inner_text.return_value = counts

    selector_map = {
        "time": time_el,
        'div[data-testid="tweetText"]': text_el,
        'div[data-testid="User-Name"]': name_el,
        'button[data-testid="reply"]': reply_el,
        'button[data-testid="retweet"]': retweet_el,
        'button[data-testid="like"]': like_el,
    }
    article = MagicMock()
    article.query_selector.side_effect = lambda sel: selector_map.get(sel)
    return article


class ExtractTweetFieldsTests(TestCase):
    def test_happy_path(self):
        article = _make_article()
        raw = _extract_tweet_fields(article)
        self.assertEqual(raw["url"], "https://x.com/janedoe/status/123")
        self.assertEqual(raw["handle"], "janedoe")
        self.assertEqual(raw["author"], "Jane Doe")
        self.assertEqual(raw["text"], "Big news")
        self.assertEqual(raw["published_raw"], "2026-04-22T08:00:00.000Z")
        self.assertEqual(raw["replies_raw"], "1")
        self.assertEqual(raw["retweets_raw"], "2")
        self.assertEqual(raw["likes_raw"], "3")

    def test_missing_time_element_returns_none(self):
        article = MagicMock()
        article.query_selector.return_value = None
        self.assertIsNone(_extract_tweet_fields(article))

    def test_missing_permalink_returns_none(self):
        article = _make_article()
        article.query_selector.side_effect = lambda sel: (
            MagicMock(evaluate=MagicMock(return_value=""), get_attribute=MagicMock(return_value=""))
            if sel == "time" else None
        )
        self.assertIsNone(_extract_tweet_fields(article))

    def test_stale_element_error_returns_none(self):
        article = MagicMock()
        article.query_selector.side_effect = Exception("element is not attached to the DOM")
        self.assertIsNone(_extract_tweet_fields(article))

    def test_author_falls_back_to_handle_without_name_block(self):
        article = _make_article(name_text="")
        raw = _extract_tweet_fields(article)
        self.assertEqual(raw["author"], "janedoe")


# ── fetch_mentions ────────────────────────────────────────────────────────────

class FetchMentionsTests(TestCase):
    @override_settings(CRAWLER=NO_SESSION_SETTINGS)
    def test_no_storage_state_returns_empty(self):
        self.assertEqual(fetch_mentions(["Debswana"]), [])

    @override_settings(CRAWLER=X_SCRAPER_SETTINGS)
    def test_no_terms_returns_empty(self):
        self.assertEqual(fetch_mentions([]), [])

    @override_settings(CRAWLER=X_SCRAPER_SETTINGS)
    @patch("discovery.services.x_scraper.os.path.isfile", return_value=False)
    def test_missing_session_file_returns_empty(self, _mock_isfile):
        self.assertEqual(fetch_mentions(["Debswana"]), [])

    @override_settings(CRAWLER=X_SCRAPER_SETTINGS)
    @patch("discovery.services.x_scraper.os.path.isfile", return_value=True)
    @patch("discovery.services.x_scraper._run_search")
    def test_happy_path_normalises_raw_posts(self, mock_run, _mock_isfile):
        mock_run.return_value = [{
            "url": "https://x.com/janedoe/status/123",
            "author": "Jane Doe", "handle": "janedoe", "text": "Big news",
            "published_raw": "2026-04-22T08:00:00.000Z",
            "replies_raw": "1", "retweets_raw": "2", "likes_raw": "3",
        }]
        posts = fetch_mentions(["Debswana"], max_items=5)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["platform"], "x")
        self.assertEqual(posts[0]["url"], "https://x.com/janedoe/status/123")

    @override_settings(CRAWLER=X_SCRAPER_SETTINGS)
    @patch("discovery.services.x_scraper.os.path.isfile", return_value=True)
    @patch("discovery.services.x_scraper._run_search")
    def test_string_term_is_wrapped(self, mock_run, _mock_isfile):
        mock_run.return_value = []
        fetch_mentions("Debswana")
        # _run_search is called positionally: (url, storage_state, max_items, ...)
        called_url = mock_run.call_args[0][0]
        self.assertIn("Debswana", called_url)

    @override_settings(CRAWLER=X_SCRAPER_SETTINGS)
    @patch("discovery.services.x_scraper.os.path.isfile", return_value=True)
    @patch("discovery.services.x_scraper._run_search")
    def test_unusable_raw_posts_are_dropped(self, mock_run, _mock_isfile):
        mock_run.return_value = [{"url": "", "text": "no permalink"}]
        self.assertEqual(fetch_mentions(["Debswana"]), [])


# ── _run_search ───────────────────────────────────────────────────────────────

class RunSearchTests(TestCase):
    @patch("discovery.services.x_scraper.sync_playwright")
    def test_browser_failure_returns_empty(self, mock_sync_playwright):
        mock_sync_playwright.side_effect = Exception("browser launch failed")
        from discovery.services.x_scraper import _run_search
        result = _run_search(
            "https://x.com/search?q=x", "/fake/storage_state.json",
            max_items=10, max_scrolls=1, scroll_pause_ms=0, nav_timeout_ms=1000,
        )
        self.assertEqual(result, [])
