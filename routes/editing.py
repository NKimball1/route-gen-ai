"""Localized route editing: detour an existing route around a place,
keeping the rest untouched.

The riding loop this enables: generate -> ride/preview -> "find a way
around X" -> keep 95% of the route, splice a detour over the one bad spot.

Mechanics: find every contiguous stretch where the route passes within the
avoid-zone, back off a buffer on each side, ask the router for a fresh leg
between those points with a no-go circle over the zone, and splice.
"""
import math
from dataclasses import dataclass, field
from typing import Sequence

from routes.elevation import track_ascent
from routes.overlap import repeated_fraction
from routes.policy import EDIT_DISTANCE_TOLERANCE
from routes.spec import (METERS_PER_DEG_LAT, METERS_PER_DEG_LON_EQ,
                         METERS_PER_MILE, Coord, LatLon, NoGo, Router, Track)


# A via/waypoint target farther than this from the route is not an
# edit -- it's a different ride (route_via, chains, road mode agree).
MAX_TARGET_FROM_ROUTE_M: float = 8000.0
# An end of the ride this close to a place is already there: anchor_at and
# connect_from add no leg to it, and moving it there changes nothing.
ANCHOR_LEG_SKIP_M: float = 150.0
# A via chain whose waypoints span more than this fraction of the ride
# would replace most of it -- refused (ask one at a time instead).
VIA_CHAIN_MAX_SPAN_FRAC: float = 0.45
_NO_CLOSER = "  every option lands further from the miles asked for than the ride is now"


@dataclass
class EditResult:
    points: Track
    distance_m: float
    ascent_m: float
    overlap_frac: float
    detours: int
    removed_m: float        # route length replaced
    added_m: float          # detour length spliced in
    failed_detours: int = 0  # sections that could not be rerouted
    fail_reason: str = ""
    road_mode: bool = False  # avoided a road AS A LINE and self-verified
    warnings: list[str] = field(default_factory=list)


def _dist_m(a: Coord, b: Coord) -> float:
    dy = (a[0] - b[0]) * METERS_PER_DEG_LAT
    dx = (a[1] - b[1]) * METERS_PER_DEG_LON_EQ * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


def _cum(points: Sequence[Coord]) -> list[float]:
    """Cumulative distance (m) at each point; _cum(p)[-1] is the length."""
    out = [0.0]
    for k in range(1, len(points)):
        out.append(out[-1] + _dist_m(points[k - 1], points[k]))
    return out


def _result(points: Track, removed_m: float, added_m: float,
            detours: int = 1) -> EditResult:
    return EditResult(
        points=points, distance_m=_cum(points)[-1],
        ascent_m=track_ascent(points),
        overlap_frac=repeated_fraction(points),
        detours=detours, removed_m=removed_m, added_m=added_m)


def extend_route(points: Track, add_m: float, provider: Router,
                 anchor_span_m: float = 1500.0) -> EditResult | None:
    """Make the route ~add_m longer by bowing one section outward — the
    same trick loop synthesis uses, applied to an existing route. Tries a
    few spots/sides and keeps the best distance fit."""
    from routes.providers import _bearing, _destination

    cum = _cum(points)
    total = cum[-1]
    best: tuple[float, EditResult] | None = None  # (distance miss, result)
    for frac, side in ((0.5, 1), (0.5, -1), (0.32, 1), (0.68, -1)):
        i = next(k for k in range(len(points)) if cum[k] >= frac * total)
        a = next(k for k in range(i, -1, -1)
                 if cum[i] - cum[k] >= anchor_span_m or k == 0)
        b = next(k for k in range(i, len(points))
                 if cum[k] - cum[i] >= anchor_span_m or k == len(points) - 1)
        if b - a < 2:
            continue
        bearing = _bearing(points[a][:2], points[b][:2])
        mid = ((points[a][0] + points[b][0]) / 2,
               (points[a][1] + points[b][1]) / 2)
        r = add_m / 2 / 1.2
        for _ in range(4):
            ext = _destination(mid[0], mid[1], bearing + 90 * side, r)
            leg = provider.route([points[a][:2], ext, points[b][:2]])
            if leg is None:
                break
            new_pts = points[:a + 1] + leg["points"] + points[b:]
            gained = _cum(new_pts)[-1] - total
            if gained <= 0:
                # the bow replaced a winding section with something net
                # shorter (tight loops do this) — a BIGGER bow gains;
                # giving up here left 'make it longer' failing on loops
                r *= 2.5
                continue
            cand = (abs(gained - add_m),
                    _result(new_pts, cum[b] - cum[a], leg["distance_m"]))
            if best is None or cand[0] < best[0]:
                best = cand
            if abs(gained - add_m) <= 0.15 * add_m:
                break
            r *= max(0.3, min(3.0, add_m / gained))
    if best and best[0] >= add_m:
        print(_NO_CLOSER)
        return None
    if best and best[0] > EDIT_DISTANCE_TOLERANCE * add_m:
        best[1].warnings.append("The extension could not meet the requested distance.")
    return best[1] if best else None


