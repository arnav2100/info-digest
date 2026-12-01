"""Tests for grouping and ranking stories in digest.py.

Run them with:   py -m unittest test_ranking -v

Ranking order: 1) how many websites covered a story, 2) how recent it is
(in 6-hour blocks), 3) how well it matches your keywords.
"""

import unittest
from datetime import date, datetime, timedelta, timezone

from digest import (add_topic_scores, make_keyword_pattern, rank_stories,
                    remove_duplicates, split_by_seen)

# A fixed "now", so the tests give the same result on any day.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def make_article(title, link, source, hours_old=1, description=""):
    """Make a pretend article with the parts grouping and ranking use."""
    return {"title": title, "link": link, "source": source,
            "date": NOW - timedelta(hours=hours_old), "description": description}


class RankingTests(unittest.TestCase):

    def test_story_from_3_sources_ranks_above_story_from_1(self):
        """The test you asked for: a story covered by 3 websites ranks
        above a story covered by 1, even though the single one is newer."""
        articles = [
            make_article("Chip maker Nvidia reports record quarterly earnings",
                         "https://www.bbc.co.uk/news/nvidia-1", "BBC Technology", hours_old=10),
            make_article("Chip maker Nvidia reports record quarterly earnings",
                         "https://www.cnbc.com/nvidia-earnings", "CNBC Technology", hours_old=9),
            make_article("Chip maker Nvidia reports record quarterly earnings!",
                         "https://www.nytimes.com/nvidia", "NYT Technology", hours_old=8),
            make_article("Small startup opens a new office in Lisbon",
                         "https://www.theverge.com/lisbon-office", "The Verge", hours_old=1),
        ]
        stories = remove_duplicates(articles)
        self.assertEqual(len(stories), 2)  # the 3 copies became 1 story

        ranked = rank_stories(stories, NOW)
        self.assertEqual(ranked[0]["source_count"], 3)
        self.assertIn("Nvidia", ranked[0]["title"])
        self.assertEqual(ranked[1]["source_count"], 1)

    def test_newer_story_wins_when_coverage_is_equal(self):
        old = make_article("Old news about cloud prices", "https://a.com/1", "A", hours_old=30)
        new = make_article("Fresh news about phone sales", "https://b.com/2", "B", hours_old=2)
        ranked = rank_stories(remove_duplicates([old, new]), NOW)
        self.assertEqual(ranked[0]["title"], "Fresh news about phone sales")

    def test_keywords_break_a_tie_within_the_same_6_hours(self):
        """Both stories are from the last 6 hours and have 1 source, so
        the better keyword match ranks first, even though it's older."""
        newer = make_article("Weather service updates its website", "https://a.com/1", "A", hours_old=1)
        better_match = make_article("Anthropic releases a new Claude model", "https://b.com/2", "B", hours_old=4)
        topics = {"AI": make_keyword_pattern(["AI", "Claude", "Anthropic"])}
        stories = remove_duplicates([newer, better_match])
        for story in stories:
            add_topic_scores(story, topics)
        ranked = rank_stories(stories, NOW)
        self.assertEqual(ranked[0]["title"], "Anthropic releases a new Claude model")
        self.assertEqual(ranked[0]["keyword_score"], 2)

    def test_same_website_counts_once(self):
        """BBC Technology and BBC Business are 2 feeds but 1 website."""
        tech = make_article("Bank of England cuts interest rates again",
                            "https://www.bbc.co.uk/news/rates", "BBC Technology")
        business = make_article("Bank of England cuts interest rates again",
                                "https://www.bbc.co.uk/news/rates", "BBC Business")
        stories = remove_duplicates([tech, business])
        self.assertEqual(len(stories), 1)
        self.assertEqual(stories[0]["source_count"], 1)
        self.assertEqual(stories[0]["also_reported_by"], [])


class LooserCheckTests(unittest.TestCase):

    def test_reworded_headlines_about_one_event_are_grouped(self):
        a = make_article("Apple buys chip startup Ampere for $2bn", "https://a.com/1", "A")
        b = make_article("Ampere acquired by Apple in $2bn chip deal", "https://b.com/2", "B")
        stories = remove_duplicates([a, b])
        self.assertEqual(len(stories), 1)
        self.assertEqual(stories[0]["source_count"], 2)

    def test_look_alike_headlines_on_one_website_are_not_grouped(self):
        """Real Wired headlines (1 Dec 2026): different shopping articles
        that look alike. They must stay separate."""
        a = make_article("Uber Eats Promo Codes: $15 Off│December 2026",
                         "https://www.wired.com/story/uber-eats-promo-code/", "Wired")
        b = make_article("Columbia Promo Codes: 15% Off | December 2026",
                         "https://www.wired.com/story/columbia-promo-code/", "Wired")
        self.assertEqual(len(remove_duplicates([a, b])), 2)

    def test_different_ai_stories_are_not_grouped(self):
        a = make_article("OpenAI launches new AI model for coding", "https://a.com/1", "A")
        b = make_article("Google launches AI model for weather forecasts", "https://b.com/2", "B")
        self.assertEqual(len(remove_duplicates([a, b])), 2)


class MainTopicTests(unittest.TestCase):

    def test_story_goes_in_its_best_matching_topic(self):
        topics = {
            "AI": make_keyword_pattern(["AI"]),
            "Business": make_keyword_pattern(["earnings", "market", "stock"]),
        }
        story = make_article("AI chip stock jumps after earnings beat the market",
                             "https://a.com/1", "A")
        add_topic_scores(story, topics)
        self.assertEqual(story["topics"], ["AI", "Business"])
        self.assertEqual(story["main_topic"], "Business")  # 3 hits beat 1


class SeenTests(unittest.TestCase):

    def test_story_seen_yesterday_stays_hidden_with_a_new_website(self):
        """Yesterday we showed the BBC copy. Today CNBC covers the same
        story with a new link. The story must stay hidden."""
        bbc = make_article("Chip maker Nvidia reports record quarterly earnings",
                           "https://www.bbc.co.uk/news/nvidia-1", "BBC Technology")
        cnbc = make_article("Chip maker Nvidia reports record quarterly earnings",
                            "https://www.cnbc.com/nvidia-earnings", "CNBC Technology")
        # CNBC comes first, so the kept copy has a link we've never seen.
        stories = remove_duplicates([cnbc, bbc])
        seen = {"https://www.bbc.co.uk/news/nvidia-1": "2026-11-30T09:00:00+00:00"}
        new, earlier_today, hidden = split_by_seen(stories, seen, today=date(2026, 12, 1))
        self.assertEqual((len(new), len(earlier_today), hidden), (0, 0, 1))

    def test_story_never_seen_is_new(self):
        story = remove_duplicates([make_article("Brand new story here today", "https://a.com/1", "A")])
        new, earlier_today, hidden = split_by_seen(story, {}, today=date(2026, 12, 1))
        self.assertEqual((len(new), len(earlier_today), hidden), (1, 0, 0))


if __name__ == "__main__":
    unittest.main()
