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

# Background colors for cards without a picture. A topic always gets
# the same gradient, so all "AI" placeholders match each other.
PLACEHOLDER_GRADIENTS = [
    ("#0f766e", "#1e3a8a"),  # teal -> deep blue
    ("#155e75", "#312e81"),  # cyan -> indigo
    ("#0891b2", "#1e3a8a"),  # sky -> deep blue
    ("#115e59", "#4c1d95"),  # dark teal -> purple
    ("#1d4ed8", "#0f766e"),  # blue -> teal
    ("#0d9488", "#6d28d9"),  # teal -> violet
]

# The look of the page (CSS), kept in one place so it's easy to tweak.
# The colors are named at the top (--bg, --teal, ...) and used below.
PAGE_STYLE = """
  :root {
    --bg: #0b1a33;
    --bg-deep: #081325;
    --surface: #13284a;
    --line: #1f3a63;
    --teal: #14b8a6;
    --teal-light: #5eead4;
    --chip-bg: rgba(20, 184, 166, 0.14);
    --text: #e6edf6;
    --muted: #93a4bd;
    --on-teal: #042f2b;  /* text on a teal button */
    --notice-bg: #2a2210;
    --notice-line: #7c5a1f;
    --notice-text: #f5d48a;
    --shadow: 0 18px 40px rgba(0, 0, 0, 0.45);
    --serif: Georgia, "Times New Roman", serif;
    color-scheme: dark;  /* dark scrollbars and search box */
  }
  /* Light mode: the same names with light colors. The switch in the
     header adds data-theme="light" to the page to turn this on. */
  :root[data-theme="light"] {
    --bg: #f3f6fb;
    --bg-deep: #ffffff;
    --surface: #ffffff;
    --line: #d8e1ed;
    --teal: #0f766e;
    --teal-light: #0f766e;
    --chip-bg: rgba(15, 118, 110, 0.1);
    --text: #0b1a33;
    --muted: #52637a;
    --on-teal: #ffffff;
    --notice-bg: #fff7e0;
    --notice-line: #e8c56b;
    --notice-text: #6b4e0a;
    --shadow: 0 18px 40px rgba(11, 26, 51, 0.12);
    color-scheme: light;
  }
  /* Anything marked "hidden" (e.g. by a filter) is never shown. */
  [hidden] { display: none !important; }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif;
    line-height: 1.5;
    overflow-wrap: anywhere;  /* very long words or links can break */
  }
  a { color: inherit; text-decoration: none; }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 0 16px; }

  /* ---- Header ---- */
  .masthead {
    /* a soft teal glow in the top-left corner over deep navy */
    background:
      radial-gradient(900px 260px at 8% -30%, rgba(20, 184, 166, 0.28), transparent 70%),
      var(--bg-deep);
    border-bottom: 1px solid var(--line);
    padding: 36px 0 30px;
  }
  .brand {
    color: var(--teal-light); font-size: 0.78rem; font-weight: 700;
    letter-spacing: 0.14em; text-transform: uppercase; margin: 0;
  }
  /* clamp() = shrink on small screens, grow on big ones, within limits */
  .greeting {
    font-family: var(--serif); font-size: clamp(1.9rem, 6vw, 3rem);
    line-height: 1.1; margin: 8px 0 10px;
  }
  .greeting .name { color: var(--teal-light); }
  .masthead .wrap { position: relative; }

  /* ---- Dark/light switch (top right of the header) ---- */
  .theme-toggle {
    position: absolute; top: 0; right: 16px;
    width: 42px; height: 42px; border-radius: 50%;
    border: 1px solid var(--line); background: var(--surface); color: var(--text);
    display: grid; place-items: center; cursor: pointer;
    transition: border-color 0.2s ease, transform 0.2s ease;
  }
  .theme-toggle:hover { border-color: var(--teal); transform: rotate(15deg); }
  .theme-toggle svg { width: 20px; height: 20px; }
  /* Show the sun in dark mode (click for light), the moon in light mode */
  .theme-toggle .moon, [data-theme="light"] .theme-toggle .sun { display: none; }
  [data-theme="light"] .theme-toggle .moon { display: block; }

  /* ---- Search box and filter buttons ---- */
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 26px; }
  .search {
    flex: 1 1 240px; max-width: 340px; font: inherit; font-size: 0.95rem;
    color: var(--text); background: var(--surface);
    border: 1px solid var(--line); border-radius: 999px; padding: 9px 16px;
  }
  .search:focus { outline: none; border-color: var(--teal); box-shadow: 0 0 0 3px var(--chip-bg); }
  .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .filters .divider { width: 1px; height: 22px; background: var(--line); margin: 0 4px; }
  .filter {
    font: inherit; font-size: 0.85rem; cursor: pointer;
    color: var(--muted); background: transparent;
    border: 1px solid var(--line); border-radius: 999px; padding: 6px 14px;
    transition: color 0.2s ease, border-color 0.2s ease, background 0.2s ease;
  }
  .filter:hover { color: var(--text); border-color: var(--teal); }
  .filter[aria-pressed="true"] { background: var(--teal); border-color: var(--teal); color: var(--on-teal); font-weight: 600; }
  .filter .count { opacity: 0.7; margin-left: 4px; font-size: 0.78rem; }
  button:focus-visible, .search:focus-visible { outline: 2px solid var(--teal-light); outline-offset: 2px; }
  .no-match .filter { margin-left: 8px; }
  .summary { color: var(--muted); margin: 0; font-size: 1rem; }
  .summary strong { color: var(--text); font-weight: 600; }
  /* "main.wrap" so this wins over the .wrap rule's padding above */
  main.wrap { padding-top: 28px; padding-bottom: 56px; }

  /* ---- Messages ---- */
  .notice {
    border: 1px solid var(--notice-line); background: var(--notice-bg); color: var(--notice-text);
    border-radius: 10px; padding: 10px 14px; margin-bottom: 20px; font-size: 0.9rem;
  }
  .empty { text-align: center; color: var(--muted); padding: 64px 0; font-size: 1.1rem; }

  /* ---- Parts shared by the top story and the cards ---- */
  .thumb {
    position: relative; overflow: hidden; aspect-ratio: 16 / 9;
    background: linear-gradient(135deg, var(--g1), var(--g2));
  }
  .thumb img {
    position: absolute; inset: 0; width: 100%; height: 100%;
    object-fit: cover;  /* fill the box without stretching the picture */
    transition: transform 0.45s ease;
  }
  /* The topic name shown on the gradient when there's no picture */
  .thumb .label {
    position: absolute; inset: 0; display: flex;
    align-items: center; justify-content: center; text-align: center; padding: 12px;
    font-family: var(--serif); font-size: 2rem; font-weight: 700;
    color: rgba(255, 255, 255, 0.92); text-shadow: 0 2px 14px rgba(0, 0, 0, 0.35);
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 10px; padding: 0; list-style: none; }
  .chip {
    background: var(--chip-bg); color: var(--teal-light);
    font-size: 0.7rem; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase;
    padding: 3px 9px; border-radius: 999px;
  }
  .meta {
    color: var(--muted); font-size: 0.82rem;
    margin-top: auto; padding-top: 14px;  /* push to the bottom of the card */
    display: flex; flex-wrap: wrap;
  }
  .meta > span + span::before { content: "\\00B7"; margin: 0 7px; opacity: 0.7; }  /* a middle dot between items */
  .meta .source { color: var(--teal-light); font-weight: 600; }
  .also { color: var(--muted); font-size: 0.78rem; margin-top: 6px; }  /* "Also reported by: ..." */

  /* ---- Top story ---- */
  .top-story {
    display: grid; grid-template-columns: 1.35fr 1fr;
    background: var(--surface); border: 1px solid var(--line);
    border-radius: 18px; overflow: hidden; margin-bottom: 40px;
    transition: transform 0.25s ease, box-shadow 0.25s ease, border-color 0.25s ease;
  }
  .top-story .thumb { aspect-ratio: auto; min-height: 340px; }
  .top-story .body { padding: 30px 32px; display: flex; flex-direction: column; }
  .kicker {
    color: var(--teal); font-size: 0.75rem; font-weight: 800;
    letter-spacing: 0.16em; text-transform: uppercase; margin: 0 0 12px;
  }
  .top-story h2 {
    font-family: var(--serif); font-size: clamp(1.5rem, 3vw, 2.2rem);
    line-height: 1.15; margin: 0 0 12px; transition: color 0.2s ease;
  }
  .top-story p { color: var(--muted); font-size: 1.02rem; margin: 0; }
  .top-story .byline { color: var(--text); font-size: 0.85rem; margin-top: 14px; }

  /* ---- Grid of cards ---- */
  .section-title {
    color: var(--muted); font-size: 0.8rem; font-weight: 700;
    letter-spacing: 0.14em; text-transform: uppercase; margin: 0 0 14px;
  }
  .grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 22px; }
  .card {
    display: flex; flex-direction: column;
    background: var(--surface); border: 1px solid var(--line);
    border-radius: 14px; overflow: hidden;
    transition: transform 0.25s ease, box-shadow 0.25s ease, border-color 0.25s ease;
  }
  .card .body { padding: 16px 18px 18px; display: flex; flex-direction: column; flex: 1; }
  .card h3 {
    font-family: var(--serif); font-size: 1.18rem; line-height: 1.25; margin: 0 0 8px;
    transition: color 0.2s ease;
    /* show at most 3 lines, then "..." */
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
  }
  .card p {
    color: var(--muted); font-size: 0.92rem; margin: 0;
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
  }

  /* ---- Hover effects: lift the card, glow the border, zoom the picture ---- */
  .card:hover, .top-story:hover {
    transform: translateY(-4px); box-shadow: var(--shadow); border-color: var(--teal);
  }
  .card:hover img, .top-story:hover img { transform: scale(1.05); }
  .card:hover h3, .top-story:hover h2 { color: var(--teal-light); }
  /* A clear outline when moving through the page with the Tab key */
  a:focus-visible { outline: 2px solid var(--teal-light); outline-offset: 3px; }

  /* ---- Smaller screens ---- */
  @media (max-width: 960px) { .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 760px) {
    .top-story { grid-template-columns: 1fr; }
    .top-story .thumb { min-height: 0; aspect-ratio: 16 / 9; }
    .top-story .body { padding: 20px; }
  }
  @media (max-width: 600px) {
    .grid { grid-template-columns: 1fr; }
    .search { max-width: none; }
    .greeting { padding-right: 52px; }  /* leave room for the switch */
  }
  /* Respect the "reduce motion" setting some people turn on */
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }

  footer {
    color: var(--muted); font-size: 0.8rem; text-align: center;
    border-top: 1px solid var(--line); padding: 20px 16px;
  }
"""