def shorten_route(points: Track, cut_m: float,
                  provider: Router) -> EditResult | None:
    """Make the route ~cut_m shorter by bridging one section directly.
    Samples cut positions along the middle of the route, keeps the bridge
    whose result lands nearest the target length."""
    cum = _cum(points)
    total = cum[-1]
    target = total - cut_m
    if target < 3000:
        print("  that would leave almost no ride — not shortening")
        return None
    best: tuple[float, EditResult] | None = None  # (distance miss, result)
    n = len(points)
    starts = [next(k for k in range(n) if cum[k] >= f * total)
              for f in (0.1, 0.22, 0.34, 0.46, 0.58, 0.7)]
    for i in starts:
        # walk forward looking for the cut that saves ~cut_m; if the route
        # can't give that much from this anchor, keep the best partial —
        # "10 miles shorter" on a route that can only lose 6 should yield
        # the 6 with a note, not a refusal
        j = i
        best_j: int | None = None
        best_saved = 0.0
        while j < n - 1 and cum[j] < 0.9 * total:
            j += 1
            saved = (cum[j] - cum[i]) - 1.25 * _dist_m(points[i], points[j])
            if saved > best_saved:
                best_j, best_saved = j, saved
            if saved >= cut_m:
                break
        if best_j is None or best_saved < max(0.3 * cut_m, 400.0):
            continue
        j = best_j
        leg = provider.route([points[i][:2], points[j][:2]])
        if leg is None:
            continue
        new_pts = points[:i + 1] + leg["points"] + points[j:]
        new_total = _cum(new_pts)[-1]
        if new_total >= total:
            continue
        cand = (abs(new_total - target),
                _result(new_pts, cum[j] - cum[i], leg["distance_m"]))
        if best is None or cand[0] < best[0]:
            best = cand
    if best is None:
        return None
    if best[0] >= cut_m:
        print(_NO_CLOSER)
        return None
    achieved = total - best[1].distance_m
    if abs(achieved - cut_m) > EDIT_DISTANCE_TOLERANCE * cut_m:
        best[1].warnings.append("The shortening could not meet the requested distance.")
        print(f"  could only shorten by ~{achieved / METERS_PER_MILE:.1f} mi "
              f"(asked ~{cut_m / METERS_PER_MILE:.1f}) — the route has no bigger "
              "cuttable detour")
    return best[1]


def _is_loop(points: Track, tolerance_m: float = 250.0) -> bool:
    return _dist_m(points[0], points[-1]) <= tolerance_m


