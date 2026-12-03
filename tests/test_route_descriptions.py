"""A route's description reads as written, not as it is escaped in the GPX.

Labels built from a saved file took the <desc> text straight out of the
XML, so an edit asked to "detour around Park St & Regent St" was listed as
"... (edit: avoid Park St &amp; Regent St)".
"""
from routes import preview, service
from routes.gpx_out import write_track

CAPITOL_TO_MONONA = [(43.0747, -89.3842, 263.0), (43.0735, -89.3826, 261.0)]
DESC = "0.1 mi, 2 ft (edit: avoid Park St & Regent St <east>)"


def test_a_saved_description_comes_back_as_written(tmp_path):
    path = str(tmp_path / "route.gpx")
    write_track(CAPITOL_TO_MONONA, "Park & Ride loop", DESC, path)
    assert preview._parse_desc(path) == DESC
    assert service._route_row(path)["label"] == f"Park & Ride loop - {DESC}"
