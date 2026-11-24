"""Information Digest: collects the latest news from RSS feeds.

Run it with:  py digest.py
"""

from pathlib import Path

# The folder this script lives in, so files are found no matter
# which folder you run the script from.
HERE = Path(__file__).parent
SOURCES_FILE = HERE / "sources.txt"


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


def main():
    urls = load_sources(SOURCES_FILE)
    print(f"Found {len(urls)} feeds in sources.txt:")
    for url in urls:
        print("  -", url)


# This line means: only run main() when you start this file directly
# (py digest.py), not when another file imports it.
if __name__ == "__main__":
    main()
