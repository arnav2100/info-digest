"""Information Digest: collects the latest news from RSS feeds.

Run it with:  py digest.py
"""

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
from pathlib import Path

# The folder this script lives in, so files are found no matter
# which folder you run the script from.
HERE = Path(__file__).parent
SOURCES_FILE = HERE / "sources.txt"
SEEN_FILE = HERE / "seen.json"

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

# Atom feeds put their tags in a "namespace" (a kind of label).
# This short name lets us write "atom:entry" instead of the long URL.
ATOM = {"atom": "http://www.w3.org/2005/Atom"}


def load_sources(path):
    """Read the feed list and return the URLs as a Python list.

    Blank lines and lines starting with # are skipped.
    """
    urls = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()  # remove spaces at the start and end
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def fetch_feed(url):
    """Download a feed and return its raw contents (bytes)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return response.read()


def clean_text(text):
    """Turn a messy description into short, plain text.

    Feeds often include HTML tags (like <p> or <img>) and codes
    like &amp; in descriptions. We remove the tags, turn the codes
    back into normal characters, and shorten the result.
    """
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)  # remove anything like <...>
    text = html.unescape(text)  # &amp; becomes &, and so on
    text = " ".join(text.split())  # squash extra spaces and newlines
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
    description. Works with both RSS and Atom feeds.
    """
    root = ET.fromstring(data)
    articles = []

    if root.tag == "{http://www.w3.org/2005/Atom}feed":
        # --- Atom feed ---
        source = root.findtext("atom:title", default=url, namespaces=ATOM)
        for entry in root.findall("atom:entry", ATOM):
            link_tag = entry.find("atom:link", ATOM)
            articles.append({
                "title": clean_text(entry.findtext("atom:title", "", ATOM)),
                "link": link_tag.get("href", "") if link_tag is not None else "",
                "source": source.strip(),
                "date": parse_date(
                    entry.findtext("atom:published", "", ATOM)
                    or entry.findtext("atom:updated", "", ATOM)
                ),
                "description": clean_text(
                    entry.findtext("atom:summary", "", ATOM)
                    or entry.findtext("atom:content", "", ATOM)
                ),
            })
    else:
        # --- RSS feed ---
        source = root.findtext("channel/title", default=url)
        for item in root.findall("channel/item"):
            articles.append({
                "title": clean_text(item.findtext("title", "")),
                "link": item.findtext("link", "").strip(),
                "source": source.strip(),
                "date": parse_date(item.findtext("pubDate", "")),
                "description": clean_text(item.findtext("description", "")),
            })

    return articles


def article_key(article):
    """Return the ID we use to recognise an article.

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
            continue  # already have this one, skip it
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


def save_seen(seen):
    """Write the memory to seen.json, dropping very old entries."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=FORGET_AFTER_DAYS)
    kept = {}
    for key, first_seen in seen.items():
        date = parse_date(first_seen)
        if date is None or date >= cutoff:  # keep if recent (or unknown)
            kept[key] = first_seen
    SEEN_FILE.write_text(json.dumps(kept, indent=2), encoding="utf-8")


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
            return "website not found (check the address, or your internet)"
        if isinstance(error.reason, TimeoutError):
            return f"no answer after {TIMEOUT_SECONDS} seconds (timed out)"
        return f"could not connect ({error.reason})"
    if isinstance(error, ET.ParseError):
        return "the page downloaded, but it is not a valid RSS/Atom feed"
    if isinstance(error, ValueError):
        return "the address in sources.txt doesn't look like a valid URL"
    # Anything else we didn't expect: show its name and message.
    return f"unexpected problem: {type(error).__name__}: {error}"


def main():
    # Stop early, with a clear message, if the feed list is missing.
    if not SOURCES_FILE.exists():
        print(f"[ERROR] Can't find {SOURCES_FILE.name}. "
              "Create it with one feed URL per line.")
        sys.exit(1)

    urls = load_sources(SOURCES_FILE)
    if not urls:
        print(f"[ERROR] {SOURCES_FILE.name} has no feed URLs in it.")
        sys.exit(1)

    print(f"Checking {len(urls)} feeds...\n")
    all_articles = []
    failed = 0

    for url in urls:
        # A short name for messages, e.g. "techcrunch.com".
        site = urllib.parse.urlparse(url).netloc or url
        # try/except: if anything goes wrong with THIS feed, we print
        # a message and move on to the next one instead of crashing.
        try:
            articles = parse_feed(fetch_feed(url), url)
        except Exception as error:
            failed += 1
            print(f"[ERROR] {site}: {explain_error(error)}")
            continue  # skip to the next feed

        if not articles:
            print(f"[WARNING] {site}: the feed worked but had no articles")
            continue

        print(f"[OK]    {articles[0]['source']}: {len(articles)} articles")
        all_articles.extend(articles)

    # 1. Remove articles that appear more than once in today's feeds.
    unique = remove_duplicates(all_articles)
    duplicates = len(all_articles) - len(unique)

    # 2. Keep only articles we haven't shown on an earlier day.
    seen = load_seen()
    new_articles = [a for a in unique if article_key(a) not in seen]
    already_seen = len(unique) - len(new_articles)

    # 3. Remember the new ones for next time.
    # (Step 5 will move this so it happens AFTER digest.html is
    # written. That way, if making the page fails, nothing is lost.)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for article in new_articles:
        seen[article_key(article)] = now
    save_seen(seen)

    print(f"\nDone: {len(urls)} feeds, {failed} failed, "
          f"{len(all_articles)} articles collected.")
    print(f"      {duplicates} duplicates removed, "
          f"{already_seen} already seen, {len(new_articles)} new.")


# This line means: only run main() when you start this file directly
# (py digest.py), not when another file imports it.
if __name__ == "__main__":
    main()
