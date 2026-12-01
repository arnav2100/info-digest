"""Make demo.html: a page that shows the duplicate check working.

Run it with:   py demo.py

It takes the 3 test articles (one news story published on 3 websites),
runs them through the app's real duplicate check, and builds the page
with the app's real page code. You should see ONE card that says
"Also reported by: The Olympian, Star-Telegram".

Nothing is downloaded and seen.json is not touched: this is only a demo.
"""

from datetime import datetime
from pathlib import Path

from digest import build_html, remove_duplicates
from test_duplicates import OLYMPIAN, STAR_TELEGRAM, US_NEWS

DEMO_FILE = Path(__file__).parent / "demo.html"


def main():
    now = datetime.now().astimezone()

    # The test articles only have a title, link and source, so we fill
    # in the other parts the page needs with simple placeholder values.
    articles = []
    for test_article in (US_NEWS, OLYMPIAN, STAR_TELEGRAM):
        article = dict(test_article)
        article.update({
            "date": now,
            "description": "Demo article for the duplicate check. The headline "
                           "comes from the link, because the website could not "
                           "be opened.",
            "author": "",
            "image": "",
            "words": None,
            "minutes": None,
            "topics": [],
        })
        articles.append(article)

    # The real duplicate check from digest.py.
    unique = remove_duplicates(articles)

    # The real page builder from digest.py.
    page = build_html(unique, now, failed_sites=[], sources_checked=3,
                      new_count=len(unique))

    # Add a note at the top that explains what the demo shows.
    note = (
        '<div class="notice"><strong>Duplicate check demo:</strong> '
        f"{len(articles)} articles went in (the same story on "
        + ", ".join(a["source"] for a in articles)
        + f"), and {len(unique)} came out. The other websites are listed "
        'under "Also reported by".</div>'
    )
    page = page.replace('<div class="wrap" id="notices">', '<div class="wrap" id="notices">' + note, 1)

    DEMO_FILE.write_text(page, encoding="utf-8")
    print(f"{len(articles)} articles in, {len(unique)} out.")
    for article in unique:
        print(f"  Kept: {article['source']} | {article['title']}")
        print(f"  Also reported by: {', '.join(c['source'] for c in article['also_reported_by']) or '(none)'}")
    print(f"Open {DEMO_FILE.name} in your browser to see it.")


if __name__ == "__main__":
    main()
