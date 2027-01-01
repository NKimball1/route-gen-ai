"""Routing backends.

Two interchangeable providers so the composer is not tied to one API:

- BRouterProvider: public brouter.de server, no API key. BRouter only routes
  point-to-point, so we synthesize loops ourselves: place via-points on a
  circle through the start and route around them. Loop generation stays in
  our code, which means ANY point-to-point bike router (Valhalla, GraphHopper,
  a self-hosted ORS) can back it later.
- ORSProvider: openrouteservice's native round_trip generator. Needs a free
  API key in the ORS_API_KEY env var.

Both return RouteCandidate lists for the same RouteSpec.
"""
import math
import os
import re
import socket
import sys
import time
from typing import Callable, Sequence

import requests

from routes.despur import _hav_m, corridor_despur, despur
from routes.elevation import track_ascent
from routes.execution import checkpoint
from routes.geometry import waypoints_in_order
from routes.spec import (EARTH_RADIUS_M, METERS_PER_MILE, Coord, LatLon,
                         Leg, NoGo, RouteCandidate, RouteSpec, Track)


def _bearing(a: Coord, b: Coord) -> float:
    """Initial great-circle bearing from a to b, degrees."""
    phi1, phi2 = math.radians(a[0]), math.radians(b[0])
    dlam = math.radians(b[1] - a[1])
    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _destination(lat: float, lon: float, bearing_deg: float,
                 dist_m: float) -> LatLon:
    """Point reached from (lat, lon) after dist_m along bearing_deg (great circle)."""
    delta = dist_m / EARTH_RADIUS_M
    theta = math.radians(bearing_deg)
    phi1, lam1 = math.radians(lat), math.radians(lon)
    phi2 = math.asin(math.sin(phi1) * math.cos(delta)
                     + math.cos(phi1) * math.sin(delta) * math.cos(theta))
    lam2 = lam1 + math.atan2(math.sin(theta) * math.sin(delta) * math.cos(phi1),
                             math.cos(delta) - math.sin(phi1) * math.sin(phi2))
    return math.degrees(phi2), math.degrees(lam2)


# Spur trims larger than this get a log line -- smaller are routine.
NOTABLE_SPUR_M: float = 400.0

# OSM surface values a road bike at threshold power shouldn't be on.
UNPAVED_SURFACES: frozenset[str] = frozenset({
    "unpaved", "gravel", "fine_gravel", "compacted", "dirt", "earth", "ground",
    "grass", "sand", "mud", "pebblestone", "woodchips", "rock"})
PAVED_SURFACES: frozenset[str] = frozenset({
    "asphalt", "paved", "concrete", "concrete:plates", "paving_stones", "chipseal"})


def is_unpaved(way_tags: str) -> bool:
    """From a BRouter WayTags string. A farm track with no paved surface tag
    counts as unpaved; an untagged road or path does not (most are paved)."""
    m = re.search(r"surface=(\S+)", way_tags)
    surface = m.group(1) if m else None
    if surface in UNPAVED_SURFACES:
        return True
    return "highway=track" in way_tags and surface not in PAVED_SURFACES


# Road classes that carry real traffic. Tertiary (collectors) and smaller
# stay quiet enough for intervals; county highways tagged secondary don't.
BUSY_HIGHWAYS: frozenset[str] = frozenset({
    "secondary", "secondary_link", "primary", "primary_link",
    "trunk", "trunk_link", "motorway", "motorway_link"})


def is_busy(way_tags: str) -> bool:
    m = re.search(r"highway=(\S+)", way_tags)
    return m is not None and m.group(1) in BUSY_HIGHWAYS


# Paths and trails: a rider on one meets every road it crosses as a stop.
PATH_HIGHWAYS: frozenset[str] = frozenset({
    "cycleway", "path", "footway", "bridleway"})


def is_path(way_tags: str) -> bool:
    m = re.search(r"highway=(\S+)", way_tags)
    return m is not None and m.group(1) in PATH_HIGHWAYS


# A message row's coordinate names a route point to BRouter's 1e-6 degree
# rounding (~0.1 m); nearer than this is that point.
ROW_ON_POINT_M: float = 1.0


