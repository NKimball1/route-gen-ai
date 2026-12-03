"""The request box says how to send from the keyboard.

Ctrl+Enter (or Cmd+Enter) sent a request, but nothing on the page said so:
in a box where Enter starts a new line, a rider typing a request had to
reach for the mouse. The shortcut is now shown under the box, on the Send
button's tooltip, and to screen readers.
"""
from html.parser import HTMLParser
import os

INDEX = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.attrs: dict[str, dict[str, str | None]] = {}
        self.hints = ""
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.attrs[a["id"]] = a
        if a.get("id") == "hints":
            self._depth = 1
        elif self._depth and tag not in ("br",):
            self._depth += 1

    def handle_endtag(self, tag):
        if self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth:
            self.hints += data


def page():
    p = Page()
    with open(INDEX, encoding="utf-8") as f:
        p.feed(f.read())
    return p


def test_the_shortcut_is_shown_announced_and_on_the_button():
    p = page()
    assert "Ctrl+Enter sends" in " ".join(p.hints.split())
    assert "Control+Enter" in (p.attrs["ask"].get("aria-keyshortcuts") or "").split()
    assert "Ctrl+Enter" in (p.attrs["go"].get("title") or "")
