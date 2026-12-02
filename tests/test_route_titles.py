"""A route on screen is called what its rider calls it.

Rows built from a saved file -- the selected route after a page reload,
an edit's result, the route an edit started from, "Undone - back to ..."
-- were labelled with the file's name on disk, storage ids and all:
"upload_Lake_Loop_af0af1d5437a4d06908ec55983deec91.gpx - 0.3 mi" for a
ride uploaded as "Lake Loop". They now use the route's GPX name, which is
also what Garmin shows, or the file name without its ids.
"""
from collections import defaultdict, deque
import re

from fastapi.testclient import TestClient
import pytest

import api
from routes import edit_service, limits, service
from routes.editing import EditResult
from routes.gpx_out import write_track
from routes.storage import artifact_path, publish

STORAGE_ID = re.compile(r"[0-9a-f]{32}")
CAPITOL_TO_MONONA = [(43.0747, -89.3842, 263.0), (43.0735, -89.3826, 261.0),
                     (43.0723, -89.3811, 259.0), (43.0713, -89.3801, 262.0)]


@pytest.fixture(autouse=True)
def no_router(monkeypatch):
    monkeypatch.setattr(edit_service, "extend_route", lambda points, meters, provider: EditResult(
        points=points + [(43.0705, -89.3790, 260.0)], distance_m=1200.0, ascent_m=5.0,
        overlap_frac=0.0, detours=1, removed_m=0.0, added_m=150.0))
    monkeypatch.setattr(service, "_router_preflight", lambda: None)


def saved(workdir, stem, name):
    path = artifact_path(workdir, stem)
    write_track(CAPITOL_TO_MONONA, name, "0.4 mi, 8 ft", path)
    return path


def test_a_reloaded_upload_shows_its_name(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    monkeypatch.setattr(api, "RUNNING", {})
    monkeypatch.setattr(limits, "_WINDOWS", defaultdict(deque))
    client, headers = TestClient(api.app), {"X-Session-Id": "route-titles-session"}
    points = "".join(f'<trkpt lat="{la}" lon="{lo}"/>' for la, lo, _ in CAPITOL_TO_MONONA)
    body = ('<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk>'
            f"<name>Lake Loop</name><trkseg>{points}</trkseg></trk></gpx>")
    client.post("/api/upload", headers=headers,
                files={"file": ("COURSE_8812.gpx", body.encode(), "application/gpx+xml")})
    label = client.get("/api/current", headers=headers).json()["candidates"][0]["label"]
    assert label.startswith("Lake Loop - ") and not STORAGE_ID.search(label)


def test_an_edit_and_its_original_are_named_after_the_ride(tmp_path):
    workdir = str(tmp_path)
    parent = saved(workdir, "route_40mi_ride_1_loop_brouter", "40mi ride #1")
    publish(parent, workdir)
    result = service._edit_request(
        {"revert_first": False, "place": None, "places": None, "mode": "extend",
         "miles_delta": 1.0, "target_miles": None, "radius_m": 1000.0, "connect_return": False},
        parent, None, workdir)
    labels = [row["label"] for row in result["candidates"]]
    assert labels[0].startswith("40mi ride #1 edit - ")
    assert not STORAGE_ID.search(labels[0])
    undone = service.undo_request(workdir)
    assert undone["summary"] == "Undone - back to 40mi ride #1."
    assert undone["candidates"][0]["label"].startswith("40mi ride #1 - ")


def test_a_file_without_a_name_falls_back_to_its_own_without_ids(tmp_path):
    path = saved(str(tmp_path), "route_40mi_ride_1_loop_brouter", "")
    label = service._route_row(path)["label"]
    assert label == "route_40mi_ride_1_loop_brouter - 0.4 mi, 8 ft"
