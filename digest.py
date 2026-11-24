"""Information Digest: collects the latest news from RSS feeds.

Run it with:        py digest.py
Show everything:    py digest.py --all    (for testing; ignores seen.json)
See the options:    py digest.py --help
"""

import argparse
import concurrent.futures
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
# Remembers what we found on each article's own web page (its main
# image and word count), so each page only has to be visited once.
PAGE_CACHE_FILE = HERE / "page_cache.json"

# Forget articles we saw more than this many days ago, so seen.json
# doesn't keep growing forever. (Feeds only show recent articles,
# so an old article won't come back.)
FORGET_AFTER_DAYS = 60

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


def find_topics(article, topics):
    """Return the list of topics an article's title or description mentions."""
    text = article["title"] + " " + article["description"]
    return [topic for topic, pattern in topics.items() if pattern.search(text)]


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


def article_key(article):
    """Return the ID we use to recognize an article.

    The link is the best ID. If an article has no link, we fall
    back to its title in lowercase.
    """
    return article["link"] or article["title"].lower()


def remove_duplicates(articles):
    """Return the articles with repeats removed (the first copy is kept).

    Two articles count as the same if they have the same link OR
    the same title. Some sites publish one story in two feeds.
    """
    seen_links = set()  # a set is a list that's very fast to search
    seen_titles = set()
    unique = []
    for article in articles:
        link = article["link"]
        title = article["title"].lower()
        if (link and link in seen_links) or (title and title in seen_titles):
            continue  # we already have this one, so skip it
        seen_links.add(link)
        seen_titles.add(title)
        unique.append(article)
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

# The look of the page (CSS), kept in one place so it's easy to tweak.
PAGE_STYLE = """
  :root {
    --navy-dark: #081325;
    --navy: #0b1a33;
    --navy-light: #13284a;
    --line: #1f3a63;
    --teal: #14b8a6;
    --teal-light: #5eead4;
    --text: #e6edf6;
    --muted: #93a4bd;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--navy);
    color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif;
    line-height: 1.55;
    overflow-wrap: anywhere;  /* very long words or links can break */
  }
  header {
    background: var(--navy-dark);
    border-bottom: 3px solid var(--teal);
    padding: 32px 16px 24px;
  }
  .wrap { max-width: 860px; margin: 0 auto; padding: 0 16px; }
  header .wrap { padding: 0; }
  .eyebrow {
    color: var(--teal-light); font-size: 0.8rem; font-weight: 600;
    letter-spacing: 0.12em; text-transform: uppercase; margin: 0;
  }
  /* clamp() = shrink the heading on small screens, but never below 1.5rem */
  h1 { margin: 4px 0 6px; font-size: clamp(1.5rem, 7vw, 2rem); font-weight: 700; }
  .stats { color: var(--muted); margin: 0; }
  nav { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; }
  nav a {
    color: var(--teal-light); text-decoration: none; font-size: 0.85rem;
    border: 1px solid var(--line); border-radius: 999px; padding: 4px 12px;
    max-width: 100%;  /* long names wrap instead of widening the page */
  }
  nav a:hover { border-color: var(--teal); background: var(--navy-light); }
  main { padding: 8px 0 48px; }
  h2 {
    font-size: 1.15rem; margin: 36px 0 12px; padding-bottom: 8px;
    border-bottom: 1px solid var(--line);
    display: flex; justify-content: space-between; align-items: baseline;
  }
  h2 .count { color: var(--muted); font-size: 0.85rem; font-weight: 400; }
  .card {
    background: var(--navy-light); border: 1px solid var(--line);
    border-left: 3px solid var(--teal); border-radius: 8px;
    padding: 14px 18px; margin-bottom: 12px;
  }
  .card h3 { margin: 0 0 4px; font-size: 1.05rem; line-height: 1.35; }
  .card h3 a { color: var(--text); text-decoration: none; }
  .card h3 a:hover { color: var(--teal-light); text-decoration: underline; }
  .card time { color: var(--teal-light); font-size: 0.8rem; }
  .card p { margin: 6px 0 0; color: var(--muted); font-size: 0.95rem; }
  .notice {
    border: 1px solid #7c5a1f; background: #2a2210; color: #f5d48a;
    border-radius: 8px; padding: 10px 14px; margin-top: 24px; font-size: 0.9rem;
  }
  .empty { text-align: center; color: var(--muted); padding: 64px 0; }
  footer {
    color: var(--muted); font-size: 0.8rem; text-align: center;
    border-top: 1px solid var(--line); padding: 20px 16px;
  }
"""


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


def format_time(date):
    """Show a date like "23 Nov, 21:58" in your computer's time zone."""
    if date is None:
        return "Date unknown"
    local = date.astimezone()  # convert to local time
    return f"{local.day} {local:%b}, {local:%H:%M}"


