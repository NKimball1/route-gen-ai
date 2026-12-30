"""A longer/shorter edit is described in the miles that were asked for.

"Half a mile longer" answered "Done -  extend 0mi: now ...", and 1.5 miles
shorter read "shorten 2mi". The saved GPX's description said the same.
"""
import re

import pytest

from routes import edit_service, storage
from routes.editing import _result
from routes.gpx_out import write_track

TRACK = [(43.0700 + i * 0.01, -89.3900, 260.0) for i in range(30)]     # 20 miles


@pytest.fixture
def change(monkeypatch, tmp_path):
    def changed(points, meters, provider):
        return _result(points, 0.0, meters)
    monkeypatch.setattr(edit_service, "extend_route", changed)
    monkeypatch.setattr(edit_service, "shorten_route", changed)
    monkeypatch.setattr(edit_service, "build_preview", lambda *a: None)

    def go(mode, miles):
        route = storage.artifact_path(str(tmp_path), "ride")
        write_track(TRACK, "Ride", "20 mi", route)
        out, message, ok = edit_service.run_edit(route, mode=mode, miles_delta=miles, out_dir=str(tmp_path))
        assert ok is True
        with open(out, encoding="utf-8") as f:
            desc = re.search(r"\(edit: (.*?)\)", f.read())
        return message, desc and desc.group(1)
    return go


@pytest.mark.parametrize("mode, miles, words", [
    ("extend", 0.5, "0.5 miles longer"),
    ("shorten", 1.5, "1.5 miles shorter"),
    ("extend", 1, "1 mile longer"),
    ("shorten", 10.0, "10 miles shorter"),
    ("extend", 2.96, "3 miles longer"),         # from "make it 20 miles total"
])
def test_the_miles_asked_for_are_the_miles_named(change, capsys, mode, miles, words):
    message, desc = change(mode, miles)
    assert message.startswith(f"Done — {words}: now ")
    assert desc == words
    assert f"Making it about {words}\n" in capsys.readouterr().out
