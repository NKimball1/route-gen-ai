"""Uploads read the encoding a GPX file is actually in.

The upload path decoded every file as UTF-8. A valid GPX from an exporter
writing Latin-1 or UTF-16 was refused, and any refusal of this kind showed
the rider Python's own words: "'utf-8' codec can't decode byte 0xe9 in
position 62: invalid continuation byte".
"""
import gzip
import io
import zipfile

from fastapi.testclient import TestClient
import pytest

import api
from routes.gpx_in import decode_gpx

HEADERS = {"X-Session-Id": "gpx-encoding-session"}
GPX = ('<?xml version="1.0" encoding="{}"?><gpx><trk><name>Café Loop</name><trkseg>'
       '<trkpt lat="43.0747" lon="-89.3842"/><trkpt lat="43.0800" lon="-89.3842"/>'
       '</trkseg></trk></gpx>')
FIT = b"\x0e\x10\xd9\x07\x85\x00\x00\x00.FIT\x90\xff\x00\x00"
# what Garmin Connect / TrainingPeaks and Google My Maps export: they used to
# get "No usable track/route points found", as if the ride were empty
TCX = ('<?xml version="1.0"?><TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/'
       'TrainingCenterDatabase/v2"><Activities><Activity Sport="Biking"><Lap><Track><Trackpoint>'
       '<Position><LatitudeDegrees>43.0747</LatitudeDegrees><LongitudeDegrees>-89.3842'
       '</LongitudeDegrees></Position></Trackpoint></Track></Lap></Activity></Activities>'
       '</TrainingCenterDatabase>').encode()
# Strava's bulk export gzips every ride (.gpx.gz); a mailed route arrives zipped
GZ = gzip.compress(GPX.format("UTF-8").encode())
ZIP_BUFFER = io.BytesIO()
with zipfile.ZipFile(ZIP_BUFFER, "w") as archive:
    archive.writestr("ride.gpx", GPX.format("UTF-8"))
ZIP = ZIP_BUFFER.getvalue()
# a list of places (cafes, a meeting point) with nothing drawn between them
WAYPOINTS = ('<gpx><wpt lat="43.0747" lon="-89.3842"><name>Capitol</name></wpt>'
             '<wpt lat="43.0723" lon="-89.3811"><name>Monona Terrace</name></wpt></gpx>').encode()
KML = ('<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Placemark><LineString>'
       '<coordinates>-89.3842,43.0747 -89.3826,43.0735</coordinates></LineString></Placemark></kml>').encode()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SESSIONS_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setattr(api, "INVITE_CODE", None)
    return TestClient(api.app)


def send(client, data):
    return client.post("/api/upload", headers=HEADERS, files={"file": ("ride.gpx", data)})


@pytest.mark.parametrize("data", [
    GPX.format("UTF-8").encode("utf-8"),
    b"\xef\xbb\xbf" + GPX.format("UTF-8").encode("utf-8"),
    GPX.format("ISO-8859-1").encode("latin-1"),
    GPX.format("windows-1252").encode("cp1252"),
    GPX.format("UTF-16").encode("utf-16"),
], ids=["utf-8", "utf-8 with BOM", "latin-1", "windows-1252", "utf-16"])
def test_a_valid_gpx_uploads_whatever_its_encoding(client, data):
    response = send(client, data)
    assert response.status_code == 200, response.text
    assert "Café" in decode_gpx(data)


def test_a_file_that_mislabels_itself_is_read_as_what_it_is():
    # Plain UTF-8 under a stale Latin-1 declaration must not become "CafÃ©".
    assert "Café" in decode_gpx(GPX.format("ISO-8859-1").encode("utf-8"))


@pytest.mark.parametrize("data,words", [
    (FIT, "FIT file"),
    (TCX, "TCX file"),
    (KML, "KML file"),
    (GZ, "compressed"),
    (ZIP, "compressed"),
    (WAYPOINTS, "only marks places"),
    (b"\x89PNG\r\n\x1a\n\xff\xfe\xfd", "isn't a GPX"),
    (GPX.format("no-such-encoding").encode("latin-1"), "isn't a GPX"),
    (GPX.format("UTF-8").encode("utf-8")[:-40], "damaged or cut short"),   # an interrupted download
    (b"lat,lon <43.0747 & -89.3842>", "isn't a GPX"),
], ids=["fit", "tcx", "kml", "gz", "zip", "waypoints only", "binary", "unknown declared encoding", "cut short", "not xml"])
def test_an_unreadable_file_gets_plain_words(client, data, words):
    response = send(client, data)
    assert response.status_code == 400
    assert words in response.json()["detail"]
    assert "codec" not in response.json()["detail"]


def test_entities_are_still_refused_once_decoded(client):
    hidden = '<?xml version="1.0"?><!DOCTYPE gpx [<!ENTITY a "b">]><gpx></gpx>'.encode("utf-16")
    response = send(client, hidden)
    assert response.status_code == 400 and "DTD" in response.json()["detail"]


# ---- route files on disk (CLI: edit_route.py --route, compare_ride.py, previews) ----

@pytest.mark.parametrize("data", [
    GPX.format("ISO-8859-1").encode("latin-1"),
    GPX.format("UTF-16").encode("utf-16"),
], ids=["latin-1", "utf-16"])
def test_a_route_file_is_read_in_its_own_encoding(tmp_path, data):
    from routes.preview import _parse_gpx
    path = tmp_path / "ride.gpx"
    path.write_bytes(data)
    assert len(_parse_gpx(str(path))) == 2


def test_editing_an_unreadable_file_says_so_instead_of_crashing(tmp_path):
    from routes.edit_service import run_edit
    path = tmp_path / "ride.fit"
    path.write_bytes(FIT)
    out, message, ok = run_edit(str(path), "Capitol Square", 1000.0, "avoid")
    assert out is None and ok is False
    assert "Couldn't read the route file" in message and "FIT file" in message


def test_a_preview_of_a_utf16_file_is_drawn(tmp_path):
    from routes.preview import build_preview
    path = tmp_path / "ride.gpx"
    path.write_bytes(GPX.format("UTF-16").encode("utf-16"))
    build_preview([str(path)], str(tmp_path / "ride.html"))
    assert "ride.gpx" in (tmp_path / "ride.html").read_text(encoding="utf-8")