def move_endpoint(points: Track, target: LatLon, provider: Router,
                  at: str = "end") -> EditResult | None:
    """Make the ride start or end at target.

    Join the route where it passes NEAREST the target — a fixed anchor
    near the old start sent the new leg riding along the route's own
    corridor to reach it, re-riding the same stretch (field-reported
    backtracking). For a closed loop, rotate it so the ride begins/ends at
    the closest-approach point, then add one clean connecting leg; for an
    open route, drop the stretch before/after the join."""
    cum = _cum(points)
    total = cum[-1]

    if _is_loop(points):
        # rotate the loop so the join point is the seam
        j = min(range(len(points)), key=lambda k: _dist_m(points[k], target))
        rotated = points[j:] + points[1:j + 1]
        if at == "start":
            leg = provider.route([target, rotated[0][:2]])
            if leg is None:
                return None
            new_pts = leg["points"] + rotated
        else:
            leg = provider.route([rotated[-1][:2], target])
            if leg is None:
                return None
            new_pts = rotated + leg["points"]
        return _result(new_pts, 0.0, leg["distance_m"])

    if at == "start":
        # join at the closest approach within the first 60% of the ride
        limit = next(k for k in range(len(points)) if cum[k] >= 0.6 * total)
        j = min(range(limit + 1), key=lambda k: _dist_m(points[k], target))
        j = max(j, 1)
        leg = provider.route([target, points[j][:2]])
        if leg is None:
            return None
        return _result(leg["points"] + points[j:], cum[j], leg["distance_m"])

    lo = next(k for k in range(len(points)) if cum[k] >= 0.4 * total)
    j = min(range(lo, len(points)), key=lambda k: _dist_m(points[k], target))
    j = min(j, len(points) - 2)
    leg = provider.route([points[j][:2], target])
    if leg is None:
        return None
    return _result(points[:j + 1] + leg["points"], total - cum[j],
                   leg["distance_m"])


def route_via_chain(points: Track, targets: Sequence[LatLon],
                    provider: Router,
                    buffer_m: float = 1500.0) -> EditResult | None:
    """Reroute one section through SEVERAL waypoints ('through Greentree,
    past Exact Sciences, take the tunnel'): find where each target sits
    along the route, span them all with a buffer, and route the whole gap
    as one leg threading the targets in ride order."""
    if len(targets) == 1:
        return route_via(points, targets[0], provider, buffer_m)
    cum = _cum(points)
    total = cum[-1]

    def passes(t: LatLon) -> list[float]:
        """Every place the route comes near t (a ride can pass a spot
        twice — out and back): (cum_position, distance) per pass."""
        d = [_dist_m(p, t) for p in points]
        mind = min(d)
        if mind > MAX_TARGET_FROM_ROUTE_M:
            return []
        thresh = max(mind * 1.5, mind + 400.0)
        out: list[float] = []
        run: list[int] = []
        for k in range(len(points)):
            if d[k] <= thresh:
                run.append(k)
            elif run:
                best = min(run, key=lambda k: d[k])
                out.append(cum[best])
                run = []
        if run:
            out.append(cum[min(run, key=lambda k: d[k])])
        return out

    per_target: list[tuple[LatLon, list[float]]] = []
    for t in targets:
        p = passes(t)
        if not p:
            print("  a requested waypoint is too far from the route — route unchanged")
            return None
        per_target.append((t, p))
    if not per_target:
        print("  none of those places are near the route")
        return None

    # choose ONE pass per waypoint minimizing the edited span — matching
    # waypoints to opposite passes of an out-and-back once replaced 49 mi
    # of a ride with a 5 mi shortcut
    from itertools import product
    best_combo: tuple[float, ...] | None = None
    best_span: float | None = None
    for combo in product(*(p for _, p in per_target)):
        span = max(combo) - min(combo)
        if best_span is None or span < best_span:
            best_combo, best_span = combo, span
    assert best_combo is not None and best_span is not None  # per_target is non-empty
    if best_span > VIA_CHAIN_MAX_SPAN_FRAC * total:
        print(f"  those places span {best_span / total:.0%} of the ride — "
              "that edit would replace most of the route. Ask for them one "
              "at a time instead.")
        return None
    lo_cum, hi_cum = min(best_combo), max(best_combo)
    a = max(0, next(k for k in range(len(points)) if cum[k] >= lo_cum) - 1)
    while a > 0 and lo_cum - cum[a] < buffer_m:
        a -= 1
    b = min(len(points) - 1,
            next(k for k in range(len(points)) if cum[k] >= hi_cum))
    while b < len(points) - 1 and cum[b] - hi_cum < buffer_m:
        b += 1
    ordered = [t for t, _ in per_target]  # preserve the rider's stated order
    leg = provider.route([points[a][:2]] + ordered + [points[b][:2]],
                         protect=ordered)
    if leg is None:
        print("  could not route through those places — route unchanged")
        return None
    new_pts = points[:a + 1] + leg["points"] + points[b:]
    return _result(new_pts, cum[b] - cum[a], leg["distance_m"],
                   detours=len(ordered))