# ---------------------------------------------------------------------------
# JAVASCRIPT: the small program that runs inside your browser
# ---------------------------------------------------------------------------
# Python builds the page once, when you run digest.py. JavaScript runs
# every time you OPEN the page, so it handles everything interactive.
# It's plain JavaScript written by hand: nothing to download or install.

# Runs first, before the page is drawn, so a saved light-mode choice
# applies immediately (no flash of dark colors).
THEME_SCRIPT = """
  try {
    var saved = localStorage.getItem("digest-theme");
    if (saved) document.documentElement.dataset.theme = saved;
  } catch (e) {}  // storage can be blocked; then we simply use dark mode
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
    var light = root.dataset.theme === "light";
    toggle.setAttribute("aria-label", light ? "Switch to dark mode" : "Switch to light mode");
    toggle.title = toggle.getAttribute("aria-label");
  }
  if (toggle) {
    labelToggle();
    toggle.addEventListener("click", function () {
      root.dataset.theme = root.dataset.theme === "light" ? "dark" : "light";
      try { localStorage.setItem("digest-theme", root.dataset.theme); } catch (e) {}
      labelToggle();
    });
  }

  // ---- 4. Filter buttons and search box ----
  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-card]"));
  var buttons = Array.prototype.slice.call(document.querySelectorAll(".filter[data-kind]"));
  var search = document.getElementById("search");
  var noMatch = document.getElementById("no-match");
  var moreTitle = document.getElementById("more-title");
  if (!search) return;  // nothing to filter on an empty page
  var active = { kind: "all", value: "" };

  function applyFilters() {
    // Every word you type must appear somewhere in the card's text.
    var words = search.value.toLowerCase().split(/\\s+/).filter(Boolean);
    var shown = 0, shownInGrid = 0;
    cards.forEach(function (card) {
      var fitsFilter = active.kind === "all"
        || (active.kind === "topic" && card.dataset.topics.split("|").indexOf(active.value) !== -1)
        || (active.kind === "source" && card.dataset.source === active.value);
      var text = card.dataset.text;
      var fitsSearch = words.every(function (w) { return text.indexOf(w) !== -1; });
      card.hidden = !(fitsFilter && fitsSearch);
      if (!card.hidden) {
        shown++;
        if (!card.classList.contains("top-story")) shownInGrid++;
      }
    });
    noMatch.hidden = shown > 0;
    if (moreTitle) moreTitle.hidden = shownInGrid === 0;
  }

  function choose(kind, value) {
    active = { kind: kind, value: value };
    buttons.forEach(function (b) {
      var on = b.dataset.kind === kind && (b.dataset.value || "") === value;
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    applyFilters();
  }

  buttons.forEach(function (b) {
    b.addEventListener("click", function () {
      // Clicking the active filter again turns it off.
      var same = active.kind === b.dataset.kind && active.value === (b.dataset.value || "");
      if (same && b.dataset.kind !== "all") choose("all", "");
      else choose(b.dataset.kind, b.dataset.value || "");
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
    choose("all", "");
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


def article_card(article, now, top=False):
    """Build the HTML for one article: a grid card, or the big top story.

    The whole card is one link, so clicking anywhere on it opens the
    article in a new tab.
    """
    # The placeholder label: the first topic, or the source name.
    label = article["topics"][0] if article["topics"] else article["source"]
    start, end = gradient_for(label)

    image = ""
    if article.get("image"):
        # loading="lazy": only download the picture when you scroll near it.
        # onerror: if the picture fails, remove it so the gradient shows.
        image = (
            f'<img src="{safe(article["image"])}" alt="" '
            f'loading="{"eager" if top else "lazy"}" decoding="async" '
            'referrerpolicy="no-referrer" onerror="this.remove()">'
        )

    chips = ""
    if article["topics"]:
        chips = ('<ul class="chips">'
                 + "".join(f'<li class="chip">{safe(t)}</li>' for t in article["topics"])
                 + "</ul>")

    meta = [f'<span class="source">{safe(article["source"])}</span>']
    when = time_ago(article["date"], now)
    if when:
        meta.append(f'<span><time datetime="{article["date"].isoformat()}">{when}</time></span>')
    if article.get("minutes"):
        meta.append(f'<span>{article["minutes"]} min read</span>')

    # The top story also shows the author, on its own line.
    byline = ""
    if top and article.get("author"):
        byline = f'<p class="byline">By {safe(article["author"])}</p>'

    # Other websites that had the same story (see remove_duplicates).
    also = ""
    if article.get("also_reported_by"):
        also = (f'<p class="also">Also reported by: '
                f'{safe(", ".join(c["source"] for c in article["also_reported_by"]))}</p>')

    # Hidden labels ("data-..." attributes) that the filter buttons and
    # the search box read. data-text is everything the search looks in.
    search_text = " ".join([article["title"], article["description"],
                            article["source"], article.get("author", ""),
                            " ".join(article["topics"])]).lower()
    labels = (f'data-card data-topics="{safe("|".join(article["topics"]))}" '
              f'data-source="{safe(article["source"])}" data-text="{safe(search_text)}"')

    heading = "h2" if top else "h3"
    return (
        f'<a class="{"top-story" if top else "card"}" href="{safe(web_link(article["link"]) or "#")}" '
        f'target="_blank" rel="noopener noreferrer" {labels}>'
        f'<div class="thumb" style="--g1:{start};--g2:{end}">'
        f'<span class="label">{safe(label)}</span>{image}</div>'
        '<div class="body">'
        + ('<p class="kicker">Top story</p>' if top else "")
        + chips
        + f'<{heading}>{safe(article["title"]) or "(no title)"}</{heading}>'
        + f'<p>{safe(summarize(article))}</p>'
        + byline
        + f'<div class="meta">{"".join(meta)}</div>'
        + also
        + "</div></a>"
    )


def filter_buttons(articles, topic_order):
    """Build the "All" button, one button per topic and one per source.

    Only topics and sources that actually have stories get a button.
    Topics keep their keywords.txt order; sources are sorted by how
    many stories they have.
    """
    def button(kind, value, text, count, pressed=False):
        return (f'<button class="filter" type="button" data-kind="{kind}" '
                f'data-value="{safe(value)}" aria-pressed="{"true" if pressed else "false"}">'
                f'{safe(text)}<span class="count">{count}</span></button>')

    topic_counts = {}
    source_counts = {}
    for a in articles:
        for t in a["topics"]:
            topic_counts[t] = topic_counts.get(t, 0) + 1
        source_counts[a["source"]] = source_counts.get(a["source"], 0) + 1

    parts = [button("all", "", "All", len(articles), pressed=True)]
    topics_here = [t for t in topic_order if t in topic_counts]
    if topics_here:
        parts.append('<span class="divider" aria-hidden="true"></span>')
        parts += [button("topic", t, t, topic_counts[t]) for t in topics_here]
    parts.append('<span class="divider" aria-hidden="true"></span>')
    for source, count in sorted(source_counts.items(), key=lambda kv: -kv[1]):
        parts.append(button("source", source, source, count))
    return "".join(parts)


def build_html(articles, now, failed_sites, sources_checked, new_count,
               show_all=False, topic_order=()):
    """Build the whole digest page and return it as one long string.

    articles: the articles to show, newest first.
    now: the current local time (for the greeting and "2 hours ago").
    sources_checked: how many feeds were checked (shown when there's
    nothing new). new_count: how many of the articles are brand new.
    show_all: True when run with --all (adds a note).
    topic_order: topic names in keywords.txt order (for the buttons).
    """
    total = len(articles)
    date_text = f"{now:%A}, {now.day} {now:%B %Y}"  # Tuesday, 24 November 2026

    # One-line summary under the greeting.
    if total == 0:
        summary = f"{plural(sources_checked, 'source')} checked, 0 new articles"
    else:
        source_count = len({a["source"] for a in articles})
        word = "story" if total == 1 else "stories"  # plural() would say "storys"
        new = "new " if new_count == total else ""
        summary = (f"<strong>{total} {new}{word}</strong> "
                   f"from {plural(source_count, 'source')}")
        if 0 < new_count < total:
            summary += f" ({new_count} new)"

    parts = []  # we collect pieces of HTML here, then join them at the end

    if show_all:
        parts.append(
            '<div class="notice">Test view (--all): showing every article '
            "that matches your keywords, including ones you've already seen."
            "</div>"
        )
    if failed_sites:
        parts.append(
            '<div class="notice">Could not load: '
            + safe(", ".join(failed_sites))
            + ". See the command window for details.</div>"
        )

    if total == 0:
        parts.append('<p class="empty">No new articles today. Check back tomorrow!</p>')
    else:
        # Search box and filter buttons.
        parts.append(
            '<div class="toolbar">'
            '<input id="search" class="search" type="search" '
            'placeholder="Search stories  ( / )" aria-label="Search stories" autocomplete="off">'
            f'<div class="filters">{filter_buttons(articles, topic_order)}</div>'
            "</div>"
        )
        # Shown by the JavaScript when a filter or search matches nothing.
        parts.append(
            '<p id="no-match" class="empty no-match" hidden>No stories match.'
            '<button id="clear-filters" class="filter" type="button">Show everything</button></p>'
        )
        # The top story: the newest article that has a picture.
        top = next((a for a in articles if a.get("image")), articles[0])
        rest = [a for a in articles if a is not top]
        parts.append(article_card(top, now, top=True))
        if rest:
            parts.append('<h2 id="more-title" class="section-title">More stories</h2>')
            parts.append('<div class="grid">')
            parts.extend(article_card(a, now) for a in rest)
            parts.append("</div>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Information Digest – {safe(date_text)}</title>
<script>{THEME_SCRIPT}</script>
<style>{PAGE_STYLE}</style>
</head>
<body>
<header class="masthead">
  <div class="wrap">
    <button id="theme-toggle" class="theme-toggle" type="button"
            aria-label="Switch to light mode">{SUN_ICON}{MOON_ICON}</button>
    <p class="brand">Information Digest</p>
    <h1 class="greeting"><span id="greeting-word">{greeting(now.hour)}</span>, <span class="name">{safe(YOUR_NAME)}</span></h1>
    <p class="summary">{safe(date_text)} &middot; {summary}</p>
  </div>
</header>
<main class="wrap">
{chr(10).join(parts)}
</main>
<footer>Generated at {now:%H:%M} by digest.py</footer>
<script>{PAGE_SCRIPT}</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# THE PUBLIC PAGE: a simple version you can share with other people
# ---------------------------------------------------------------------------
# Only headline, source, time and a link to the original article.
# No pictures, summaries, your name, or anything loaded from other sites.

PUBLIC_STYLE = """
  :root {
    --bg: #0b1a33; --bg-deep: #081325; --line: #1f3a63;
    --teal: #14b8a6; --teal-light: #5eead4;
    --text: #e6edf6; --muted: #93a4bd;
    --serif: Georgia, "Times New Roman", serif;
    color-scheme: dark;
  }
  /* Visitors whose computer is set to light mode get light colors. */
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f3f6fb; --bg-deep: #ffffff; --line: #d8e1ed;
      --teal: #0f766e; --teal-light: #0f766e;
      --text: #0b1a33; --muted: #52637a;
      color-scheme: light;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif;
    line-height: 1.5; overflow-wrap: anywhere;
  }
  .wrap { max-width: 760px; margin: 0 auto; padding: 0 16px; }
  header { background: var(--bg-deep); border-bottom: 3px solid var(--teal); padding: 32px 0 24px; }
  .brand {
    color: var(--teal-light); font-size: 0.78rem; font-weight: 700;
    letter-spacing: 0.14em; text-transform: uppercase; margin: 0;
  }
  h1 { font-family: var(--serif); font-size: clamp(1.8rem, 6vw, 2.5rem); line-height: 1.15; margin: 6px 0 8px; }
  .updated { color: var(--muted); margin: 0; }
  main { padding: 8px 0 48px; }
  h2 {
    color: var(--muted); font-size: 0.8rem; font-weight: 700; letter-spacing: 0.12em;
    text-transform: uppercase; margin: 32px 0 4px;
  }
  ol { list-style: none; margin: 0; padding: 0; }
  li { border-bottom: 1px solid var(--line); }
  li a { display: block; padding: 14px 0; color: inherit; text-decoration: none; }
  .headline {
    display: block; font-family: var(--serif); font-size: 1.15rem;
    line-height: 1.3; transition: color 0.2s ease;
  }
  li a:hover .headline { color: var(--teal-light); text-decoration: underline; }
  a:focus-visible { outline: 2px solid var(--teal-light); outline-offset: 3px; }
  .meta { display: block; color: var(--muted); font-size: 0.85rem; margin-top: 4px; }
  .meta .source { color: var(--teal-light); font-weight: 600; }
  .empty { color: var(--muted); text-align: center; padding: 56px 0; }
  footer {
    color: var(--muted); font-size: 0.8rem; text-align: center;
    border-top: 1px solid var(--line); padding: 20px 16px;
  }