def _row_point(points: Track, lat: float, lon: float, start: int) -> int:
    """Index of the route point a message row's coordinate names, searching
    forward from `start` (rows come in route order, and a route may pass
    the same place twice): the first point on it, else the nearest."""
    best, best_d = start, math.inf
    for k in range(start, len(points)):
        d = _hav_m(points[k], (lat, lon))
        if d <= ROW_ON_POINT_M:
            return k
        if d < best_d:
            best, best_d = k, d
    return best


def _runs_to_polylines(points: Track,
                       runs: Sequence[tuple[int, int]]) -> list[list[LatLon]]:
    """Point-index ranges along `points` -> the polylines they cover."""
    out: list[list[LatLon]] = []
    for lo, hi in runs:
        piece = [(p[0], p[1]) for p in points[lo:hi + 1]]
        if len(piece) >= 2:
            out.append(piece)
    return out


def brouter_reachable(base_url: str, timeout_s: float = 1.0) -> bool:
    """Cheap liveness probe: a TCP connect to the routing server, no
    routing work. For health checks and a clear error before a job
    spends the user's rate-limit budget on a dead backend."""
    from urllib.parse import urlparse
    u = urlparse(base_url)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _too_busy(error: Exception) -> bool:
    """Whether BRouter dropped the request because it was overloaded. It
    answers 400, as it does for an impossible leg; only the text differs."""
    response = getattr(error, "response", None)
    return response is not None and "thread-priority-watchdog" in response.text