def anchor_at(points: Track, target: LatLon,
              provider: Router) -> EditResult | None:
    """Make the ride a round trip from target: start AND end there.

    Born from a field test where 'start from X and end at X' could only be
    parsed as move_start — leaving the rider stranded at the loop's old
    seam. Loops rotate to their closest approach and get a lead-in plus a
    ride-home leg; open routes get connected at both ends (dropping any
    stub before/after the joins)."""
    cum = _cum(points)
    total = cum[-1]
    rotated = False
    if _is_loop(points):
        j = min(range(len(points)), key=lambda k: _dist_m(points[k], target))
        body = points[j:] + points[1:j + 1]
        removed = 0.0
        # a loop that passes the target needs no new legs, but moving its
        # start there is still the change the rider asked for
        rotated = _dist_m(points[0], target) > ANCHOR_LEG_SKIP_M
    else:
        half = next(k for k in range(len(points)) if cum[k] >= 0.5 * total)
        j1 = min(range(half + 1), key=lambda k: _dist_m(points[k], target))
        j2 = min(range(half, len(points)),
                 key=lambda k: _dist_m(points[k], target))
        body = points[j1:j2 + 1]
        removed = cum[j1] + (total - cum[j2])
    added = 0.0
    if _dist_m(target, body[0]) > ANCHOR_LEG_SKIP_M:
        leg = provider.route([target, body[0][:2]])
        if leg is None:
            return None
        body = leg["points"] + body
        added += leg["distance_m"]
    if _dist_m(body[-1], target) > ANCHOR_LEG_SKIP_M:
        leg = provider.route([body[-1][:2], target])
        if leg is None:
            return None
        body = body + leg["points"]
        added += leg["distance_m"]
    if added == 0.0 and removed == 0.0 and not rotated:
        print("  the ride already starts and ends there — nothing to change")
        return None
    return _result(body, removed, added, detours=2)


def is_at(end: Coord, addr: LatLon) -> bool:
    """Whether an end of the ride is, near enough, already at addr."""
    return _dist_m(end, addr) <= ANCHOR_LEG_SKIP_M


def is_connected(points: Track, addr: LatLon, with_return: bool = False) -> bool:
    """Whether the ride already starts (and, with_return, ends) at addr."""
    ends = [points[0], points[-1]] if with_return else [points[0]]
    return all(is_at(end, addr) for end in ends)


def connect_from(points: Track, addr: LatLon, provider: Router,
                 with_return: bool = False) -> EditResult | None:
    """Prepend a leg from addr to the route's start ('ride there from my
    place'); optionally also append the leg home from the route's end. An
    end already at addr needs no leg; None when nothing could be added."""
    new_pts, added, detours = points, 0.0, 0
    warnings: list[str] = []
    if not is_connected(points, addr):
        leg_out = provider.route([addr, points[0][:2]])
        if leg_out is None:
            return None
        new_pts = leg_out["points"] + points
        added = leg_out["distance_m"]
        detours = 1
    if with_return and not is_at(points[-1], addr):
        leg_back = provider.route([points[-1][:2], addr])
        if leg_back is None and not detours:
            return None
        if leg_back is None:
            print("  could not route the return leg — added the outbound only")
            warnings.append("The return connection could not be routed; the ride does not finish at the requested address.")
        else:
            new_pts = new_pts + leg_back["points"]
            added += leg_back["distance_m"]
            detours += 1
    if not detours:
        return None
    result = _result(new_pts, 0.0, added, detours=detours)
    result.warnings = warnings
    return result