"""


def utc_offset(now):
    """Return the time zone as text like "UTC-05:00"."""
    offset = now.strftime("%z")  # e.g. "-0500"
    return f"UTC{offset[:3]}:{offset[3:]}" if offset else "local time"


def build_public_html(articles, now):
    """Build the shareable page: headlines grouped by day, newest first."""
    date_text = f"{now:%A}, {now.day} {now:%B %Y}"
    sources = sorted({a["source"] for a in articles})
    word = "headline" if len(articles) == 1 else "headlines"

    parts = []
    current_day = None
    for article in articles:
        local = article["date"].astimezone() if article["date"] else None
        day = f"{local:%A}, {local.day} {local:%B}" if local else "Date unknown"
        if day != current_day:  # start a new day heading
            if current_day is not None:
                parts.append("</ol>")
            parts.append(f"<h2>{safe(day)}</h2><ol>")
            current_day = day
        time_text = f"{local:%H:%M}" if local else ""
        parts.append(
            f'<li><a href="{safe(web_link(article["link"]) or "#")}" '
            'target="_blank" rel="noopener noreferrer">'
            f'<span class="headline">{safe(article["title"]) or "(no title)"}</span>'
            f'<span class="meta"><span class="source">{safe(article["source"])}</span>'
            + (f" &middot; {time_text}" if time_text else "")
            + "</span></a></li>"
        )
    if parts:
        parts.append("</ol>")
    else:
        parts.append('<p class="empty">No headlines right now. Check back later.</p>')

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
    <h1>Tech &amp; AI headlines</h1>
    <p class="updated">Updated {safe(date_text)} at {now:%H:%M} &middot;
      {len(articles)} {word} from {plural(len(sources), 'source')}</p>
  </div>
</header>
<main class="wrap">
{chr(10).join(parts)}
</main>
<footer>
  Headlines link to the original articles, which belong to their publishers
  ({safe(", ".join(sources)) or "none today"}). Times are in {utc_offset(now)}.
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

    # 4. Fill in images and reading times for the articles we'll show.
    add_page_details(to_show)

    # 5. Build the page and save it as digest.html.
    # .astimezone() adds your time zone, so "2 hours ago" is exact.
    page = build_html(to_show, datetime.now().astimezone(),
                      failed_sites, sources_checked=len(sources),
                      new_count=len(new_articles), show_all=show_all,
                      topic_order=list(topics))
    OUTPUT_FILE.write_text(page, encoding="utf-8")

    # The public page shows every on-topic headline currently in the
    # feeds. Visitors haven't "seen" anything, so seen.json isn't used.
    public_page = build_public_html(sort_newest(on_topic), datetime.now().astimezone())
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
