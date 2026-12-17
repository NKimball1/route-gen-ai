"""An upload that never goes anywhere isn't a route.

An indoor ride, or a recording left running at a standstill, exports as
many points in one place. It was accepted and selected as a "0.0 mi" route
that nothing could be edited on.
"""
from collections import defaultdict, deque

from fastapi.testclient import TestClient
import pytest

import api
from routes import limits

HEADERS = {"X-Session-Id": "upload-standstill-session"}
CAPITOL = (43.0747, -89.3842)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    monkeypatch.setattr(api, "RUNNING", {})
    monkeypatch.setattr(limits, "_WINDOWS", defaultdict(deque))
    return TestClient(api.app)


def send(client, points):
    body = "".join(f'<trkpt lat="{la}" lon="{lo}"/>' for la, lo in points)
    return client.post("/api/upload", headers=HEADERS, files={
        "file": ("ride.gpx", f"<gpx><trk><trkseg>{body}</trkseg></trk></gpx>".encode())})


# about 5 m of GPS wander each way: far apart when summed, still one place
WANDER = [(CAPITOL[0] + (i % 2) * 0.00005, CAPITOL[1]) for i in range(400)]


@pytest.mark.parametrize("points", [[CAPITOL] * 2, [CAPITOL] * 50, WANDER],
                         ids=["two points", "indoor ride", "gps wander"])
def test_a_ride_that_never_moves_is_refused(client, points):
    response = send(client, points)
    assert response.status_code == 400
    assert "same place" in response.json()["detail"]
    assert client.get("/api/current", headers=HEADERS).json()["candidates"] == []


def test_a_loop_back_to_the_start_is_a_route(client):
    # first and last point coincide; the ride in between is what counts
    response = send(client, [CAPITOL, (43.0723, -89.3811), CAPITOL])
    assert response.status_code == 200, response.text


def test_a_very_short_route_is_a_route(client):
    # one block, about 110 m
    response = send(client, [CAPITOL, (43.0757, -89.3842)])
    assert response.status_code == 200, response.text
