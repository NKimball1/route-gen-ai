"""A file named only at the document level keeps that name.

Some exporters leave the track itself unnamed and name the file: GPX 1.1
in <metadata><name>, GPX 1.0 in a <name> right under <gpx>. Upload read
only the track's name, so those rides came back named after the file
("COURSE_8812") instead.
"""
from routes.gpx_in import track_name

SEG = '<trkseg><trkpt lat="43.0747" lon="-89.3842"/><trkpt lat="43.0735" lon="-89.3826"/></trkseg>'


def gpx11(inner: str) -> str:
    return f'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">{inner}</gpx>'


def test_a_gpx_1_1_file_named_in_its_metadata():
    assert track_name(gpx11(f"<metadata><name>Lake Loop</name></metadata><trk>{SEG}</trk>")) == "Lake Loop"


def test_a_gpx_1_0_file_named_at_the_top():
    text = (f'<gpx version="1.0" xmlns="http://www.topografix.com/GPX/1/0">'
            f"<name>Lake Loop</name><trk>{SEG}</trk></gpx>")
    assert track_name(text) == "Lake Loop"


def test_the_tracks_own_name_wins():
    text = gpx11(f"<metadata><name>Export 2026-12-10</name></metadata>"
                 f"<trk><name>Lake Loop</name>{SEG}</trk>")
    assert track_name(text) == "Lake Loop"


def test_a_blank_track_name_falls_back_to_the_files():
    text = gpx11(f"<metadata><name>Lake Loop</name></metadata><trk><name> </name>{SEG}</trk>")
    assert track_name(text) == "Lake Loop"


def test_no_name_anywhere_is_none():
    assert track_name(gpx11(f"<metadata><desc>x</desc></metadata><trk>{SEG}</trk>")) is None


def test_a_waypoints_name_is_not_the_files():
    text = gpx11(f'<wpt lat="43.0747" lon="-89.3842"><name>Capitol</name></wpt><trk>{SEG}</trk>')
    assert track_name(text) is None


RTE = '<rtept lat="43.0747" lon="-89.3842"/><rtept lat="43.0735" lon="-89.3826"/>'


def test_the_name_is_the_drawn_tracks_not_the_route_before_it():
    # GPX 1.1 orders <rte> before <trk>; upload draws the track, so it names
    # the ride after the track too (it took the planned route's name)
    text = gpx11(f"<rte><name>Planned</name>{RTE}</rte><trk><name>Lake Loop</name>{SEG}</trk>")
    assert track_name(text) == "Lake Loop"


def test_a_route_alone_is_named_after_itself():
    assert track_name(gpx11(f"<rte><name>Lake Loop</name>{RTE}</rte>")) == "Lake Loop"


def test_an_empty_track_doesnt_name_the_route_that_is_drawn():
    text = gpx11(f"<trk><name>Empty</name></trk><rte><name>Lake Loop</name>{RTE}</rte>")
    assert track_name(text) == "Lake Loop"
