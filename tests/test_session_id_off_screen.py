"""The page never shows the session id, which is the key to a rider's routes.

The header read "selected route: output/sessions/<session id>/...gpx" and
the job log printed the same paths ("-> output/sessions/<id>/..."), so a
screenshot of the page -- in a bug report, a forum post -- handed anyone
the X-Session-Id that opens that rider's routes. The header now shows the
route's name and the log drops the session's folder from every path.
"""
from collections import defaultdict, deque
import io
import os

from fastapi.testclient import TestClient
import pytest

import api
from routes import limits

SID = "f0e1d2c3-b4a5-4697-8899-aabbccddeeff"
HEADERS = {"X-Session-Id": SID}
POINTS = "".join(f'<trkpt lat="{la}" lon="{lo}"/>'
                 for la, lo in [(43.0747, -89.3842), (43.0735, -89.3826), (43.0723, -89.3811)])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    monkeypatch.setattr(api, "RUNNING", {})
    monkeypatch.setattr(api, "JOBS", {})
    monkeypatch.setattr(limits, "_WINDOWS", defaultdict(deque))
    return TestClient(api.app)


def test_the_selected_route_is_given_by_name(client):
    body = ('<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk>'
            f"<name>Lake Loop</name><trkseg>{POINTS}</trkseg></trk></gpx>")
    client.post("/api/upload", headers=HEADERS,
                files={"file": ("COURSE_8812.gpx", body.encode(), "application/gpx+xml")})
    assert client.get("/api/current", headers=HEADERS).json()["title"] == "Lake Loop"


def test_nothing_selected_has_no_title(client):
    assert client.get("/api/current", headers=HEADERS).json()["title"] is None


def test_the_job_log_leaves_out_the_session_folder(client, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", os.path.join("output", "sessions"))  # as served
    workdir = os.path.join("output", "sessions", SID)
    log = (f"Edited route: 1.2 mi, 5 ft, 0% repeat -> {os.path.join(workdir, 'loop_edit.gpx')}\n"
           f"wrote {os.path.join(os.path.abspath(workdir), 'loop_edit.html')} (2 routes)\n"
           f"  40       1200      3%     12%  output/sessions/{SID}/route_1.gpx\n")
    api.JOBS["job-1"] = {"sid": SID, "status": "running", "buf": io.StringIO(log), "result": None}
    shown = client.get("/api/job/job-1", headers=HEADERS).json()["log"]
    assert SID not in shown
    assert "-> loop_edit.gpx" in shown and "wrote loop_edit.html" in shown
    assert "12%  route_1.gpx" in shown
