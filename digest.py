"""Information Digest: collects the latest news from RSS feeds.

Run it with:        py digest.py
Show everything:    py digest.py --all    (for testing; ignores seen.json)
See the options:    py digest.py --help
"""

import argparse
import concurrent.futures
import difflib
import html
import json
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

# The folder this script lives in, so files are found no matter
# which folder you run the script from.
HERE = Path(__file__).parent
SOURCES_FILE = HERE / "sources.txt"
KEYWORDS_FILE = HERE / "keywords.txt"
SEEN_FILE = HERE / "seen.json"
OUTPUT_FILE = HERE / "digest.html"
# A plain version to share: headlines, sources, times and links only.
PUBLIC_FILE = HERE / "public.html"
# Remembers what we found on each article's own web page (its main
# image and word count), so each page only has to be visited once.
PAGE_CACHE_FILE = HERE / "page_cache.json"

# Forget articles we saw more than this many days ago, so seen.json
# doesn't keep growing forever. (Feeds only show recent articles,
# so an old article won't come back.)
FORGET_AFTER_DAYS = 60

# Skip articles older than this many hours. The page is about what's
# happening now, so older news is left out.
MAX_AGE_HOURS = 48

# How long to wait for a feed before giving up (in seconds).
TIMEOUT_SECONDS = 15

# Some websites block programs that don't say who they are,
# so we send a simple name with every request.
USER_AGENT = "InfoDigest/0.1 (personal news reader)"

# Longest description we keep, in characters.
MAX_DESCRIPTION = 250

# Reading speed used for "4 min read" (an average adult reads ~230).
WORDS_PER_MINUTE = 230

# If a feed gives us fewer words than this, it's probably only a
# teaser, so we count the words on the article's own page instead.
TEASER_WORDS = 400

# How many article pages to download at the same time, and the
# largest page we'll download (bigger pages are cut off).
PAGE_WORKERS = 6
MAX_PAGE_BYTES = 3_000_000

# Feeds put some tags in a "namespace" (a kind of label). These short
# names let us write "atom:entry" instead of the long URL.
ATOM = {"atom": "http://www.w3.org/2005/Atom"}
MEDIA = "{http://search.yahoo.com/mrss/}"  # images: <media:content>
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"  # full text
DC_CREATOR = "{http://purl.org/dc/elements/1.1/}creator"  # the author


def read_list(path):
    """Read a text file and return its lines as a Python list.

    Blank lines and lines starting with # are skipped. Used for both
    sources.txt (feed URLs) and keywords.txt (topics).
    """
    items = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()  # remove spaces at the start and end
        if line and not line.startswith("#"):
            items.append(line)
    return items


def load_sources(path):
    """Read the feed list and return a list of (name, URL) pairs.

    Each line is either    Short Name | https://...
    or just                https://...
    In the second case the name is "" (empty), which means: use the
    name the feed gives itself.
    """
    sources = []
    for line in read_list(path):
        # rpartition splits at the LAST "|": what's before it is the
        # name, what's after it is the URL.
        name, bar, url = line.rpartition("|")
        sources.append((name.strip(), url.strip()))
    return sources


def make_keyword_pattern(keywords):
    """Build one search pattern that finds any of the keywords.

    - Whole words only: "AI" matches "AI tools" but NOT "said" or "email".
    - An optional "s" at the end: "LLM" also matches "LLMs".
    - Uppercase and lowercase are treated the same.
    """
    # re.escape() makes sure symbols in a keyword (like "C++") are
    # searched for literally. "|" means "or" in a pattern.
    options = "|".join(re.escape(word) for word in keywords)
    return re.compile(rf"\b(?:{options})s?\b", re.IGNORECASE)


def load_topics(path):
    """Read keywords.txt and return {topic name: search pattern}.

    A line can be a topic with its keywords:   AI: AI, LLM, Claude
    or a single keyword, which is its own topic:   robotics
    An empty result ({}) means: no filter, keep every article.
    """
    if not path.exists():
        print(f"[WARNING] {path.name} not found, so all articles are kept.")
        return {}
    keywords_by_topic = {}
    for line in read_list(path):
        if ":" in line:
            topic, _, words = line.partition(":")
            words = [w.strip() for w in words.split(",") if w.strip()]
        else:
            topic, words = line, [line]
        topic = topic.strip()
        if topic and words:
            keywords_by_topic.setdefault(topic, []).extend(words)
    if not keywords_by_topic:
        print(f"[WARNING] {path.name} has no keywords, so all articles are kept.")
    return {topic: make_keyword_pattern(words)
            for topic, words in keywords_by_topic.items()}


def keyword_hits(article, topics):
    """Return {topic: how many DIFFERENT keywords of that topic the
    article's title or description mentions}.

    Example: "Anthropic's Claude beats other LLMs" gives {"AI": 3, ...}
    (Anthropic, Claude, LLM). Plurals count as the same keyword.
    """
    text = article["title"] + " " + article.get("description", "")
    hits = {}
    for topic, pattern in topics.items():
        found = {word.lower().removesuffix("s") for word in pattern.findall(text)}
        hits[topic] = len(found)
    return hits


def add_topic_scores(article, topics):
    """Give an article three things, based on keywords.txt:

    - topics: every topic it mentions, e.g. ["AI", "Data"];
    - keyword_score: how many different keywords it mentions in total
      (used to rank stories: a better match ranks a little higher);
    - main_topic: the ONE topic section it goes in on the page: the
      topic with the most keyword hits. On a tie, the topic that comes
      first in keywords.txt wins.
    """
    hits = keyword_hits(article, topics)
    article["topics"] = [topic for topic, count in hits.items() if count]
    article["keyword_score"] = sum(hits.values())
    # max() returns the FIRST highest one, so ties go to the earlier topic.
    article["main_topic"] = max(article["topics"], key=hits.get) if article["topics"] else ""


def fetch_feed(url):
    """Download a feed and return its raw contents (bytes)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return response.read()


def plain_text(text):
    """Remove HTML tags and codes like &amp; and return plain text."""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)  # remove anything like <...>
    text = html.unescape(text)  # &amp; becomes &, and so on
    return " ".join(text.split())  # squash extra spaces and newlines


def count_words(text):
    """Count the words in some text (HTML tags are ignored)."""
    return len(plain_text(text).split())


def web_link(url):
    """Return the URL if it's a normal web address, otherwise ""."""
    url = (url or "").strip()
    return url if url.startswith(("http://", "https://")) else ""


def find_feed_image(item, html_text):
    """Look for an article image inside a feed item.

    Feeds put pictures in different places, so we try them in order:
    <media:content>, <media:thumbnail>, <enclosure>, and finally the
    first <img> inside the article's text. Returns "" if none.
    """
    # .iter() also looks inside <media:group> wrappers.
    for media in item.iter(MEDIA + "content"):
        kind = (media.get("medium") or media.get("type") or "").lower()
        url = media.get("url", "")
        if kind.startswith("image") or re.search(r"\.(jpe?g|png|webp|gif)\b", url, re.I):
            if web_link(url):
                return web_link(url)
    for thumb in item.iter(MEDIA + "thumbnail"):
        if web_link(thumb.get("url")):
            return web_link(thumb.get("url"))
    for tag in ("enclosure", "{http://www.w3.org/2005/Atom}link"):
        for enclosure in item.findall(tag):
            if (enclosure.get("type") or "").startswith("image"):
                url = enclosure.get("url") or enclosure.get("href")
                if web_link(url):
                    return web_link(url)
    match = re.search(r"""<img[^>]+src=["']([^"']+)""", html_text or "", re.I)
    return web_link(html.unescape(match.group(1))) if match else ""


def clean_text(text):
    """Turn a messy description into short, plain text.

    Feeds often include HTML tags (like <p> or <img>) and codes
    like &amp; in descriptions. We remove the tags, turn the codes
    back into normal characters, and shorten the result.
    """
    text = plain_text(text)
    if len(text) > MAX_DESCRIPTION:
        # Cut at the last space so we don't chop a word in half.
        text = text[:MAX_DESCRIPTION].rsplit(" ", 1)[0] + "..."
    return text


def parse_date(text):
    """Turn a date written in a feed into a Python datetime.

    RSS dates look like  "Mon, 23 Nov 2026 09:15:00 +0000".
    Atom dates look like "2026-11-23T09:15:00Z".
    If the date can't be read, we return None.
    """
    if not text:
        return None
    text = text.strip()
    try:
        date = parsedate_to_datetime(text)  # RSS style
    except (TypeError, ValueError):
        try:
            date = datetime.fromisoformat(text)  # Atom style
        except ValueError:
            return None
    # Some dates have no time zone. Treat them as UTC so that
    # all dates can be compared and sorted together.
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date