def route_via(points: Track, target: LatLon, provider: Router,
              buffer_m: float = 1500.0) -> EditResult | None:
    """Reroute the section of `points` nearest to `target` (lat, lon) so it
    passes THROUGH the target — 'go down the commuter path instead'. The
    fresh leg runs A -> target -> B where A/B sit buffer_m up- and
    down-route of the closest approach; the target is protected from
    despurring (riding out-and-back onto a path tip can be the point)."""
    tlat, tlon = target
    cum = _cum(points)
    dists = [_dist_m(p, (tlat, tlon)) for p in points]
    i = min(range(len(points)), key=lambda k: dists[k])
    if dists[i] > MAX_TARGET_FROM_ROUTE_M:
        print(f"  that place is {dists[i] / 1000:.1f} km from the route — "
              "too far to splice through; generate a fresh route instead")
        return None
    a = i
    while a > 0 and cum[i] - cum[a] < buffer_m:
        a -= 1
    b = i
    while b < len(points) - 1 and cum[b] - cum[i] < buffer_m:
        b += 1
    leg = provider.route([points[a][:2], (tlat, tlon), points[b][:2]],
                         protect=[(tlat, tlon)])
    if leg is None:
        print("  could not route through that place — leaving the route as is")
        return None
    new_points = points[:a + 1] + leg["points"] + points[b:]
    return EditResult(
        points=new_points,
        distance_m=_cum(new_points)[-1],
        ascent_m=track_ascent(new_points),
        overlap_frac=repeated_fraction(new_points),
        detours=1,
        removed_m=cum[b] - cum[a],
        added_m=leg["distance_m"],
    )


def detour_around(points: Track, zone: NoGo, provider: Router,
                  buffer_m: float = 700.0) -> EditResult | None:
    """Reroute every part of `points` that enters `zone` (lat, lon, radius_m).
    Returns None when the route never touches the zone."""
    zlat, zlon, zr = zone
    cum = _cum(points)
    inside = [_dist_m(p, (zlat, zlon)) <= zr for p in points]
    if not any(inside):
        return None

    # contiguous contact runs, then widen each by the buffer and merge overlaps
    runs: list[tuple[int, int]] = []   # (first, last) index inside the zone
    s: int | None = None
    for i, flag in enumerate(inside + [False]):
        if flag and s is None:
            s = i
        elif not flag and s is not None:
            runs.append((s, i - 1))
            s = None
    gaps: list[tuple[int, int]] = []   # runs widened by the buffer, merged
    for first, last in runs:
        a = first
        while a > 0 and cum[first] - cum[a] < buffer_m:
            a -= 1
        b = last
        while b < len(points) - 1 and cum[b] - cum[last] < buffer_m:
            b += 1
        if gaps and a <= gaps[-1][1]:
            gaps[-1] = (gaps[-1][0], b)
        else:
            gaps.append((a, b))

    new_points: Track = []
    cursor = 0
    removed = added = 0.0
    failed = 0
    fail_reason = ""
    for a, b in gaps:
        # a no-go circle must never swallow the leg's own endpoints — an
        # avoid zone ~1 km from the rider's home once enclosed the route's
        # end, the router 400'd, and the section was silently kept
        r_gap = min(zr + 100.0,
                    _dist_m(points[a], (zlat, zlon)) - 120.0,
                    _dist_m(points[b], (zlat, zlon)) - 120.0)
        if r_gap < 120.0:
            failed += 1
            fail_reason = ("the ride starts or ends practically on it — "
                           "that part can't be avoided")
            print(f"  section at {cum[a] / METERS_PER_MILE:.1f} mi begins/"
                  "ends inside the avoid area — keeping it")
            continue
        leg = provider.route([points[a][:2], points[b][:2]],
                             avoid=[(zlat, zlon, r_gap)])
        if leg is None:
            failed += 1
            fail_reason = "no way around it from that section"
            print(f"  detour leg failed at {cum[a] / METERS_PER_MILE:.1f} mi "
                  "— keeping the original section")
            continue
        new_points.extend(points[cursor:a + 1])
        new_points.extend(leg["points"])
        cursor = b
        removed += cum[b] - cum[a]
        added += leg["distance_m"]
    new_points.extend(points[cursor:])
    # all-failed still returns a result (detours=0, failed>0) so the caller
    # can distinguish "couldn't avoid it" from "route never goes there"
    if failed == len(gaps):
        print("  none of the affected sections could be rerouted")

    return EditResult(
        points=new_points,
        distance_m=_cum(new_points)[-1],
        ascent_m=track_ascent(new_points),
        overlap_frac=repeated_fraction(new_points),
        detours=len(gaps) - failed,
        removed_m=removed,
        added_m=added,
        failed_detours=failed,
        fail_reason=fail_reason,
    )