class BRouterProvider:
    name: str = "brouter"
    # Real roads wander, so a routed loop runs longer than the geometric circle
    # its waypoints sit on; shrink the circle by this factor to compensate.
    WINDING_FACTOR: float = 1.35
    VIA_POINTS: int = 3
    # Real roads run longer than the straight line to an outback turnaround.
    DETOUR_FACTOR: float = 1.3
    MAX_RESCALES: int = 2
    BUSY_WAIT_S: float = 2.0

    def __init__(self, profile: str | None = None) -> None:
        # Self-hosted instance when BROUTER_URL is set (e.g.
        # http://localhost:17777/brouter); public server otherwise.
        # Self-hosting removes rate limits and enables custom profiles.
        self.base_url: str = os.environ.get("BROUTER_URL",
                                            "https://brouter.de/brouter")
        # Default profile: our custom "fastbike-quiet" (county-highway-class
        # roads heavily penalized) on the self-hosted server; the stock
        # "fastbike-lowtraffic" on the public server, which lacks it.
        if profile is None:
            profile = ("fastbike-quiet" if "localhost" in self.base_url
                       else "fastbike-lowtraffic")
        self.profile: str = profile
        # Set when a leg failed because the server never answered, or was too
        # busy to, so the caller can tell "the router is down" from "nothing
        # met your constraints". Those two need different words to the user.
        self.unreachable: bool = False

    def _get(self, params: dict[str, str | int]) -> requests.Response:
        resp = requests.get(self.base_url, params=params, timeout=120)
        checkpoint()
        resp.raise_for_status()
        return resp

    def route(self, waypoints: Sequence[LatLon],
              avoid: Sequence[NoGo] | None = None,
              protect: Sequence[LatLon] | None = None) -> Leg | None:
        """Point-to-point request. Returns {points, distance_m, ascent_m,
        net_gain_m} with spurs already trimmed, or None on failure."""
        params: dict[str, str | int] = {
            "lonlats": "|".join(f"{p[1]:.6f},{p[0]:.6f}" for p in waypoints),
            "profile": self.profile,
            "alternativeidx": 0,
            "format": "geojson",
        }
        if avoid:
            params["nogos"] = "|".join(f"{a[1]:.6f},{a[0]:.6f},{a[2]:.0f}"
                                       for a in avoid)
        checkpoint()
        try:
            try:
                resp = self._get(params)
            except requests.HTTPError as e:
                # not after a retry has failed: piling on won't help it
                if self.unreachable or not _too_busy(e):
                    raise
                print("  The routing server is busy; trying once more.")
                time.sleep(self.BUSY_WAIT_S)
                checkpoint()
                resp = self._get(params)
            feature = resp.json()["features"][0]
        except (requests.ConnectionError, requests.Timeout):
            self.unreachable = True
            # the rider reads stdout (their job log); the operator, stderr
            print("  The routing server didn't answer.")
            print(f"ROUTING SERVER UNREACHABLE at {self.base_url} - "
                  "is BRouter running? (start_brouter.cmd)", file=sys.stderr)
            return None
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            print(f"brouter request failed: {e}", file=sys.stderr)
            if _too_busy(e):
                self.unreachable = True
                print("  The routing server is too busy right now.")
                return None
            # HTTPError's text carries the full URL; the rider gets the status
            response = getattr(e, "response", None)
            reason = f"HTTP {response.status_code}" if response is not None else type(e).__name__
            print(f"  brouter: request failed ({reason})")
            return None
        props = feature["properties"]
        points: Track = [(c[1], c[0], c[2] if len(c) > 2 else None)
                         for c in feature["geometry"]["coordinates"]]
        # Road-class accounting from BRouter's per-segment messages: distance
        # ridden on major highways (motorway/trunk/primary, links included).
        # Counted pre-trim, so a trimmed spur on a highway still counts —
        # conservative in the right direction.
        major_m = 0.0
        # Each message row covers the run of one way ENDING at its
        # coordinate, which is a point of the geometry; keep the unpaved,
        # busy and path runs as polylines so interval search can see them.
        # A run is located by those coordinates, not by summing Distances:
        # BRouter's whole-meter Distances drift from the geometry's own
        # length (10-20 m over 12-14 km, measured live), enough to drop the
        # point where a trail meets a road -- the crossing's own node.
        unpaved_runs: list[tuple[int, int]] = []
        busy_runs: list[tuple[int, int]] = []
        path_runs: list[tuple[int, int]] = []
        run_start = 0
        for row in props.get("messages", [])[1:]:
            d = float(row[3])
            run_end = _row_point(points, int(row[1]) / 1e6, int(row[0]) / 1e6, run_start)
            if len(row) > 9 and any(f"highway={h}" in row[9]
                                    for h in ("motorway", "trunk", "primary")):
                major_m += d
            if len(row) > 9 and is_unpaved(row[9]):
                unpaved_runs.append((run_start, run_end))
            if len(row) > 9 and is_busy(row[9]):
                busy_runs.append((run_start, run_end))
            if len(row) > 9 and is_path(row[9]):
                path_runs.append((run_start, run_end))
            run_start = run_end
        unpaved = _runs_to_polylines(points, unpaved_runs)
        busy = _runs_to_polylines(points, busy_runs)
        path = _runs_to_polylines(points, path_runs)
        # Cut out-and-back spur artifacts BEFORE distance/climb accounting, so
        # rescaling and ranking see the route as it would be ridden. The naive
        # spur-ascent estimate can overshoot the provider's filtered figure,
        # hence the clamp.
        points, spur_dist, spur_ascent = despur(points, protect=protect)
        # Second pass: corridor tendrils (out and back on not-quite-identical
        # geometry — parallel path, offset lanes) that exact matching misses.
        points, c_dist, c_ascent = corridor_despur(points, protect=protect)
        spur_dist += c_dist
        spur_ascent += c_ascent
        if spur_dist > NOTABLE_SPUR_M:
            print(f"  brouter: trimmed {spur_dist / METERS_PER_MILE:.1f} mi of "
                  f"out-and-back spurs")
        return {
            "points": points,
            "distance_m": float(props["track-length"]) - spur_dist,
            # Ascent from the final trimmed geometry, device-calibrated —
            # not BRouter's smoothed figure (reads ~40% low vs. RideWithGPS)
            # and immune to spur-subtraction artifacts.
            "ascent_m": track_ascent(points),
            "major_m": major_m,
            "unpaved": unpaved,
            "busy": busy,
            "path": path,
        }

    def candidates(self, spec: RouteSpec, lat: float, lon: float,
                   n: int = 6) -> list[RouteCandidate]:
        if spec.via:
            if spec.shape == "outback":
                leg = self.route([(lat, lon)] + spec.via, spec.avoid, protect=spec.via)
                if leg is None:
                    return []
                points = leg["points"] + leg["points"][-2::-1]
                return [RouteCandidate(self.name, "via outback", leg["distance_m"] * 2,
                                       track_ascent(points), shape="outback", points=points,
                                       major_m=leg["major_m"] * 2)]
            return self._via_candidates(spec, lat, lon, n)
        out: list[RouteCandidate] = []
        for i in range(n):
            bearing = 360.0 * i / n
            build: Callable[..., RouteCandidate | None]
            if spec.shape == "outback":
                build = lambda s=1.0: self._outback(spec, lat, lon, bearing, s)
            else:
                clockwise = i % 2 == 0
                build = lambda s=1.0: self._loop(spec, lat, lon, bearing, clockwise, s)
            cand, scale = build(), 1.0
            # Adaptive rescales while the routed length misses the target by
            # more than half the acceptance tolerance.
            for _ in range(self.MAX_RESCALES):
                if cand is None:
                    break
                error = abs(cand.distance_m - spec.distance_m) / spec.distance_m
                if error <= spec.distance_tolerance / 2:
                    break
                scale *= spec.distance_m / cand.distance_m
                retry = build(scale)
                if retry is None:
                    break
                cand = retry
            if cand is not None:
                out.append(cand)
        return out

    def _via_candidates(self, spec: RouteSpec, lat: float, lon: float,
                        n: int) -> list[RouteCandidate]:
        """Loops through user-required places, two ways:

        1. Plain bearing loops swept toward the vias — the most natural
           shapes; kept only when they pass through every via (each
           within its own tolerance: a town is an area, a cafe a point).
        2. Anchored cycles (start -> ordered vias -> start) with one
           leg bowed outward to reach the target distance — guaranteed to
           hit the vias, used when the natural loops don't.
        """
        from routes.overlap import repeated_fraction

        vias: list[LatLon] = [(v[0], v[1]) for v in spec.via]
        out: list[RouteCandidate] = []

        # 1: bearing loops aimed at the via centroid
        centroid = (sum(v[0] for v in vias) / len(vias),
                    sum(v[1] for v in vias) / len(vias))
        toward = _bearing((lat, lon), centroid)
        for offset in (-50, -15, 15, 50):
            cand = self._loop(spec, lat, lon, (toward + offset) % 360.0,
                              clockwise=offset > 0)
            if cand is None:
                continue
            error = abs(cand.distance_m - spec.distance_m) / spec.distance_m
            if error > spec.distance_tolerance / 2:
                retry = self._loop(spec, lat, lon, (toward + offset) % 360.0,
                                   clockwise=offset > 0,
                                   scale=spec.distance_m / cand.distance_m)
                if retry is not None:
                    cand = retry
            if waypoints_in_order(cand.points, vias, spec.via_tolerances()):
                cand.seed = f"sweep {cand.seed}"
                cand.overlap_frac = repeated_fraction(cand.points)
                cand.natural = True
                out.append(cand)
        if out:
            print(f"  {len(out)} natural loop(s) pass through all via places")

        # 2: anchored cycles with an adaptive extension bow
        orders = [vias]
        budget = max(2, n - len(out))
        for order in orders:
            anchors: list[LatLon] = [(lat, lon)] + order
            base = self.route(anchors + [(lat, lon)], spec.avoid, protect=vias)
            if base is None:
                continue
            base_dist = base["distance_m"]
            needed = spec.distance_m - base_dist
            if needed <= spec.distance_m * spec.distance_tolerance:
                base_cand = RouteCandidate(
                    provider=self.name, seed="via direct",
                    distance_m=base_dist, ascent_m=base["ascent_m"],
                    points=base["points"],
                    overlap_frac=repeated_fraction(base["points"]),
                    major_m=base["major_m"])
                out.append(base_cand)
                continue
            combos = [(li, side) for li in range(len(anchors))
                      for side in (1, -1)]
            for li, side in combos[:budget // len(orders) + 1]:
                a = anchors[li]
                b = anchors[(li + 1) % len(anchors)]
                mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                leg_bearing = _bearing(a, b)
                r = needed / 2 / 1.2
                bowed: RouteCandidate | None = None
                for _ in range(3):
                    ext = _destination(mid[0], mid[1],
                                       leg_bearing + 90 * side, r)
                    wps = anchors[:li + 1] + [ext] + anchors[li + 1:] + [(lat, lon)]
                    leg = self.route(wps, spec.avoid, protect=vias)
                    if leg is None:
                        break
                    bowed = RouteCandidate(
                        provider=self.name,
                        seed=f"via leg={li} side={'+' if side > 0 else '-'} "
                             f"r={r / METERS_PER_MILE:.1f}mi",
                        distance_m=leg["distance_m"], ascent_m=leg["ascent_m"],
                        points=leg["points"],
                        overlap_frac=repeated_fraction(leg["points"]),
                        major_m=leg["major_m"])
                    error = abs(bowed.distance_m - spec.distance_m) / spec.distance_m
                    added = bowed.distance_m - base_dist
                    if error <= spec.distance_tolerance / 2 or added <= 0:
                        break
                    r *= max(0.25, min(4.0, needed / added))
                if bowed is not None:
                    out.append(bowed)
        return out

    def _loop(self, spec: RouteSpec, lat: float, lon: float, bearing: float,
              clockwise: bool, scale: float = 1.0) -> RouteCandidate | None:
        radius = scale * spec.distance_m / self.WINDING_FACTOR / (2 * math.pi)
        center = _destination(lat, lon, bearing, radius)
        start_angle = (bearing + 180.0) % 360.0  # bearing from center back to start
        step = 360.0 / (self.VIA_POINTS + 1) * (1 if clockwise else -1)
        vias = [_destination(center[0], center[1], start_angle + step * (k + 1), radius)
                for k in range(self.VIA_POINTS)]
        leg = self.route([(lat, lon)] + vias + [(lat, lon)], spec.avoid)
        if leg is None:
            return None
        from routes.overlap import repeated_fraction
        return RouteCandidate(
            provider=self.name,
            seed=f"bearing={bearing:.0f} {'cw' if clockwise else 'ccw'} scale={scale:.2f}",
            distance_m=leg["distance_m"],
            ascent_m=leg["ascent_m"],
            points=leg["points"],
            overlap_frac=repeated_fraction(leg["points"]),
            major_m=leg["major_m"],
        )

    def _outback(self, spec: RouteSpec, lat: float, lon: float, bearing: float,
                 scale: float = 1.0) -> RouteCandidate | None:
        crow = scale * (spec.distance_m / 2) / self.DETOUR_FACTOR
        dest = _destination(lat, lon, bearing, crow)
        leg = self.route([(lat, lon), dest], spec.avoid)
        if leg is None:
            return None
        full_track = leg["points"] + leg["points"][-2::-1]
        return RouteCandidate(
            provider=self.name,
            seed=f"outback bearing={bearing:.0f} scale={scale:.2f}",
            distance_m=leg["distance_m"] * 2,
            ascent_m=track_ascent(full_track),
            points=full_track,
            shape="outback",
            major_m=leg["major_m"] * 2,
        )


class ORSProvider:
    name: str = "ors"
    BASE_URL: str = "https://api.openrouteservice.org/v2/directions/cycling-regular/geojson"

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key: str = api_key or os.environ.get("ORS_API_KEY", "")

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def candidates(self, spec: RouteSpec, lat: float, lon: float,
                   n: int = 6) -> list[RouteCandidate]:
        if spec.shape == "outback":
            print("  (ors: round_trip only generates loops; skipping outback)")
            return []
        if spec.avoid:
            print("  (ors: avoid zones not wired up for round_trip; skipping)")
            return []
        if spec.via:
            print("  (ors: round_trip cannot honor via places; skipping)")
            return []
        out: list[RouteCandidate] = []
        for seed in range(n):
            try:
                resp = requests.post(
                    self.BASE_URL,
                    json={
                        "coordinates": [[lon, lat]],
                        "options": {"round_trip": {
                            "length": spec.distance_m, "points": 4, "seed": seed}},
                        "elevation": True,
                    },
                    headers={"Authorization": self.api_key},
                    timeout=120,
                )
                resp.raise_for_status()
                feature = resp.json()["features"][0]
            except (requests.RequestException, KeyError, IndexError, ValueError) as e:
                print(f"  ors seed {seed}: failed ({e})")
                continue
            summary = feature["properties"]["summary"]
            points: Track = [(c[1], c[0], c[2] if len(c) > 2 else None)
                      for c in feature["geometry"]["coordinates"]]
            points, spur_dist, spur_ascent = despur(points)
            if spur_dist > NOTABLE_SPUR_M:
                print(f"  ors seed {seed}: trimmed "
                      f"{spur_dist / METERS_PER_MILE:.1f} mi of out-and-back spurs")
            from routes.overlap import repeated_fraction
            out.append(RouteCandidate(
                provider=self.name,
                seed=f"seed={seed}",
                overlap_frac=repeated_fraction(points),
                major_m=None,
                distance_m=float(summary["distance"]) - spur_dist,
                ascent_m=track_ascent(points),
                points=points,
            ))
        return out