def parse_feed(data, url):
    """Read a feed's XML and return a list of articles.

    Each article is a dictionary with: title, link, source, date,
    description, author, image (a picture URL or ""), and words (how
    long the text in the feed is, or None if the feed has no full text).
    Works with both RSS and Atom feeds.
    """
    root = ET.fromstring(data)
    articles = []

    if root.tag == "{http://www.w3.org/2005/Atom}feed":
        # --- Atom feed ---
        source = root.findtext("atom:title", default=url, namespaces=ATOM)
        for entry in root.findall("atom:entry", ATOM):
            link_tag = entry.find("atom:link", ATOM)
            summary = entry.findtext("atom:summary", "", ATOM)
            content = entry.findtext("atom:content", "", ATOM)
            articles.append({
                "title": clean_text(entry.findtext("atom:title", "", ATOM)),
                "link": link_tag.get("href", "") if link_tag is not None else "",
                "source": source.strip(),
                "date": parse_date(
                    entry.findtext("atom:published", "", ATOM)
                    or entry.findtext("atom:updated", "", ATOM)
                ),
                "description": clean_text(summary or content),
                "author": entry.findtext("atom:author/atom:name", "", ATOM).strip(),
                "image": find_feed_image(entry, content + summary),
                "words": count_words(content) if content else None,
            })
    else:
        # --- RSS feed ---
        source = root.findtext("channel/title", default=url)
        for item in root.findall("channel/item"):
            description = item.findtext("description", "")
            content = item.findtext(CONTENT, "")  # full text, if the feed has it
            articles.append({
                "title": clean_text(item.findtext("title", "")),
                "link": item.findtext("link", "").strip(),
                "source": source.strip(),
                "date": parse_date(item.findtext("pubDate", "")),
                "description": clean_text(description),
                "author": item.findtext(DC_CREATOR, "").strip(),
                "image": find_feed_image(item, content + description),
                "words": count_words(content) if content else None,
            })

    return articles


# ---------------------------------------------------------------------------
# ARTICLE PAGES: images and reading time the feed didn't give us
# ---------------------------------------------------------------------------
class PageReader(HTMLParser):
    """Reads an article's web page and notes two things:

    - image: the page's main picture. News sites list it in a tag like
      <meta property="og:image" content="https://...jpg"> so that
      social media can show a preview.
    - words: how many words are in the page's paragraphs (<p> tags),
      which is roughly the length of the article.
    """

    def __init__(self):
        super().__init__()  # set up the built-in HTMLParser first
        self.image = ""
        self.words = 0
        self.in_paragraph = 0  # are we inside a <p> right now?
        self.in_script = 0  # are we inside <script> or <style>?

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)  # [("name", "value"), ...] -> {"name": "value"}
        if tag == "meta" and not self.image:
            kind = attrs.get("property") or attrs.get("name") or ""
            if kind in ("og:image", "twitter:image"):
                self.image = attrs.get("content") or ""
        elif tag == "p":
            self.in_paragraph += 1
        elif tag in ("script", "style"):
            self.in_script += 1

    def handle_endtag(self, tag):
        if tag == "p" and self.in_paragraph:
            self.in_paragraph -= 1
        elif tag in ("script", "style") and self.in_script:
            self.in_script -= 1

    def handle_data(self, data):
        if self.in_paragraph and not self.in_script:
            self.words += len(data.split())


def fetch_page_info(url):
    """Download one article page and return {"image": ..., "words": ...}."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        page = response.read(MAX_PAGE_BYTES).decode(charset, errors="replace")
    reader = PageReader()
    reader.feed(page)
    # The image address can be relative (like "/img/a.jpg"), so we
    # join it to the page's address to get a full link.
    image = web_link(urllib.parse.urljoin(url, html.unescape(reader.image)))
    return {"image": image, "words": reader.words}


def needs_page_lookup(article):
    """True if the feed didn't give us an image or the full text."""
    return not article["image"] or (article["words"] or 0) < TEASER_WORDS


def load_page_cache():
    """Read page_cache.json ({link: {"image", "words", "fetched"}})."""
    if not PAGE_CACHE_FILE.exists():
        return {}
    try:
        cache = json.loads(PAGE_CACHE_FILE.read_text(encoding="utf-8-sig"))
        return cache if isinstance(cache, dict) else {}
    except (ValueError, UnicodeDecodeError):
        print(f"[WARNING] {PAGE_CACHE_FILE.name} is damaged. Starting a new one.")
        return {}