def build_html(articles_by_source, today, failed_sites, sources_checked,
               show_all=False):
    """Build the whole digest page and return it as one long string.

    sources_checked: how many feeds were checked (shown when there's
    nothing new). show_all: True when run with --all (adds a note).
    """
    total = sum(len(items) for items in articles_by_source.values())
    date_text = f"{today:%A}, {today.day} {today:%B %Y}"  # Monday, 23 November 2026

    parts = []  # we collect pieces of HTML here, then join them at the end

    # Links at the top that jump to each source's section.
    nav_links = "".join(
        f'<a href="#source-{number}">{safe(source)}</a>'
        for number, source in enumerate(articles_by_source, start=1)
    )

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
        parts.append(
            '<p class="empty">No new articles today. Check back tomorrow!</p>'
        )

    for number, (source, items) in enumerate(articles_by_source.items(), start=1):
        parts.append(f'<section id="source-{number}">')
        parts.append(
            f'<h2>{safe(source)} '
            f'<span class="count">{plural(len(items), "article")}</span></h2>'
        )
        for article in items:
            link = article["link"]
            # Only allow normal web links (blocks odd "javascript:" links).
            if not link.startswith(("http://", "https://")):
                link = "#"
            parts.append(
                '<article class="card">'
                f'<h3><a href="{safe(link)}" target="_blank" rel="noopener">'
                f'{safe(article["title"]) or "(no title)"}</a></h3>'
                f'<time>{format_time(article["date"])}</time>'
                f'<p>{safe(summarize(article))}</p>'
                "</article>"
            )
        parts.append("</section>")

    if total == 0:
        # Nothing to show: say how many sources were checked, so it's
        # clear the app worked and there just isn't anything new.
        stats = f"{plural(sources_checked, 'source')} checked, 0 new articles"
    else:
        stats = (f"{plural(total, 'article')} from "
                 f"{plural(len(articles_by_source), 'source')}")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Information Digest – {safe(date_text)}</title>
<style>{PAGE_STYLE}</style>
</head>
<body>
<header>
  <div class="wrap">
    <p class="eyebrow">Information Digest</p>
    <h1>{safe(date_text)}</h1>
    <p class="stats">{stats}</p>
    <nav>{nav_links}</nav>
  </div>
</header>
<main class="wrap">
{chr(10).join(parts)}
</main>
<footer>Generated at {datetime.now():%H:%M} by digest.py</footer>
</body>
</html>
"""


def group_by_source(articles):
    """Group articles by source, newest first inside each group.

    Returns a dictionary like {"Ars Technica": [article, article, ...]}.
    Sources keep the order they have in sources.txt.
    """
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    groups = {}
    for article in articles:
        groups.setdefault(article["source"], []).append(article)
    for items in groups.values():
        # Sort by date, newest first. Articles with no date go last.
        items.sort(key=lambda a: a["date"] or oldest, reverse=True)
    return groups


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

    # 1. Remove articles that appear more than once in today's feeds.
    unique = remove_duplicates(all_articles)
    duplicates = len(all_articles) - len(unique)

    # 2. Keep only articles about topics in keywords.txt.
    # (Filtered-out articles are NOT added to seen.json, so if you add
    # a keyword later, matching articles can still show up.)
    # Each article gets a list of its topics, e.g. ["AI", "Data"].
    for article in unique:
        article["topics"] = find_topics(article, topics)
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
    new_articles = []
    earlier_today = []
    for article in on_topic:
        key = article_key(article)
        if key not in seen:
            new_articles.append(article)
        elif first_seen_on(seen[key]) == today:
            earlier_today.append(article)
    to_show = new_articles + earlier_today
    hidden = len(on_topic) - len(to_show)

    # 4. Fill in images and reading times for the articles we'll show.
    add_page_details(to_show)

    # 5. Build the page and save it as digest.html.
    page = build_html(group_by_source(to_show), datetime.now(), failed_sites,
                      sources_checked=len(sources), show_all=show_all)
    OUTPUT_FILE.write_text(page, encoding="utf-8")

    # 6. Only now, after the page is safely written, remember the new
    # articles. If making the page had failed, they'd still count as
    # new next time, so nothing gets lost. (Articles from earlier today
    # keep their original time, so they still disappear tomorrow.)
    # (Skipped with --all, so test runs don't change your memory.)
    if not show_all:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for article in new_articles:
            seen[article_key(article)] = now
        save_seen(seen)

    print(f"\nDone: {plural(len(sources), 'feed')}, {len(failed_sites)} failed, "
          f"{plural(len(all_articles), 'article')} collected.")
    print(f"      {plural(duplicates, 'duplicate')} removed, "
          f"{filtered_out} filtered out (no matching keywords).")
    print(f"      {len(new_articles)} new, "
          f"{len(earlier_today)} from earlier today, "
          f"{hidden} hidden (shown on an earlier day).")
    print(f"      Open {OUTPUT_FILE.name} in your browser to read them.")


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
