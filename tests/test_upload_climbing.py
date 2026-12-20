"""An upload without elevation doesn't claim it climbs nothing.

A route exported without elevation data was labelled "0 ft" -- for any
route, hilly or not -- next to a warning that climbing can't be verified.
With no elevation the climbing is unknown; with some missing, what was
counted is a floor.
"""
from collections import defaultdict, deque

from fastapi.testclient import TestClient
import pytest

import api
from routes import limits

HEADERS = {"X-Session-Id": "upload-climbing-session"}
# up the Capitol's hill to the Square and down toward Monona Terrace
CLIMB = [(43.0700, -89.3900, 250), (43.0720, -89.3870, 262),
         (43.0747, -89.3842, 275), (43.0723, -89.3811, 258)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    monkeypatch.setattr(api, "RUNNING", {})
    monkeypatch.setattr(limits, "_WINDOWS", defaultdict(deque))
    return TestClient(api.app)


def label_for(client, elevations):
    points = "".join(f'<trkpt lat="{la}" lon="{lo}">' + (f"<ele>{e}</ele>" if e is not None else "")
                     + "</trkpt>" for (la, lo, _), e in zip(CLIMB, elevations))
    body = ('<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk>'
            f"<name>Capitol Square</name><trkseg>{points}</trkseg></trk></gpx>")
    response = client.post("/api/upload", headers=HEADERS,
                           files={"file": ("x.gpx", body.encode(), "application/gpx+xml")})
    assert response.status_code == 200, response.text
    return response.json()["candidates"][0]["label"]


def test_no_elevation_means_the_climbing_is_unknown(client):
    label = label_for(client, [None] * len(CLIMB))
    assert "climbing unknown" in label and " 0 ft" not in label


def test_some_elevation_gives_a_floor(client):
    label = label_for(client, [250, 262, None, 258])
    assert "at least " in label and label.endswith(" ft (uploaded)")


def test_full_elevation_is_a_plain_figure(client):
    label = label_for(client, [e for _, _, e in CLIMB])
    assert "at least" not in label and "unknown" not in label and label.endswith(" ft (uploaded)")


@pytest.mark.parametrize("elevations", [[250, None, None, None], [250, None, None, 250]],
                         ids=["one point", "the ends only"])
def test_too_little_elevation_to_count_any_climbing_is_unknown(client, elevations):
    # "at least 0 ft" is true of every route and reads as "flat"
    label = label_for(client, elevations)
    assert "climbing unknown" in label and "0 ft" not in label
