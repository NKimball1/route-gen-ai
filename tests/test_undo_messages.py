"""Undo says why there's nothing to undo.

A first visit's undo answered "this is the earliest version" -- of a route
that didn't exist yet. With nothing selected it now says so.
"""
from collections import defaultdict, deque

from fastapi.testclient import TestClient
import pytest

import api
from routes import limits

HEADERS = {"X-Session-Id": "undo-messages-session"}
POINTS = "".join(f'<trkpt lat="{la}" lon="{lo}"/>'
                 for la, lo in [(43.0747, -89.3842), (43.0735, -89.3826)])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    monkeypatch.setattr(api, "RUNNING", {})
    monkeypatch.setattr(limits, "_WINDOWS", defaultdict(deque))
    return TestClient(api.app)


def undo(client):
    response = client.post("/api/undo", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def test_with_no_route_there_is_no_earliest_version(client):
    result = undo(client)
    assert result["summary"] == "Nothing to undo - no route is selected yet."
    assert result["ok"] is False and result["candidates"] == []


def test_an_unedited_route_is_the_earliest_version(client):
    body = ('<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk>'
            f"<name>Capitol Square</name><trkseg>{POINTS}</trkseg></trk></gpx>")
    client.post("/api/upload", headers=HEADERS,
                files={"file": ("x.gpx", body.encode(), "application/gpx+xml")})
    assert undo(client)["summary"] == "Nothing to undo - this is the earliest version."
