"""Read GPX XML without inventing connections between separate tracks."""
import codecs
import math
import re
import xml.etree.ElementTree as ET

from routes.despur import _hav_m
from routes.spec import Track

# Consecutive segments whose ends are this close are the same point
# written twice (rounding); the duplicate is dropped.
SEGMENT_DUPLICATE_M = 1.0
# Device recordings split a ride into segments at every pause or GPS
# dropout, leaving real gaps (tens of meters to a couple of km). Those are
# one ride. A bigger jump means separate rides in one file, which the rider
# must split rather than have us draw a line across the map.
SEGMENT_JOIN_MAX_GAP_M = 2000.0
# A recording that stays this close to its first point never went anywhere:
# an indoor ride, or a device left running. GPS wanders a few meters at rest.
STANDSTILL_M = 20.0
_DECLARED_ENCODING = re.compile(rb"""\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._-]+)""")
_NOT_GPX = "That file isn't a GPX we can read. Export the ride as GPX and use that instead."
_DAMAGED = "That GPX file is damaged or cut short. Export or download it again and use the new copy."
# Other XML formats riders have on hand, by root element: Garmin Connect and
# TrainingPeaks export TCX, Google My Maps and Earth export KML.
_OTHER_FORMATS = {"TrainingCenterDatabase": "TCX", "kml": "KML"}


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _number(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def decode_gpx(data: bytes) -> str:
    """Text of an uploaded file, in the encoding it is really in: UTF-16 by
    its byte-order mark, UTF-8 if it is valid UTF-8 (whatever a stale
    declaration claims), otherwise what its XML declaration says. A file
    that is none of these raises ValueError in words a rider can act on."""
    if data[8:12] == b".FIT":
        raise ValueError("That's a FIT file. Export the ride as GPX and use that instead.")
    if data.startswith((b"PK\x03\x04", b"\x1f\x8b")):   # zip, gzip (Strava's .gpx.gz)
        raise ValueError("That file is compressed (.zip or .gz). Unzip it and upload the .gpx inside.")
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return data.decode("utf-16")
        try:
            return data.decode("utf-8-sig")
        except UnicodeError:
            declared = _DECLARED_ENCODING.match(data[:200])
            if declared is None:
                raise ValueError(_NOT_GPX) from None
            return data.decode(declared.group(1).decode("ascii"))
    except (UnicodeError, LookupError):
        raise ValueError(_NOT_GPX) from None


def never_moves(points: Track) -> bool:
    """Whether every point is in one place. Measured from the first point,
    not along the track: GPS wander at a standstill adds up to miles."""
    return all(_hav_m(points[0], point) <= STANDSTILL_M for point in points)


def track_name(text: str) -> str | None:
    """The drawn track's (or route's) <name>: what Garmin calls the course.
    Unnamed, the file's own name stands in -- GPX 1.1 keeps it in
    <metadata>, GPX 1.0 right under <gpx>. None when there is neither or
    the file can't be read."""
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    def own_name(node: ET.Element) -> str | None:
        name = next((child.text for child in node if _tag(child) == "name"), None)
        return name.strip() if name and name.strip() else None

    # the one parse_gpx_text draws: a track with points wins over a route
    # (GPX 1.1 puts <rte> first), and a route over an empty track
    tracks = [node for node in root.iter() if _tag(node) == "trk"]
    routes = [node for node in root.iter() if _tag(node) == "rte"]
    drawn = next((t for t in tracks if any(_tag(p) == "trkpt" for p in t.iter())), None)
    if drawn is None:   # (an Element with no children is falsy: no `or` here)
        drawn = routes[0] if routes else tracks[0] if tracks else None
    return ((own_name(drawn) if drawn is not None else None) or own_name(root)
            or next((own_name(child) for child in root if _tag(child) == "metadata"), None))


def parse_gpx_text(text: str, *, strict: bool = False) -> Track:
    """Read namespaced tracks/routes and legacy point fragments.

    Segments of one recording are joined across pause/dropout gaps up to
    SEGMENT_JOIN_MAX_GAP_M; anything farther apart is refused as separate
    rides. When a file carries both a track and a route (some exporters
    write the same ride twice), the track wins. DTDs/entities are never
    accepted. Strict
    upload mode also refuses invalid points instead of bridging over them,
    and says when the file is damaged, or is TCX or KML instead.
    """
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("GPX documents containing DTDs or entities are not supported.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        try:
            root = ET.fromstring("<gpx>" + text + "</gpx>")
        except ET.ParseError:
            if strict:
                raise ValueError(_DAMAGED if "<gpx" in text else _NOT_GPX) from None
            return []
    other = _OTHER_FORMATS.get(_tag(root))
    if strict and other:
        raise ValueError(f"That's a {other} file. Export the ride as GPX and use that instead.")
    containers = [node for node in root.iter() if _tag(node) == "trkseg"
                  and any(_tag(n) == "trkpt" for n in node.iter())]
    if not containers:
        containers = [node for node in root.iter() if _tag(node) == "rte"]
    if not containers:
        containers = [root]
    points: Track = []
    for container in containers:
        segment: Track = []
        for node in container.iter():
            if _tag(node) not in ("trkpt", "rtept"):
                continue
            lat, lon = _number(node.get("lat")), _number(node.get("lon"))
            if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
                if strict:
                    raise ValueError("The GPX contains an invalid coordinate; repair it before uploading.")
                continue
            elevation = next((_number(child.text) for child in node
                              if _tag(child) == "ele"), None)
            segment.append((lat, lon, elevation))
        if points and segment:
            gap = _hav_m(points[-1], segment[0])
            if gap > SEGMENT_JOIN_MAX_GAP_M:
                raise ValueError(
                    f"This GPX contains separate rides ({gap / 1000:.1f} km "
                    "apart). Export one continuous route before uploading.")
            if gap <= SEGMENT_DUPLICATE_M:
                segment = segment[1:]
        points.extend(segment)
    if strict and not points and any(_tag(node) == "wpt" for node in root.iter()):
        raise ValueError("That GPX only marks places (waypoints), with no track or route "
                         "between them. Export the route or ride itself as GPX.")
    return points
