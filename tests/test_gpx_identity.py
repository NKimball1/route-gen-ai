"""A route file says which app made it and where to find it.

Every GPX a rider downloaded named another project as its creator
("cycling-agentic-flow route composer") -- the same stale name the
OpenStreetMap User-Agent carried until it was fixed.
"""
import xml.etree.ElementTree as ET

from routes import geocode
from routes.gpx_in import parse_gpx_text, track_name
from routes.gpx_out import write_track

NS = "{http://www.topografix.com/GPX/1/1}"
POINTS = [(43.0747, -89.3842, 263.0), (43.0735, -89.3826, 261.0)]


def written(tmp_path):
    path = tmp_path / "ride.gpx"
    write_track(POINTS, "Capitol loop", "0.1 mi", str(path))
    return path.read_text(encoding="utf-8")


def test_the_creator_is_this_app(tmp_path):
    text = written(tmp_path)
    assert ET.fromstring(text).get("creator") == "Route Gen AI"
    assert "cycling-agentic-flow" not in text


def test_the_file_says_where_to_find_the_app(tmp_path):
    root = ET.fromstring(written(tmp_path))
    link = root.find(f"{NS}metadata/{NS}link")
    assert link is not None and link.get("href") in geocode.USER_AGENT
    # GPX 1.1 puts metadata before any track; strict importers check.
    assert [child.tag for child in root] == [f"{NS}metadata", f"{NS}trk"]


def test_the_file_still_reads_back(tmp_path):
    text = written(tmp_path)
    assert parse_gpx_text(text, strict=True) == POINTS
    assert track_name(text) == "Capitol loop"
