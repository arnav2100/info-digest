"""Tests for the duplicate check in digest.py.

Run them with:   py -m unittest test_duplicates -v

The 3 test articles are one real news story (US air passengers topping
3 million a day) published on 3 different websites with 3 different links.

About the headlines: the websites could not be opened when this test was
written (they blocked automated access), so the headlines come from the
links instead. The US News link spells out its headline. The Olympian and
Star-Telegram links only have an article number (article318316577), so for
those two we use the same headline written the way US news agencies
usually write it ("U.S.", "the first time") - a little different from
US News, on purpose, to check that small differences don't matter.
"""

import unittest

from digest import remove_duplicates


def names(story):
    """The website names listed under "Also reported by"."""
    return [copy["source"] for copy in story["also_reported_by"]]


def make_article(title, link, source):
    """Make a pretend article with just the parts the duplicate check uses."""
    return {"title": title, "link": link, "source": source}


US_NEWS = make_article(
    "US daily air passengers top 3 million for first time since November 2025",
    "https://www.usnews.com/news/us/articles/2026-11-30/"
    "us-daily-air-passengers-top-3-million-for-first-time-since-november-2025",
    "US News",
)
OLYMPIAN = make_article(
    "U.S. daily air passengers top 3 million for the first time since November 2025",
    "https://www.theolympian.com/news/nation-world/national/article318316577.html",
    "The Olympian",
)
STAR_TELEGRAM = make_article(
    "U.S. daily air passengers top 3 million for the first time since November 2025",
    "https://www.star-telegram.com/news/nation-world/national/article318316577.html",
    "Star-Telegram",
)


class DuplicateStoryTests(unittest.TestCase):

    def test_three_websites_become_one_story(self):
        """The 3 copies become 1 card that lists the other 2 websites."""
        result = remove_duplicates([dict(US_NEWS), dict(OLYMPIAN), dict(STAR_TELEGRAM)])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source"], "US News")  # the first copy is kept
        self.assertEqual(names(result[0]), ["The Olympian", "Star-Telegram"])
        self.assertEqual(result[0]["source_count"], 3)

    def test_same_article_number_is_enough(self):
        """Same article number on 2 different websites = same story,
        even if the headlines are completely different."""
        olympian = dict(OLYMPIAN, title="Airports set a new record")
        star = dict(STAR_TELEGRAM, title="Busiest day ever for air travel")
        result = remove_duplicates([olympian, star])
        self.assertEqual(len(result), 1)
        self.assertEqual(names(result[0]), ["Star-Telegram"])

    def test_different_stories_stay_separate(self):
        """A different story that shares some words is NOT merged."""
        other = make_article(
            "US daily train passengers fall to lowest level since 2020",
            "https://www.example.com/news/trains",
            "Example News",
        )
        result = remove_duplicates([dict(US_NEWS), other])
        self.assertEqual(len(result), 2)
        self.assertEqual(names(result[0]), [])


if __name__ == "__main__":
    unittest.main()