def save_page_cache(cache):
    """Write page_cache.json, forgetting entries older than FORGET_AFTER_DAYS."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=FORGET_AFTER_DAYS)
    kept = {link: info for link, info in cache.items()
            if (parse_date(info.get("fetched")) or cutoff) >= cutoff}
    PAGE_CACHE_FILE.write_text(json.dumps(kept, indent=2), encoding="utf-8")


def add_page_details(articles):
    """Fill in missing images and reading times from the article pages.

    Pages we've visited before come from page_cache.json. New ones are
    downloaded several at a time (PAGE_WORKERS), which is much faster
    than one by one. A page that fails is simply skipped: its card
    gets a placeholder instead of an image.
    """
    cache = load_page_cache()
    wanted = [a for a in articles if web_link(a["link"]) and needs_page_lookup(a)]
    to_fetch = list({a["link"] for a in wanted if a["link"] not in cache})
    failed = 0

    if to_fetch:
        print(f"\nLooking up {plural(len(to_fetch), 'article page')} "
              "for images and reading times...")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # A "thread pool" is a team of helpers that each download
        # one page at a time, all working at once.
        with concurrent.futures.ThreadPoolExecutor(max_workers=PAGE_WORKERS) as pool:
            jobs = {pool.submit(fetch_page_info, link): link for link in to_fetch}
            for job in concurrent.futures.as_completed(jobs):
                link = jobs[job]
                try:
                    cache[link] = {**job.result(), "fetched": now}
                except Exception:
                    failed += 1  # not saved, so we'll try again next run
        if failed:
            print(f"[WARNING] {plural(failed, 'article page')} could not be "
                  "loaded. Those cards will use a placeholder.")
        save_page_cache(cache)

    for article in articles:
        info = cache.get(article["link"])
        if info:
            if not article["image"]:
                article["image"] = info.get("image", "")
            # Use the page's word count if it's longer than the feed's.
            if info.get("words", 0) > (article["words"] or 0):
                article["words"] = info["words"]
        words = article["words"]
        # Round to the nearest minute, but never show "0 min read".
        article["minutes"] = max(1, round(words / WORDS_PER_MINUTE)) if words else None

    return len(to_fetch) - failed, failed


def is_usable(article, now):
    """Return True if an article is good enough to show.

    We skip an article if:
    - it has no title, or no proper web link (we can't show or open it);
    - it has no date (we can't tell if it's fresh);
    - it's older than MAX_AGE_HOURS.
    now must be a date with a time zone, e.g. datetime.now(timezone.utc).
    """
    if not article["title"].strip() or not web_link(article["link"]):
        return False
    if article["date"] is None:
        return False
    return now - article["date"] <= timedelta(hours=MAX_AGE_HOURS)


# Little words that don't change what a headline is about. We ignore
# them, so "...for the first time" and "...for first time" look the same.
SMALL_WORDS = {
    "a", "an", "the", "and", "or", "but", "of", "for", "to", "in", "on",
    "at", "by", "with", "from", "as", "is", "are", "was", "were", "be",
    "it", "its", "this", "that",
}

# How alike two cleaned headlines must be (0 = nothing alike, 1 = exactly
# the same) to count as the same story. 0.85 means "about 85% the same".
SIMILAR_ENOUGH = 0.85

# Very short headlines ("Live updates") match each other too easily, so
# we only compare "similar" headlines when they have at least this many
# words left after cleaning. (Exact matches always count.)
MIN_WORDS_TO_COMPARE = 4

# The looser "same news event" check (rule 4 in same_story): different
# websites write their own headlines, e.g.
#     "Apple buys chip startup Ampere for $2bn"
#     "Ampere acquired by Apple in $2bn chip deal"
# They count as the same event if they share at least SHARED_WORDS_NEEDED
# important words, AND those shared words are at least SHARED_PART_NEEDED
# (60%) of the shorter headline's important words.
SHARED_WORDS_NEEDED = 3
SHARED_PART_NEEDED = 0.6

# Common news words that appear in all kinds of headlines, so sharing
# them doesn't mean two headlines are about the same event.
NEWS_WORDS = {
    "says", "said", "say", "new", "report", "reports", "after", "over",
    "about", "could", "would", "will", "how", "why", "what", "who", "when",
    "more", "than", "has", "have", "had", "not", "can", "may", "now", "just",
    "into", "out", "up", "you", "your", "they", "their", "his", "her", "our",
    "first", "year", "years", "week", "today", "amid", "via", "here", "there",
}


def clean_headline(title):
    """Make a headline easy to compare with other headlines.

    "U.S. air passengers top 3 million for the first time!"
    becomes "us air passengers top 3 million first time":
    lowercase, no punctuation, no small words.
    """
    text = re.sub(r"[^\w\s]", "", title.lower())  # drop anything that isn't a letter, digit or space
    words = [word for word in text.split() if word not in SMALL_WORDS]
    return " ".join(words)


def important_words(headline):
    """Return the set of words that say what a cleaned headline is about.

    We drop common news words (NEWS_WORDS) and words shorter than 3
    letters, unless they contain a digit ("2bn" and "5g" are kept).
    A plural "s" is removed, so "chips" and "chip" count as the same word.
    """
    words = set()
    for word in headline.split():
        if word in NEWS_WORDS:
            continue
        if len(word) < 3 and not any(ch.isdigit() for ch in word):
            continue
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        words.add(word)
    return words


def website(link):
    """Return the website part of a link, e.g. "theolympian.com"."""
    site = urllib.parse.urlparse(link).netloc.lower()
    return site.removeprefix("www.")


def article_number(link):
    """Return the article number in a link, or "" if there isn't one.

    Some news groups publish one story on many of their websites with
    the same number, e.g. .../article318316577.html. We look for a run
    of 6 or more digits in the link's path (short numbers like the year
    "2026" are too common to mean anything).
    """
    path = urllib.parse.urlparse(link).path
    numbers = re.findall(r"\d{6,}", path)
    return max(numbers, key=len) if numbers else ""


def same_story(a, b):
    """Decide if two articles are the same story. Each one is a small
    dictionary made by remove_duplicates() with: link, site, number,
    headline and words (its important words)."""
    # 1. Exactly the same link.
    if a["link"] and a["link"] == b["link"]:
        return True
    # 2. Same article number, on two different websites.
    if a["number"] and a["number"] == b["number"] and a["site"] != b["site"]:
        return True
    # 3. Headlines that are the same, or very nearly the same.
    if not a["headline"] or not b["headline"]:
        return False
    if a["headline"] == b["headline"]:
        return True
    # The "similar headline" rules below only compare DIFFERENT websites.
    # One website doesn't publish the same story twice under different
    # links, but it does publish many look-alike headlines, e.g.
    # "Uber Eats Promo Codes: $15 Off" and "Columbia Promo Codes: 15% Off".
    if a["site"] == b["site"]:
        return False
    long_enough = min(len(a["headline"].split()),
                      len(b["headline"].split())) >= MIN_WORDS_TO_COMPARE
    if not long_enough:
        return False
    similarity = difflib.SequenceMatcher(None, a["headline"], b["headline"]).ratio()
    if similarity >= SIMILAR_ENOUGH:
        return True
    # 4. Reworded headlines about the same event: they share most of
    #    their important words (names, companies, numbers...).
    shared = a["words"] & b["words"]  # & = words that are in both sets
    shorter = min(len(a["words"]), len(b["words"]))
    return (len(shared) >= SHARED_WORDS_NEEDED
            and len(shared) >= SHARED_PART_NEEDED * shorter)


def remove_duplicates(articles):
    """Group copies of the same story; return one article per story.

    Two articles count as the same story if same_story() says so. The
    first copy is kept, and it gets:
    - copies: every copy of the story, as {"source", "link"} (the kept
      one first). Used to remember all of them in seen.json.
    - also_reported_by: the other WEBSITES that had it, as
      {"source", "link"}, one per website (so BBC Technology and BBC
      Business count as one website: bbc.co.uk).
    - source_count: how many different websites covered the story.
    - latest: the newest date of any copy (used for ranking).
    """
    unique = []   # the articles we keep
    details = []  # for each kept article: what we compare it by
    for article in articles:
        headline = clean_headline(article["title"])
        info = {
            "link": article["link"],
            "site": website(article["link"]),
            "number": article_number(article["link"]),
            "headline": headline,
            "words": important_words(headline),
        }
        # Look for a kept article that's the same story.
        match = None
        match_info = None
        for kept, kept_info in zip(unique, details):
            if same_story(kept_info, info):
                match, match_info = kept, kept_info
                break

        copy = {"source": article["source"], "link": article["link"]}
        if match is None:
            # A new story: this article is its first copy.
            article["copies"] = [copy]
            article["also_reported_by"] = []
            article["source_count"] = 1
            article["latest"] = article.get("date")
            info["sites"] = {info["site"]}
            unique.append(article)
            details.append(info)
            continue

        # Another copy of a story we already have.
        match["copies"].append(copy)
        if info["site"] not in match_info["sites"]:
            match_info["sites"].add(info["site"])
            match["also_reported_by"].append(copy)
            match["source_count"] = len(match_info["sites"])
        date = article.get("date")
        if date and (match["latest"] is None or date > match["latest"]):
            match["latest"] = date
    return unique


def load_seen():
    """Read seen.json and return {article ID: date first seen}.

    If the file doesn't exist yet (first run) or is damaged, we
    start with an empty memory instead of crashing.
    """
    if not SEEN_FILE.exists():
        return {}
    try:
        # "utf-8-sig" also reads files that Windows Notepad saved.
        seen = json.loads(SEEN_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(seen, dict):
            raise ValueError("expected a {...} dictionary")
        return seen
    except (ValueError, UnicodeDecodeError) as error:
        # JSONDecodeError is a kind of ValueError, so this catches it too.
        print(f"[WARNING] {SEEN_FILE.name} is damaged ({error}). "
              "Starting with an empty memory.")
        return {}


def first_seen_on(timestamp):
    """Return the day (on your computer's calendar) an article was first shown.

    seen.json stores times in UTC (world time), so we convert to local
    time first. Otherwise "today" could be off by a few hours.
    """
    date = parse_date(timestamp)
    return date.astimezone().date() if date else None


def save_seen(seen):
    """Write the memory to seen.json, dropping very old entries."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=FORGET_AFTER_DAYS)
    kept = {}
    for key, first_seen in seen.items():
        date = parse_date(first_seen)
        if date is None or date >= cutoff:  # keep if recent (or unknown)
            kept[key] = first_seen
    SEEN_FILE.write_text(json.dumps(kept, indent=2), encoding="utf-8")


def story_keys(story):
    """Return the IDs of every copy of a story (one per website link)."""
    return [copy["link"] or story["title"].lower() for copy in story["copies"]]


def split_by_seen(stories, seen, today):
    """Sort stories into: new, first shown earlier today, and hidden.

    A story is hidden if ANY of its copies was shown on an earlier day.
    (Otherwise yesterday's story would come back today just because a
    new website wrote about it, with a link we haven't seen yet.)
    Returns (new_stories, earlier_today, hidden_count).
    """
    new_stories = []
    earlier_today = []
    hidden = 0
    for story in stories:
        days = [first_seen_on(seen[key]) for key in story_keys(story) if key in seen]
        if not days:
            new_stories.append(story)
        elif all(day == today for day in days):
            earlier_today.append(story)
        else:
            hidden += 1
    return new_stories, earlier_today, hidden


# ---------------------------------------------------------------------------
# RANKING: which stories are the most important?
# ---------------------------------------------------------------------------
# Stories are compared in blocks of this many hours, so that within one
# block the keyword match can decide (see rank_stories).
RECENCY_BLOCK_HOURS = 6


def rank_stories(stories, now):
    """Return the stories sorted from most to least important.

    Stories are compared on these things, in this order:
    1. how many different websites covered it (more = more important);
    2. how recent it is, in blocks of RECENCY_BLOCK_HOURS (newer first).
       Without blocks, two stories would almost never be equally recent,
       so step 3 would never get a say;
    3. how well it matches your keywords (keyword_score, higher first);
    4. if still equal: the exact time, newest first.
    now must be a date with a time zone, e.g. datetime.now(timezone.utc).
    """
    oldest = datetime.min.replace(tzinfo=timezone.utc)

    def importance(story):
        date = story.get("latest") or story.get("date") or oldest
        hours_ago = max(0, (now - date).total_seconds() / 3600)
        block = int(hours_ago // RECENCY_BLOCK_HOURS)  # 0 = newest block
        # sorted() puts small numbers first, so we use minus signs for
        # "bigger is better" values.
        return (-story.get("source_count", 1),
                block,
                -story.get("keyword_score", 0),
                -date.timestamp() if date != oldest else 0)

    return sorted(stories, key=importance)


# ---------------------------------------------------------------------------
# AI SUMMARIES: THIS IS WHERE THE CLAUDE API WILL GO
# ---------------------------------------------------------------------------
def summarize(article):
    """Return the short text shown under each article on the page.

    For now, this just returns the feed's own description.

    TODO: Claude API summaries go here.
    In a later step, this function will send the article's title and
    description to the Claude API and return a short AI-written summary
    instead. Nothing else in the program needs to change: whatever this
    function returns is what appears on the page.
    """
    return article["description"]


# ---------------------------------------------------------------------------
# THE WEB PAGE
# ---------------------------------------------------------------------------

# Your name, for the greeting at the top of the page.
YOUR_NAME = "Arnav"

# Background colors for cards without a picture: orange and blue mixes,
# like the portfolio. A topic always gets the same one, so all "AI"
# placeholders match each other.
PLACEHOLDER_GRADIENTS = [
    ("#ff6a3d", "#ff9a6b"),  # orange -> light orange
    ("#3d6bff", "#7b9bff"),  # blue -> light blue
    ("#16181c", "#3d6bff"),  # near-black -> blue
    ("#ff6a3d", "#3d6bff"),  # orange -> blue
    ("#2a3f9e", "#3d6bff"),  # deep blue -> blue
    ("#e8481b", "#16181c"),  # deep orange -> near-black
]

# How many stories go in the "Top stories" grid (after the big Top
# story), and how many headlines the "Latest" sidebar lists.
TOP_STORIES_COUNT = 6
LATEST_COUNT = 10

# The look of the page (CSS), kept in one place so it's easy to tweak.
# light-dark(LIGHT, DARK) picks a color for light or dark mode.
PAGE_STYLE = """
  /* ---------- Colors and fonts (same as the portfolio) ---------- */
  :root {
    color-scheme: light dark;
    --bg:     light-dark(#f2f1ed, #121418);  /* page background */
    --panel:  light-dark(#ffffff, #1b1e24);  /* cards */
    --line:   light-dark(#dedcd5, #2a2e36);  /* thin lines */
    --ink:    light-dark(#16181c, #f1f0ec);  /* main text */
    --muted:  light-dark(#6c6f76, #8d919a);  /* gray text */
    --ghost:  light-dark(#c9c7c0, #3a3e47);  /* pale gray for big titles */
    --orange: #ff6a3d;                       /* accent 1 */
    --blue:   #3d6bff;                       /* accent 2 */
    --blue-text: light-dark(#2f56d9, #8ea8ff);  /* blue that's readable as text */
    --dark:   #16181c;                       /* always-dark text on orange */
    --display: "Archivo", "Arial Black", Arial, sans-serif;  /* headlines */
    --body: "Inter", Arial, Helvetica, sans-serif;           /* normal text */
  }
  /* The light/dark switch sets data-theme on the page. */
  :root[data-theme="light"] { color-scheme: light; }
  :root[data-theme="dark"]  { color-scheme: dark; }

  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--body);
    font-size: 16px;
    line-height: 1.55;
    overflow-wrap: break-word;
  }
  a { color: inherit; }
  :focus-visible { outline: 2px solid var(--orange); outline-offset: 3px; }
  .wrap { max-width: 1240px; margin: 0 auto; padding: 0 24px; }

  /* ---------- Top of the page: brand, greeting, daily briefing ---------- */
  .masthead { padding: 24px 0 28px; }
  .topbar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 16px; margin-bottom: 32px;
  }
  .brand {
    display: flex; align-items: center; gap: 10px; margin: 0;
    font-family: var(--display); font-weight: 900; font-stretch: 120%;
    text-transform: uppercase; letter-spacing: 0.02em; font-size: 15px;
  }
  .brand::before {  /* small orange-to-blue square */
    content: ""; width: 12px; height: 12px; border-radius: 3px;
    background: linear-gradient(135deg, var(--orange), var(--blue));
  }
  .theme-toggle {
    width: 44px; height: 44px; border-radius: 50%; cursor: pointer;
    border: 1px solid var(--line); background: var(--panel); color: var(--ink);
    display: grid; place-items: center;
  }
  .theme-toggle svg { width: 20px; height: 20px; }
  /* Show the sun in dark mode (click for light) and the moon in light mode. */
  :root[data-theme="dark"] .moon, :root[data-theme="light"] .sun { display: none; }

  .greeting {
    font-family: var(--display); font-weight: 900; font-stretch: 122%;
    text-transform: uppercase; line-height: 0.9; letter-spacing: -0.02em;
    font-size: clamp(36px, 7vw, 88px); margin: 0;
  }
  .greeting .ghost { display: block; color: var(--ghost); }  /* the pale second line */

  .briefing {
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px;
    margin: 22px 0 0; color: var(--muted); font-size: 15px;
  }
  .briefing strong { color: var(--ink); }
  .briefing .live {  /* a small orange "live" dot */
    width: 9px; height: 9px; border-radius: 50%; background: var(--orange);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--orange) 22%, transparent);
  }
  .briefing .sep { color: var(--ghost); }

  /* ---------- Search and topic filters (stay at the top when scrolling) ---------- */
  .toolbar {
    position: sticky; top: 0; z-index: 20;
    background: color-mix(in srgb, var(--bg) 88%, transparent);
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
    border-top: 1px solid var(--line); border-bottom: 1px solid var(--line);
  }
  .toolbar .wrap { display: flex; align-items: center; gap: 12px; padding-top: 12px; padding-bottom: 12px; }
  .search {
    flex: 0 1 320px; min-width: 0; min-height: 44px; padding: 0 18px;
    font: inherit; font-size: 16px;  /* 16px stops phones from zooming in */
    color: var(--ink); background: var(--panel);
    border: 1px solid var(--line); border-radius: 999px;
  }
  .filters {
    display: flex; gap: 8px; flex: 1; min-width: 0;
    overflow-x: auto; scrollbar-width: none;  /* swipe sideways on phones */
  }
  .filters::-webkit-scrollbar { display: none; }
  .filter {
    flex-shrink: 0; display: inline-flex; align-items: center; gap: 8px;
    min-height: 44px; padding: 0 16px; cursor: pointer;
    font: inherit; font-size: 14px; font-weight: 600;
    color: var(--ink); background: var(--panel);
    border: 1px solid var(--line); border-radius: 999px;
  }
  .filter .count { color: var(--muted); font-weight: 500; font-size: 13px; }
  .filter[aria-pressed="true"] { background: var(--ink); color: var(--bg); border-color: var(--ink); }
  .filter[aria-pressed="true"] .count { color: inherit; opacity: 0.7; }

  .notice {
    margin: 16px 0 0; padding: 12px 16px; border-radius: 14px; font-size: 14px;
    background: color-mix(in srgb, var(--orange) 12%, var(--panel));
    border: 1px solid color-mix(in srgb, var(--orange) 40%, var(--line));
  }

  /* ---------- Page layout: stories on the left, "Latest" on the right ---------- */
  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 320px;
    column-gap: 48px;
    padding-top: 32px; padding-bottom: 64px;
  }
  .lead     { grid-column: 1; grid-row: 1; }
  .sections { grid-column: 1; grid-row: 2; }
  .latest   {
    grid-column: 2; grid-row: 1 / span 2;
    align-self: start; position: sticky; top: 88px;  /* stays in view while scrolling */
  }

  /* ---------- Section titles ---------- */
  .section { margin-top: 56px; }
  .section-head {
    display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
    padding-bottom: 10px; margin-bottom: 4px; border-bottom: 2px solid var(--ink);
  }
  .section-title {
    margin: 0; font-family: var(--display); font-weight: 900; font-stretch: 122%;
    text-transform: uppercase; letter-spacing: -0.01em; line-height: 0.95;
    font-size: clamp(24px, 3.4vw, 36px);
  }
  .section-title .ghost { color: var(--ghost); }
  .section-count { color: var(--muted); font-size: 14px; font-weight: 600; white-space: nowrap; }

  /* ---------- Parts every story uses ---------- */
  .story { position: relative; }
  .story-link { text-decoration: none; }
  /* The headline link is stretched over the whole card, so clicking
     anywhere on the card opens the story. */
  .story-link::after { content: ""; position: absolute; inset: 0; z-index: 1; }
  .story-link:focus-visible { outline: none; }
  .story:has(.story-link:focus-visible) { outline: 2px solid var(--orange); outline-offset: 3px; }

  .kicker-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .kicker {
    font-size: 12px; font-weight: 700; letter-spacing: 0.12em;
    text-transform: uppercase; color: var(--orange);
  }
  .badge {  /* "Covered by 3 sources" */
    display: inline-block; font-size: 12px; font-weight: 700; line-height: 1.4;
    padding: 3px 10px; border-radius: 999px; background: var(--orange); color: var(--dark);
  }
  .summary {  /* the short text, cut off after a few lines */
    margin: 0; color: var(--muted);
    display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden;
  }
  /* Source, time and reading time, spaced apart (they wrap neatly on phones) */
  .meta { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 14px; color: var(--muted); font-size: 13px; }
  .meta > span { white-space: nowrap; }
  .meta .source { color: var(--ink); font-weight: 700; }
  .also { margin: 0; font-size: 13px; color: var(--muted); }
  .also a {  /* above the stretched link, so these stay clickable */
    position: relative; z-index: 2;
    color: var(--blue-text); font-weight: 600; text-decoration: none;
  }
  .also a:hover { text-decoration: underline; }
  .byline { margin: 0; font-size: 14px; color: var(--muted); }

  /* Picture area: a picture if we have one, otherwise a colored gradient
     with a faint grid and the topic name. */
  .thumb {
    position: relative; overflow: hidden; aspect-ratio: 16 / 10;
    background-image:
      linear-gradient(rgba(255, 255, 255, 0.12) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255, 255, 255, 0.12) 1px, transparent 1px),
      linear-gradient(135deg, var(--g1), var(--g2));
    background-size: 26px 26px, 26px 26px, auto;
  }
  .thumb img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .thumb .label {
    position: absolute; left: 16px; bottom: 12px; color: #fff;
    font-family: var(--display); font-weight: 900; font-stretch: 120%;
    text-transform: uppercase; font-size: 20px;
  }

  /* ---------- The big Top story ---------- */
  .top-story {
    display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 28px; overflow: hidden;
  }
  .top-story .thumb { aspect-ratio: auto; min-height: 340px; }
  .top-story .body { display: flex; flex-direction: column; gap: 14px; padding: 28px; }
  .top-story h2 {
    margin: 0; font-family: var(--display); font-weight: 900; font-stretch: 112%;
    font-size: clamp(24px, 2.4vw, 32px); line-height: 1.08; letter-spacing: -0.01em;
  }
  .top-story .meta { margin-top: auto; }

  /* ---------- Top stories: a grid of picture cards ---------- */
  .grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
    gap: 20px; margin-top: 20px;
  }
  .card {
    display: flex; flex-direction: column; overflow: hidden;
    background: var(--panel); border: 1px solid var(--line); border-radius: 22px;
    transition: transform 0.2s, border-color 0.2s;
  }
  .card:hover { transform: translateY(-3px); border-color: var(--ink); }
  .card .body { display: flex; flex-direction: column; gap: 8px; flex: 1; padding: 18px 18px 20px; }
  .card h3 {
    margin: 0; font-family: var(--display); font-weight: 800; font-stretch: 108%;
    font-size: 19px; line-height: 1.2;
  }
  .card .summary { -webkit-line-clamp: 2; font-size: 14px; }
  .card .meta { margin-top: auto; }

  /* ---------- Topic sections: compact rows without pictures ---------- */
  .row { display: flex; flex-direction: column; gap: 6px; padding: 18px 0; border-bottom: 1px solid var(--line); }
  .row h3 { margin: 0; font-size: 17px; font-weight: 700; line-height: 1.35; }
  .row:hover h3 { text-decoration: underline; text-decoration-thickness: 2px; text-underline-offset: 3px; }
  .row .summary { -webkit-line-clamp: 2; font-size: 14px; }

  /* ---------- "Latest" sidebar ---------- */
  .latest {
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 22px; padding: 20px 20px 8px;
  }
  .latest h2 {
    display: flex; align-items: center; gap: 10px; margin: 0 0 6px;
    font-family: var(--display); font-weight: 900; font-stretch: 122%;
    text-transform: uppercase; font-size: 22px;
  }
  .latest h2::before {  /* a small blue dot */
    content: ""; width: 9px; height: 9px; border-radius: 50%; background: var(--blue);
  }
  .latest ol { list-style: none; margin: 0; padding: 0; }
  .latest li { padding: 12px 0; border-top: 1px solid var(--line); }
  .latest li:first-child { border-top: 0; }
  .latest .when {
    display: block; font-size: 12px; font-weight: 700;
    letter-spacing: 0.04em; text-transform: uppercase; color: var(--blue-text);
  }
  .latest .story-link { font-weight: 600; font-size: 15px; line-height: 1.35; }
  .latest .story-link:hover { text-decoration: underline; }
  .latest .src { display: block; font-size: 12px; color: var(--muted); margin-top: 2px; }

  /* ---------- Messages and footer ---------- */
  .empty { color: var(--muted); text-align: center; padding: 56px 0; }
  .no-match .filter { margin-left: 10px; }
  footer {
    border-top: 1px solid var(--line); color: var(--muted); font-size: 14px;
    padding: 24px 0 40px;
  }

  /* ---------- Tablets and phones (narrower than 960px): one column ---------- */
  @media (max-width: 960px) {
    .layout { grid-template-columns: minmax(0, 1fr); }
    .lead, .sections, .latest { grid-column: 1; grid-row: auto; }
    .latest { position: static; margin-top: 40px; }   /* sits below the Top stories */
    .top-story { grid-template-columns: minmax(0, 1fr); }
    .top-story .thumb { aspect-ratio: 16 / 9; min-height: 0; }
  }

  /* ---------- Phones (narrower than 600px) ---------- */
  @media (max-width: 600px) {
    .wrap { padding: 0 16px; }
    .topbar { margin-bottom: 24px; }
    .toolbar .wrap { flex-direction: column; align-items: stretch; gap: 10px; }
    .search { flex: none; width: 100%; }
    .layout { padding-top: 24px; }
    .top-story .body { padding: 20px; }
    .section { margin-top: 44px; }
    .card:hover { transform: none; }
  }

  /* Someone turned on "Reduce motion": no movement. */
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; }
  }
"""


# ---------------------------------------------------------------------------
# JAVASCRIPT: the small program that runs inside your browser
# ---------------------------------------------------------------------------
# Python builds the page once, when you run digest.py. JavaScript runs
# every time you OPEN the page, so it handles everything interactive.
# It's plain JavaScript written by hand: nothing to download or install.

# Runs first, before the page is drawn: uses your saved light/dark choice,
# or your computer's setting if you never chose (no flash of wrong colors).
THEME_SCRIPT = """
  var saved = null;
  try { saved = localStorage.getItem("digest-theme"); } catch (e) {}  // storage can be blocked
  var systemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = saved || (systemDark ? "dark" : "light");
"""

PAGE_SCRIPT = """
(function () {
  var root = document.documentElement;

  // ---- 1. Greeting for the time of day, using your clock right now ----
  var hour = new Date().getHours();
  var word = document.getElementById("greeting-word");
  if (word) {
    word.textContent = hour >= 5 && hour < 12 ? "Good morning"
                     : hour >= 12 && hour < 18 ? "Good afternoon"
                     : "Good evening";
  }

  // ---- 2. "2 hours ago" times, refreshed every minute ----
  function timeAgo(date) {
    var minutes = Math.floor((Date.now() - date) / 60000);
    if (minutes < 1) return "just now";
    if (minutes < 60) return minutes + (minutes === 1 ? " minute ago" : " minutes ago");
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + (hours === 1 ? " hour ago" : " hours ago");
    var days = Math.floor(hours / 24);
    if (days === 1) return "yesterday";
    if (days < 7) return days + " days ago";
    return date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  }
  function updateTimes() {
    document.querySelectorAll("time[datetime]").forEach(function (el) {
      el.textContent = timeAgo(new Date(el.getAttribute("datetime")));
    });
  }
  updateTimes();
  setInterval(updateTimes, 60000);

  // ---- 3. Dark/light switch, remembered for next time ----
  var toggle = document.getElementById("theme-toggle");
  function labelToggle() {
    var dark = root.dataset.theme === "dark";
    toggle.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
    toggle.title = toggle.getAttribute("aria-label");
  }
  if (toggle) {
    labelToggle();
    toggle.addEventListener("click", function () {
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
      try { localStorage.setItem("digest-theme", root.dataset.theme); } catch (e) {}
      labelToggle();
    });
  }

  // ---- 4. Topic filters and search box ----
  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-card]"));
  var sections = Array.prototype.slice.call(document.querySelectorAll("[data-section]"));
  var buttons = Array.prototype.slice.call(document.querySelectorAll(".filter[data-topic]"));
  var search = document.getElementById("search");
  var noMatch = document.getElementById("no-match");
  if (!search) return;  // nothing to filter on an empty page
  var activeTopic = "";  // "" means "All"

  function applyFilters() {
    // Every word you type must appear somewhere in the story's text.
    var words = search.value.toLowerCase().split(/\\s+/).filter(Boolean);
    var shown = 0;
    cards.forEach(function (card) {
      var fitsTopic = !activeTopic || card.dataset.topics.split("|").indexOf(activeTopic) !== -1;
      var text = card.dataset.text;
      var fitsSearch = words.every(function (w) { return text.indexOf(w) !== -1; });
      card.hidden = !(fitsTopic && fitsSearch);
      if (!card.hidden) shown++;
    });
    // Hide a whole section when none of its stories are showing.
    sections.forEach(function (section) {
      section.hidden = !section.querySelector("[data-card]:not([hidden])");
    });
    noMatch.hidden = shown > 0;
  }

  function choose(topic) {
    activeTopic = topic;
    buttons.forEach(function (b) {
      b.setAttribute("aria-pressed", b.dataset.topic === topic ? "true" : "false");
    });
    applyFilters();
  }

  buttons.forEach(function (b) {
    b.addEventListener("click", function () {
      // Clicking the active topic again goes back to "All".
      choose(b.dataset.topic === activeTopic ? "" : b.dataset.topic);
    });
  });
  search.addEventListener("input", applyFilters);
  search.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { search.value = ""; applyFilters(); }
  });
  // Press "/" anywhere to jump to the search box.
  document.addEventListener("keydown", function (e) {
    if (e.key === "/" && document.activeElement !== search) {
      e.preventDefault();
      search.focus();
    }
  });
  document.getElementById("clear-filters").addEventListener("click", function () {
    search.value = "";
    choose("");
  });
})();
"""

# The sun and moon pictures for the dark/light switch (simple drawings
# written as SVG, a format for pictures made of lines and circles).
SUN_ICON = (
    '<svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" aria-hidden="true">'
    '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4'
    'M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>'
)
MOON_ICON = (
    '<svg class="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'
)


def safe(text):
    """Make text safe to put inside the page.

    Characters like < and & have special meaning in HTML, so a title
    such as "Use <div> tags" could break the page. escape() swaps them
    for safe codes (&lt; and &amp;) that still display correctly.
    """
    return html.escape(text or "")


def plural(count, word):
    """Return the number with the right form of the word.

    plural(1, "article") gives "1 article"
    plural(5, "article") gives "5 articles"
    """
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def time_ago(date, now):
    """Turn a date into friendly text like "2 hours ago"."""
    if date is None:
        return ""
    seconds = (now - date).total_seconds()
    if seconds < 60:
        return "just now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{plural(minutes, 'minute')} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{plural(hours, 'hour')} ago"
    days = hours // 24
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{days} days ago"
    local = date.astimezone()
    return f"{local.day} {local:%b}"  # older than a week: "18 Nov"


def greeting(hour):
    """Pick a greeting for the time of day (hour is 0-23)."""
    if 5 <= hour < 12:
        return "Good morning"
    if 12 <= hour < 18:
        return "Good afternoon"
    return "Good evening"


def gradient_for(label):
    """Pick a placeholder gradient for a label, always the same one."""
    number = sum(ord(letter) for letter in label)  # turn the text into a number
    return PLACEHOLDER_GRADIENTS[number % len(PLACEHOLDER_GRADIENTS)]


def sort_newest(articles):
    """Return the articles sorted newest first (no date = last)."""
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(articles, key=lambda a: a["date"] or oldest, reverse=True)


# ---- Small pieces of HTML that every kind of story card uses ----

def story_labels(article):
    """Hidden labels ("data-..." attributes) that the topic filters and
    the search box read. data-text is everything the search looks in."""
    also = " ".join(copy["source"] for copy in article.get("also_reported_by", []))
    search_text = " ".join([article["title"], article.get("description", ""),
                            article["source"], article.get("author", ""),
                            " ".join(article.get("topics", [])), also]).lower()
    return (f'data-card data-topics="{safe("|".join(article.get("topics", [])))}" '
            f'data-text="{safe(search_text)}"')


def story_link(article):
    """The headline as a link that opens the story in a new tab."""
    return (f'<a class="story-link" href="{safe(web_link(article["link"]) or "#")}" '
            f'target="_blank" rel="noopener noreferrer">'
            f'{safe(article["title"]) or "(no title)"}</a>')


def coverage_badge(article):
    """'Covered by 3 sources', only for stories from 2 or more websites."""
    count = article.get("source_count", 1)
    return f'<span class="badge">Covered by {count} sources</span>' if count > 1 else ""


def also_reported(article):
    """'Also reported by: The Guardian, CNBC', each name linking to that
    website's version of the story."""
    copies = article.get("also_reported_by", [])
    if not copies:
        return ""
    links = ", ".join(
        f'<a href="{safe(web_link(c["link"]) or "#")}" target="_blank" '
        f'rel="noopener noreferrer">{safe(c["source"])}</a>'
        for c in copies)
    return f'<p class="also">Also reported by: {links}</p>'


def meta_line(article, now):
    """Source name, "2 hours ago" and reading time, e.g.
    "BBC Technology · 2 hours ago · 4 min read"."""
    parts = [f'<span class="source">{safe(article["source"])}</span>']
    when = time_ago(article["date"], now)
    if when:
        parts.append(f'<span><time datetime="{article["date"].isoformat()}">{when}</time></span>')
    if article.get("minutes"):
        parts.append(f'<span>{article["minutes"]} min read</span>')
    return f'<div class="meta">{"".join(parts)}</div>'


def picture(article, top=False):
    """The picture area: the story's picture over a colored placeholder.
    If the picture is missing or fails to load, the placeholder shows."""
    label = article.get("main_topic") or article["source"]
    start, end = gradient_for(label)
    image = ""
    if article.get("image"):
        # loading="lazy": only download the picture when you scroll near it.
        # onerror: if the picture fails, remove it so the placeholder shows.
        image = (f'<img src="{safe(article["image"])}" alt="" '
                 f'loading="{"eager" if top else "lazy"}" decoding="async" '
                 'referrerpolicy="no-referrer" onerror="this.remove()">')
    return (f'<div class="thumb" style="--g1:{start};--g2:{end}">'
            f'<span class="label" aria-hidden="true">{safe(label)}</span>{image}</div>')


# ---- The three kinds of story card ----

def top_story_card(article, now):
    """The one big story at the top of the page."""
    byline = (f'<p class="byline">By {safe(article["author"])}</p>'
              if article.get("author") else "")
    return (
        f'<article class="story top-story" {story_labels(article)}>'
        + picture(article, top=True)
        + '<div class="body">'
        + f'<div class="kicker-row"><span class="kicker">Top story</span>{coverage_badge(article)}</div>'
        + f"<h2>{story_link(article)}</h2>"
        + f'<p class="summary">{safe(summarize(article))}</p>'
        + byline
        + also_reported(article)
        + meta_line(article, now)
        + "</div></article>"
    )


def story_card(article, now):
    """A picture card for the "Top stories" grid."""
    badge = coverage_badge(article)
    return (
        f'<article class="story card" {story_labels(article)}>'
        + picture(article)
        + '<div class="body">'
        + (f'<div class="kicker-row">{badge}</div>' if badge else "")
        + f"<h3>{story_link(article)}</h3>"
        + f'<p class="summary">{safe(summarize(article))}</p>'
        + also_reported(article)
        + meta_line(article, now)
        + "</div></article>"
    )


def story_row(article, now):
    """A compact row (no picture) for the topic sections."""
    badge = coverage_badge(article)
    return (
        f'<article class="story row" {story_labels(article)}>'
        + (f'<div class="kicker-row">{badge}</div>' if badge else "")
        + f"<h3>{story_link(article)}</h3>"
        + f'<p class="summary">{safe(summarize(article))}</p>'
        + also_reported(article)
        + meta_line(article, now)
        + "</article>"
    )


def latest_list(articles, now):
    """The "Latest" sidebar: the newest headlines, with "2 hours ago"."""
    items = []
    for a in sort_newest(articles)[:LATEST_COUNT]:
        when = time_ago(a["date"], now)
        time_tag = (f'<time datetime="{a["date"].isoformat()}">{when}</time>'
                    if a["date"] else "")
        items.append(
            f'<li class="story" {story_labels(a)}>'
            f'<span class="when">{time_tag}</span>'
            f"{story_link(a)}"
            f'<span class="src">{safe(a["source"])}</span></li>')
    return ('<aside class="latest" data-section aria-labelledby="latest-title">'
            '<h2 id="latest-title">Latest</h2>'
            f'<ol>{"".join(items)}</ol></aside>')


def section(title, ghost, articles, card, now, anchor):
    """A titled section of stories. title is shown in ink, ghost in pale
    gray (like the portfolio), card is the function that draws each story."""
    ghost_html = f' <span class="ghost">{safe(ghost)}</span>' if ghost else ""
    count = "story" if len(articles) == 1 else "stories"
    return (f'<section class="section" id="{anchor}" data-section aria-labelledby="{anchor}-title">'
            '<div class="section-head">'
            f'<h2 class="section-title" id="{anchor}-title">{safe(title)}{ghost_html}</h2>'
            f'<span class="section-count">{len(articles)} {count}</span></div>'
            + "".join(card(a, now) for a in articles)
            + "</section>")


def filter_buttons(articles, topic_order):
    """Build the "All" button and one button per topic that has stories."""
    def button(topic, text, count, pressed=False):
        return (f'<button class="filter" type="button" data-topic="{safe(topic)}" '
                f'aria-pressed="{"true" if pressed else "false"}">'
                f'{safe(text)}<span class="count">{count}</span></button>')

    topic_counts = {}
    for a in articles:
        for t in a.get("topics", []):
            topic_counts[t] = topic_counts.get(t, 0) + 1
    parts = [button("", "All", len(articles), pressed=True)]
    parts += [button(t, t, topic_counts[t]) for t in topic_order if t in topic_counts]
    return "".join(parts)


def build_html(articles, now, failed_sites, sources_checked, new_count,
               show_all=False, topic_order=()):
    """Build the whole digest page and return it as one long string.

    articles: the stories to show, MOST IMPORTANT FIRST (see rank_stories).
    now: the current local time (for the greeting and "2 hours ago").
    sources_checked: how many feeds were checked. new_count: how many of
    the stories are brand new. show_all: True when run with --all.
    topic_order: topic names in keywords.txt order (sections and buttons).

    Layout: the most important story is the big Top story, the next
    TOP_STORIES_COUNT are "Top stories", and every other story appears
    once, in its main topic's section. "Latest" lists the newest.
    """
    total = len(articles)
    date_text = f"{now:%A}, {now.day} {now:%B %Y}"  # Tuesday, 1 December 2026
    multi = sum(1 for a in articles if a.get("source_count", 1) > 1)

    # The daily briefing line under the greeting.
    word = "story" if total == 1 else "stories"  # plural() would say "storys"
    briefing = [f'<span class="live" aria-hidden="true"></span><span>{safe(date_text)}</span>',
                f"<span><strong>{total}</strong> {word}</span>"]
    if total:
        briefing.append(f"<span><strong>{multi}</strong> covered by multiple sources</span>")
        if 0 < new_count < total:
            briefing.append(f"<span><strong>{new_count}</strong> new since your last visit</span>")
    briefing_html = '<span class="sep" aria-hidden="true">/</span>'.join(briefing)

    notices = []
    if show_all:
        notices.append('<div class="notice">Test view (--all): showing every story '
                       "that matches your keywords, including ones you've already seen.</div>")
    if failed_sites:
        notices.append('<div class="notice">Could not load: '
                       + safe(", ".join(failed_sites))
                       + ". See the command window for details.</div>")

    toolbar = ""
    if total == 0:
        body = (f'<p class="empty">No new stories right now '
                f"({plural(sources_checked, 'source')} checked). Check back later!</p>")
    else:
        toolbar = (
            '<div class="toolbar"><div class="wrap">'
            '<input id="search" class="search" type="search" '
            'placeholder="Search stories  ( / )" aria-label="Search stories" autocomplete="off">'
            f'<div class="filters" role="group" aria-label="Topics">{filter_buttons(articles, topic_order)}</div>'
            "</div></div>")

        top, top_stories, rest = articles[0], articles[1:1 + TOP_STORIES_COUNT], articles[1 + TOP_STORIES_COUNT:]
        lead = [f'<section data-section aria-label="Top story">{top_story_card(top, now)}</section>']
        if top_stories:
            lead.append(
                '<section class="section" id="top-stories" data-section aria-labelledby="top-stories-title">'
                '<div class="section-head"><h2 class="section-title" id="top-stories-title">'
                'Top <span class="ghost">stories</span></h2>'
                f'<span class="section-count">Ranked by coverage</span></div>'
                f'<div class="grid">{"".join(story_card(a, now) for a in top_stories)}</div></section>')

        # Every remaining story goes in exactly one section: its main topic.
        topic_sections = []
        for topic in topic_order:
            in_topic = [a for a in rest if a.get("main_topic") == topic]
            if in_topic:
                anchor = "topic-" + re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
                topic_sections.append(section(topic, "", in_topic, story_row, now, anchor))
        others = [a for a in rest if a.get("main_topic") not in topic_order]
        if others:
            topic_sections.append(section("More", "stories", others, story_row, now, "more-stories"))

        body = (
            '<div class="wrap layout">'
            f'<div class="lead">{"".join(lead)}'
            '<p id="no-match" class="empty no-match" hidden>No stories match.'
            '<button id="clear-filters" class="filter" type="button">Show everything</button></p>'
            "</div>"
            + latest_list(articles, now)
            + f'<div class="sections">{"".join(topic_sections)}</div>'
            + "</div>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Information Digest – {safe(date_text)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,300..900&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<script>{THEME_SCRIPT}</script>
<style>{PAGE_STYLE}</style>
</head>
<body>
<header class="masthead">
  <div class="wrap">
    <div class="topbar">
      <p class="brand">Information Digest</p>
      <button id="theme-toggle" class="theme-toggle" type="button"
              aria-label="Switch light or dark mode">{SUN_ICON}{MOON_ICON}</button>
    </div>
    <h1 class="greeting"><span id="greeting-word">{greeting(now.hour)}</span>,<span class="ghost">{safe(YOUR_NAME)}</span></h1>
    <p class="briefing">{briefing_html}</p>
  </div>
</header>
{toolbar}
<div class="wrap" id="notices">{"".join(notices)}</div>
{body}
<footer><div class="wrap">Generated at {now:%H:%M} by digest.py from {plural(sources_checked, 'source')}</div></footer>
<script>{PAGE_SCRIPT}</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# THE PUBLIC PAGE: a simple version you can share with other people
# ---------------------------------------------------------------------------
# The same ranking as your page: headline, source, time, how many websites
# covered it, and a link to the original article. No pictures, summaries,
# your name, scripts, or anything loaded from other sites (so it uses
# fonts already on the visitor's computer, not Google Fonts).

PUBLIC_STYLE = """
  :root {
    color-scheme: light dark;  /* follows the visitor's light/dark setting */
    --bg:     light-dark(#f2f1ed, #121418);
    --panel:  light-dark(#ffffff, #1b1e24);
    --line:   light-dark(#dedcd5, #2a2e36);
    --ink:    light-dark(#16181c, #f1f0ec);
    --muted:  light-dark(#6c6f76, #8d919a);
    --ghost:  light-dark(#c9c7c0, #3a3e47);
    --orange: #ff6a3d;
    --blue-text: light-dark(#2f56d9, #8ea8ff);
    --dark: #16181c;
    /* Fonts already on most computers that look like Archivo and Inter */
    --display: "Arial Black", "Segoe UI Black", "Helvetica Neue", Arial, sans-serif;
    --body: "Segoe UI", system-ui, -apple-system, Roboto, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--ink);
    font-family: var(--body); line-height: 1.5; overflow-wrap: break-word;
  }
  .wrap { max-width: 780px; margin: 0 auto; padding: 0 16px; }
  header { padding: 40px 0 24px; border-bottom: 2px solid var(--ink); }
  .brand {
    display: flex; align-items: center; gap: 10px; margin: 0 0 20px;
    font-family: var(--display); font-weight: 900; font-size: 13px;
    letter-spacing: 0.06em; text-transform: uppercase;
  }
  .brand::before {
    content: ""; width: 11px; height: 11px; border-radius: 3px;
    background: linear-gradient(135deg, #ff6a3d, #3d6bff);
  }
  h1 {
    margin: 0; font-family: var(--display); font-weight: 900; text-transform: uppercase;
    font-size: clamp(32px, 8vw, 56px); line-height: 0.95; letter-spacing: -0.02em;
  }
  h1 .ghost { display: block; color: var(--ghost); }
  .updated { color: var(--muted); margin: 16px 0 0; }
  .updated strong { color: var(--ink); }
  main { padding: 8px 0 48px; }
  ol { list-style: none; margin: 0; padding: 0; counter-reset: rank; }
  li {
    counter-increment: rank;  /* numbers each story: 1, 2, 3... */
    display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 0 8px;
    padding: 16px 0; border-bottom: 1px solid var(--line);
  }
  li::before {
    content: counter(rank);
    font-family: var(--display); font-weight: 900; font-size: 22px; line-height: 1.2;
    color: var(--ghost);
  }
  li a { color: inherit; text-decoration: none; }
  .headline { display: block; font-size: 18px; font-weight: 700; line-height: 1.3; }
  li a:hover .headline { text-decoration: underline; text-decoration-thickness: 2px; text-underline-offset: 3px; }
  a:focus-visible { outline: 2px solid var(--orange); outline-offset: 3px; }
  .meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px; margin-top: 6px; color: var(--muted); font-size: 14px; }
  .meta span { white-space: nowrap; }
  .source { color: var(--ink); font-weight: 700; }
  .badge {
    font-size: 12px; font-weight: 700; padding: 2px 10px; border-radius: 999px;
    background: var(--orange); color: var(--dark);
  }
  .empty { color: var(--muted); text-align: center; padding: 56px 0; }
  footer { color: var(--muted); font-size: 13px; border-top: 1px solid var(--line); padding: 20px 0 32px; }
"""


def utc_offset(now):
    """Return the time zone as text like "UTC-05:00"."""
    offset = now.strftime("%z")  # e.g. "-0500"
    return f"UTC{offset[:3]}:{offset[3:]}" if offset else "local time"


def build_public_html(articles, now):
    """Build the shareable page: one list of headlines, MOST IMPORTANT
    FIRST (pass the stories already sorted by rank_stories)."""
    date_text = f"{now:%A}, {now.day} {now:%B %Y}"
    sources = sorted({a["source"] for a in articles})
    multi = sum(1 for a in articles if a.get("source_count", 1) > 1)
    word = "headline" if len(articles) == 1 else "headlines"

    items = []
    for article in articles:
        meta = [f'<span class="source">{safe(article["source"])}</span>']
        if article["date"]:
            local = article["date"].astimezone()
            # Today: just the time ("09:15"). Other days: add the day ("Mon 21:40").
            when = f"{local:%H:%M}" if local.date() == now.date() else f"{local:%a %H:%M}"
            meta.append(f"<span>{when}</span>")
        count = article.get("source_count", 1)
        if count > 1:
            meta.append(f'<span class="badge">Covered by {count} sources</span>')
        items.append(
            f'<li><div><a href="{safe(web_link(article["link"]) or "#")}" '
            'target="_blank" rel="noopener noreferrer">'
            f'<span class="headline">{safe(article["title"]) or "(no title)"}</span></a>'
            f'<div class="meta">{"".join(meta)}</div></div></li>')
    body = (f'<ol>{"".join(items)}</ol>' if items
            else '<p class="empty">No headlines right now. Check back later.</p>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Tech &amp; AI Headlines – {safe(date_text)}</title>
<style>{PUBLIC_STYLE}</style>
</head>
<body>
<header>
  <div class="wrap">
    <p class="brand">Information Digest</p>
    <h1>Tech &amp; AI<span class="ghost">headlines</span></h1>
    <p class="updated">Updated {safe(date_text)} at {now:%H:%M} &middot;
      <strong>{len(articles)}</strong> {word} from {plural(len(sources), 'source')} &middot;
      <strong>{multi}</strong> covered by multiple sources. Most important first.</p>
  </div>
</header>
<main class="wrap">
{body}
</main>
<footer>
  <div class="wrap">Headlines link to the original articles, which belong to their
  publishers ({safe(", ".join(sources)) or "none today"}). Times are in {utc_offset(now)}.</div>
</footer>
</body>
</html>
"""


def explain_error(error):
    """Turn a Python error into a short message a person can understand.

    Order matters: HTTPError is a special kind of URLError, so it
    must be checked first.
    """
    if isinstance(error, urllib.error.HTTPError):
        return f"the website replied with error {error.code} ({error.reason})"
    if isinstance(error, TimeoutError):
        return f"no answer after {TIMEOUT_SECONDS} seconds (timed out)"
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, socket.gaierror):
            return "website not found (check the address or your internet connection)"
        if isinstance(error.reason, TimeoutError):
            return f"no answer after {TIMEOUT_SECONDS} seconds (timed out)"
        return f"could not connect ({error.reason})"
    if isinstance(error, ET.ParseError):
        return "the page downloaded, but it is not a valid RSS/Atom feed"
    if isinstance(error, ValueError):
        return "the address in sources.txt doesn't look like a valid URL"
    # Anything else we didn't expect: show its name and message.
    return f"unexpected problem: {type(error).__name__}: {error}"


def main(show_all=False):
    """Run the whole digest.

    show_all=True (from "py digest.py --all") ignores seen.json: every
    article that matches your keywords is shown, and seen.json is
    neither read nor changed. Handy for testing.
    """
    if show_all:
        print("[--all] Test mode: ignoring seen.json and showing every "
              "matching article. seen.json will not be changed.\n")

    # Stop early, with a clear message, if the feed list is missing.
    if not SOURCES_FILE.exists():
        print(f"[ERROR] Can't find {SOURCES_FILE.name}. "
              "Create it with one feed URL per line.")
        sys.exit(1)

    sources = load_sources(SOURCES_FILE)
    if not sources:
        print(f"[ERROR] {SOURCES_FILE.name} has no feed URLs in it.")
        sys.exit(1)

    topics = load_topics(KEYWORDS_FILE)

    print(f"Checking {plural(len(sources), 'feed')}...\n")
    all_articles = []
    failed_sites = []

    for name, url in sources:
        # A name for messages: your short name if you gave one,
        # otherwise the website's address, e.g. "techcrunch.com".
        site = name or urllib.parse.urlparse(url).netloc or url
        # try/except: if anything goes wrong with THIS feed, we print
        # a message and move on to the next one instead of crashing.
        try:
            articles = parse_feed(fetch_feed(url), url)
        except Exception as error:
            failed_sites.append(site)
            print(f"[ERROR] {site}: {explain_error(error)}")
            continue  # skip to the next feed

        if not articles:
            print(f"[WARNING] {site}: the feed worked but had no articles")
            continue

        # Use your short name from sources.txt, if you gave one.
        if name:
            for article in articles:
                article["source"] = name

        print(f"[OK]    {articles[0]['source']}: {plural(len(articles), 'article')}")
        all_articles.extend(articles)

    # 1. Skip articles we can't trust: no title, no link, no date, or
    #    older than MAX_AGE_HOURS.
    right_now = datetime.now(timezone.utc)
    usable = [a for a in all_articles if is_usable(a, right_now)]
    skipped = len(all_articles) - len(usable)

    # Group copies of the same story from different websites, so each
    # story appears once (and we know how many websites covered it).
    unique = remove_duplicates(usable)
    duplicates = len(usable) - len(unique)
    multi_source = sum(1 for story in unique if story["source_count"] > 1)

    # 2. Keep only articles about topics in keywords.txt.
    # (Filtered-out articles are NOT added to seen.json, so if you add
    # a keyword later, matching articles can still show up.)
    # Each article gets its topics, e.g. ["AI", "Data"], a keyword score
    # and the one topic section it belongs in.
    for article in unique:
        add_topic_scores(article, topics)
    # No topics in keywords.txt means no filter: keep everything.
    on_topic = [a for a in unique if a["topics"] or not topics]
    filtered_out = len(unique) - len(on_topic)

    # 3. Decide what goes on today's page:
    #    - brand-new articles (never seen before), and
    #    - articles first shown earlier TODAY, so running the script
    #      twice in one day doesn't empty the page.
    #    Articles first shown on an earlier day are hidden.
    # With --all we pretend the memory is empty, so everything is "new".
    seen = {} if show_all else load_seen()
    today = datetime.now().date()  # today's date on your computer
    new_articles, earlier_today, hidden = split_by_seen(on_topic, seen, today)

    # Most important stories first (see rank_stories).
    to_show = rank_stories(new_articles + earlier_today, right_now)

    # 4. Fill in images and reading times, but only for the stories that
    #    get a picture card (the Top story and the Top stories). The topic
    #    sections show no pictures, so we don't download those pages.
    add_page_details(to_show[:1 + TOP_STORIES_COUNT])

    # 5. Build the page and save it as digest.html.
    # .astimezone() adds your time zone, so "2 hours ago" is exact.
    page = build_html(to_show, datetime.now().astimezone(),
                      failed_sites, sources_checked=len(sources),
                      new_count=len(new_articles), show_all=show_all,
                      topic_order=list(topics))
    OUTPUT_FILE.write_text(page, encoding="utf-8")

    # The public page shows every on-topic headline currently in the
    # feeds. Visitors haven't "seen" anything, so seen.json isn't used.
    public_page = build_public_html(rank_stories(on_topic, right_now), datetime.now().astimezone())
    PUBLIC_FILE.write_text(public_page, encoding="utf-8")

    # 6. Only now, after the page is safely written, remember the new
    # articles. If making the page had failed, they'd still count as
    # new next time, so nothing gets lost. (Articles from earlier today
    # keep their original time, so they still disappear tomorrow.)
    # (Skipped with --all, so test runs don't change your memory.)
    if not show_all:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for story in new_articles:
            for key in story_keys(story):  # remember EVERY copy's link
                seen[key] = now
        save_seen(seen)

    print(f"\nDone: {plural(len(sources), 'feed')}, {len(failed_sites)} failed, "
          f"{plural(len(all_articles), 'article')} collected.")
    print(f"      {skipped} skipped (older than {MAX_AGE_HOURS} hours, "
          "or missing a title, link or date).")
    print(f"      {plural(duplicates, 'duplicate')} grouped into the same story "
          f"({multi_source} stories covered by 2+ websites), "
          f"{filtered_out} filtered out (no matching keywords).")
    print(f"      {len(new_articles)} new, "
          f"{len(earlier_today)} from earlier today, "
          f"{hidden} hidden (shown on an earlier day).")
    print(f"      Open {OUTPUT_FILE.name} in your browser to read them.")
    print(f"      Public version ({plural(len(on_topic), 'headline')}): {PUBLIC_FILE.name}")


# This line means: only run main() when you start this file directly
# (py digest.py), not when another file imports it.
if __name__ == "__main__":
    # argparse reads options typed after "py digest.py", like --all.
    # It also makes "py digest.py --help" print a short guide for free.
    parser = argparse.ArgumentParser(
        description="Collect the latest news from your RSS feeds into digest.html."
    )
    parser.add_argument(
        "--all", action="store_true",
        help="testing: ignore seen.json and show every matching article "
             "(seen.json is not changed)",
    )
    options = parser.parse_args()
    main(show_all=options.all)
