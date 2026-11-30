"""A shared link to the app shows what it is.

The app's own page had no description, so a link pasted into Slack,
iMessage or Discord -- or a search result -- showed a bare "Route Gen AI"
and nothing else, and no page carried the Open Graph tags those previews
read first. Every page served as a real URL now describes itself; the
not-found page is left out (noindex).
"""
from html.parser import HTMLParser
import glob
import os

import pytest

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")
PAGES = [os.path.join(STATIC, "index.html")] + sorted(glob.glob(os.path.join(STATIC, "pages", "*.html")))


class Head(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        key = a.get("name") or a.get("property")
        if tag == "meta" and key:
            self.meta[key] = a.get("content") or ""     # as served: previews may keep line breaks
        self._in_title = tag == "title"

    def handle_endtag(self, tag):
        self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def head(path):
    parser = Head()
    with open(path, encoding="utf-8") as f:
        parser.feed(f.read())
    return parser


@pytest.mark.parametrize("path", PAGES, ids=os.path.basename)
def test_every_page_describes_itself_for_search_and_previews(path):
    page = head(path)
    assert 50 <= len(page.meta.get("description", "")) <= 200    # what search shows
    assert page.meta.get("og:title") == page.title.strip()
    assert page.meta.get("og:description") == page.meta["description"]
    assert page.meta.get("og:type") == "website"
    assert page.meta.get("og:site_name") == "Route Gen AI"
