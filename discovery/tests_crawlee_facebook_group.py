"""
Tests for discovery/services/crawlee_facebook_group.py

Only the pure-Python pieces (date parsing, dict normalisation) are covered
here — no Playwright/Crawlee browser session is exercised (that needs a real
login session this environment doesn't have; see `manage.py
test_facebook_crawlee` for manual verification against a live Group, and
this module's own docstring for what's still unverified about the DOM
selectors themselves).
"""
from datetime import datetime

from django.test import TestCase

from discovery.services.crawlee_facebook_group import (
    _normalise_comment,
    _normalise_post,
    _parse_date,
)


class ParseDateTests(TestCase):
    def test_parses_fuzzy_relative_string(self):
        # Facebook timestamps render as things like "2d" / "March 3 at 10:00 AM"
        # in the DOM — fuzzy=True lets dateutil pull a date out of surrounding
        # text rather than requiring an exact format.
        dt = _parse_date("March 3, 2026 at 10:00 AM")
        self.assertIsInstance(dt, datetime)
        self.assertEqual(dt.year, 2026)

    def test_none_returns_none(self):
        self.assertIsNone(_parse_date(None))

    def test_empty_string_returns_none(self):
        self.assertIsNone(_parse_date(""))

    def test_garbage_returns_none(self):
        self.assertIsNone(_parse_date("not a date at all!!"))


class NormalisePostTests(TestCase):
    def test_maps_core_fields(self):
        raw = {
            "url": "https://www.facebook.com/groups/1/posts/2",
            "text": "What do people think of the new mine?",
            "author": "Jane Doe",
            "published_raw": "2026-08-20",
        }
        post = _normalise_post(raw)
        self.assertEqual(post["url"], raw["url"])
        self.assertEqual(post["platform"], "facebook_group")
        self.assertEqual(post["author"], "Jane Doe")
        self.assertEqual(post["text"], raw["text"])
        self.assertEqual(post["title"], raw["text"])
        self.assertEqual(post["source_type"], "social")
        self.assertEqual(post["followers"], 0)
        self.assertNotIn("is_comment", post)

    def test_no_url_returns_none(self):
        self.assertIsNone(_normalise_post({"text": "hello"}))

    def test_title_falls_back_to_attribution_when_no_text(self):
        post = _normalise_post({"url": "https://facebook.com/groups/1/posts/2", "author": "Jane"})
        self.assertEqual(post["text"], "")
        self.assertEqual(post["title"], "Jane in Facebook Group")

    def test_title_uses_first_line_only(self):
        post = _normalise_post({"url": "u", "text": "Headline line\nrest of body"})
        self.assertEqual(post["title"], "Headline line")


class NormaliseCommentTests(TestCase):
    def test_maps_core_fields_and_tags_as_comment(self):
        raw = {"text": "This is great news for the town!", "author": "Jane Doe"}
        comment = _normalise_comment("https://facebook.com/groups/1/posts/2", 0, raw)
        self.assertEqual(comment["platform"], "facebook_group")
        self.assertEqual(comment["author"], "Jane Doe")
        self.assertEqual(comment["text"], raw["text"])
        self.assertTrue(comment["is_comment"])
        self.assertEqual(comment["parent_url"], "https://facebook.com/groups/1/posts/2")
        self.assertEqual(comment["followers"], 0)

    def test_empty_text_returns_none(self):
        self.assertIsNone(_normalise_comment("https://facebook.com/groups/1/posts/2", 0, {"author": "A"}))

    def test_url_synthesised_from_parent_and_index(self):
        comment = _normalise_comment("https://facebook.com/groups/1/posts/2", 3, {"text": "hi"})
        self.assertEqual(comment["url"], "https://facebook.com/groups/1/posts/2?comment_index=3")

    def test_distinct_indices_give_distinct_urls(self):
        c0 = _normalise_comment("https://facebook.com/groups/1/posts/2", 0, {"text": "first"})
        c1 = _normalise_comment("https://facebook.com/groups/1/posts/2", 1, {"text": "second"})
        self.assertNotEqual(c0["url"], c1["url"])
