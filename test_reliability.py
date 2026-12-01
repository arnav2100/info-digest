"""Tests for the quality rules in digest.py (is_usable).

Run them with:   py -m unittest test_reliability -v

An article is only shown if it has a title, a proper web link and a
date, and is no older than MAX_AGE_HOURS (48 hours).
"""

import unittest
from datetime import datetime, timedelta, timezone

from digest import MAX_AGE_HOURS, is_usable

# A fixed "now", so the tests give the same result on any day.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def make_article(title="Chip maker reports record earnings",
                 link="https://example.com/news/chips",
                 hours_old=2):
    """Make a pretend article. hours_old=None means "no date"."""
    date = None if hours_old is None else NOW - timedelta(hours=hours_old)
    return {"title": title, "link": link, "date": date}


class ReliabilityTests(unittest.TestCase):

    def test_fresh_complete_article_is_kept(self):
        self.assertTrue(is_usable(make_article(), NOW))

    def test_article_just_inside_the_limit_is_kept(self):
        self.assertTrue(is_usable(make_article(hours_old=MAX_AGE_HOURS), NOW))

    def test_old_article_is_skipped(self):
        self.assertFalse(is_usable(make_article(hours_old=MAX_AGE_HOURS + 1), NOW))

    def test_missing_title_is_skipped(self):
        self.assertFalse(is_usable(make_article(title=""), NOW))
        self.assertFalse(is_usable(make_article(title="   "), NOW))  # only spaces

    def test_missing_link_is_skipped(self):
        self.assertFalse(is_usable(make_article(link=""), NOW))
        self.assertFalse(is_usable(make_article(link="not-a-web-address"), NOW))

    def test_undated_article_is_skipped(self):
        self.assertFalse(is_usable(make_article(hours_old=None), NOW))


if __name__ == "__main__":
    unittest.main()
