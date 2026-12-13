"""The page's first words to a rider aren't operator instructions.

The log panel opened with "Ready. The self-hosted router must be running
(start_brouter.cmd)." -- a note to whoever runs the server, shown to every
rider, who can do nothing about it. When the router really is down, the
health check says so in the banner in rider terms.
"""
import re
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")


def test_the_log_opens_with_ready_and_nothing_for_the_operator():
    log = re.search(r'<div id="log">(.*?)</div>', PAGE, re.S)
    assert log is not None
    assert log.group(1).strip() == "Ready."


def test_a_down_router_is_still_reported_to_the_rider():
    app = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text(encoding="utf-8")
    assert "The routing engine (BRouter) is down" in app
