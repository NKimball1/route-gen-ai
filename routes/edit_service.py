"""Application-level route editing; CLI and web share this implementation."""
import os
from routes.editing import (MIN_SHORTENED_M, _cum, anchor_at, connect_from, detour_around, extend_route,
                            is_at, is_connected, move_endpoint, route_via, route_via_chain, shorten_route)
from routes.geocode import geocode_flexible
from routes.gpx_out import write_track
from routes.preview import _parse_gpx, build_preview
from routes.providers import BRouterProvider
from routes.spec import METERS_PER_FOOT, METERS_PER_MILE, LatLon, Outcome, Track
from routes.storage import (artifact_path, record_parent, select_route, transaction, note_outcome,
                            route_title)
from routes.geometry import waypoints_in_order, segment_projection
from routes.policy import (WAYPOINT_TOLERANCE_M, ROAD_LOOKUP_RADIUS_M,
                           AVOID_ROAD_TOLERANCE_M)

OUT_DIR: str = os.path.join("output", "routes")
# Via edits need room to leave and rejoin the route around the target.
VIA_BUFFER_MIN_M: float = 1200.0
# A via edit has to bring the ride at least this much nearer to a place.
NEARER_M: float = 5.0
# Place lookups are biased to the route's neighborhood: bbox padded by
# these degrees (~15 km at Midwest latitudes).
NEAR_MARGIN_LAT_DEG: float = 0.15
NEAR_MARGIN_LON_DEG: float = 0.2
ROUTER_DIED_MSG: str = (
    "The routing server stopped responding partway through this edit, so the "
    "route is unchanged. Nothing is wrong with your request — try it again "
    "once the server is back.")


def normalize_places(place: str | None, places: list[str] | None
                     ) -> tuple[str | None, list[str] | None]:
    """The parser may put a LONE place in the `places` list ('go through
    Olbrich Park' -> places=[...], place=None). One place is one place,
    whichever field it arrived in."""
    places = [p for p in (places or []) if p and p.strip()]
    if not place and len(places) == 1:
        return places[0], None
    return place, (places or None)


def run_edit(route_path: str, place: str | None = None,
             radius_m: float = 1000.0, mode: str = "avoid",
             profile: str | None = None, out_dir: str = OUT_DIR,
             miles_delta: float | None = None,
             connect_return: bool = False,
             places: list[str] | None = None
             ) -> tuple[str | None, str, Outcome]:
    provider = BRouterProvider(profile=profile)
    with transaction(out_dir):
        out, message, ok = _run_edit(route_path, place, radius_m, mode, provider, out_dir,
                                     miles_delta, connect_return, places)
    # every mode reads a leg that never came back as "no way through there"
    if out is None and getattr(provider, "unreachable", False):
        message = ROUTER_DIED_MSG
    return out, message, ok


def _edit_name(route_path: str) -> str:
    """The ride's own name plus " edit", once: Garmin shows it as the
    course name, and the file's name carries storage ids."""
    name = route_title(route_path)
    return name if name.endswith(" edit") else f"{name} edit"


def _nearest_m(points: Track, place: LatLon) -> float:
    return min(segment_projection(place, a, b)[0] for a, b in zip(points, points[1:]))


def _already_passes(before: Track, after: Track, places: list[LatLon]) -> bool:
    """Whether the ride already visited these places, in order, and the
    rerouted one gets no nearer to any of them. Being close isn't enough:
    a bike path can run 20 m beside the road the rider wants off."""
    return (waypoints_in_order(before, places, WAYPOINT_TOLERANCE_M)
            and all(_nearest_m(before, p) - _nearest_m(after, p) < NEARER_M for p in places))


def _miles_change(mode: str, miles: float) -> str:
    """'1.5 miles longer', the way the rider would say it."""
    amount = f"{miles:.1f}".removesuffix(".0")
    return (f"{amount} {'mile' if amount == '1' else 'miles'} "
            f"{'longer' if mode == 'extend' else 'shorter'}")


def _run_edit(route_path: str, place: str | None,
              radius_m: float, mode: str,
              provider: BRouterProvider, out_dir: str,
              miles_delta: float | None,
              connect_return: bool,
              places: list[str] | None
              ) -> tuple[str | None, str, Outcome]:
    """Edit route_path. Modes: avoid, via, extend, shorten, move_start,
    move_end, anchor, connect. Returns (new GPX path or None, a
    human-readable outcome message, ok: True | "partial" | False).
    Avoid edits VERIFY the outcome: the final route is measured against
    the zone rather than trusting that every section rerouted."""
    place, places = normalize_places(place, places)
    try:
        points = _parse_gpx(route_path)
    except ValueError as error:   # not GPX, or GPX this app refuses
        return None, f"Couldn't read the route file ({route_path}): {error}", False
    if not points:
        return None, f"Couldn't read the route file ({route_path}).", False

    # bias place lookups to the route's own neighborhood (~15 km margin)
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    near = (min(lats) - NEAR_MARGIN_LAT_DEG,
            min(lons) - NEAR_MARGIN_LON_DEG,
            max(lats) + NEAR_MARGIN_LAT_DEG,
            max(lons) + NEAR_MARGIN_LON_DEG)

    skipped: list[str] = []
    names: list[str] = []
    if mode in ("extend", "shorten"):
        if not miles_delta or miles_delta <= 0:
            return None, "How much longer/shorter? Give a number of miles.", False
        meters = miles_delta * METERS_PER_MILE
        place = _miles_change(mode, miles_delta)
        length = _cum(points)[-1]
        if mode == "shorten" and length - meters < MIN_SHORTENED_M:
            return None, (f"Making it {place} would leave almost no ride: it's "
                          f"{length / METERS_PER_MILE:.1f} miles now, and edits "
                          f"stop at about {MIN_SHORTENED_M / METERS_PER_MILE:.1f}. "
                          "The route is unchanged."), False
        print(f"Making it about {place}")
        if mode == "extend":
            result = extend_route(points, meters, provider)
        else:
            result = shorten_route(points, meters, provider)
        if result is None:
            return None, (f"Couldn't find a good way to {mode} this route "
                          "by that much — it's unchanged."), False
        moved = abs(result.distance_m - length)
        if moved >= 2 * meters:     # further from what was asked than the ride is now
            return None, (f"Couldn't make it just {place}: the closest option found is "
                          f"{_miles_change(mode, moved / METERS_PER_MILE)} "
                          f"({result.distance_m / METERS_PER_MILE:.1f} mi in all). The route is "
                          "unchanged — ask for that if it suits you."), False
    elif mode == "via" and places and len(places) > 1:
        targets = []
        for p in places:
            try:
                zlat, zlon, zname = geocode_flexible(p, near=near)
                print(f"Waypoint: {zname}")
                targets.append((zlat, zlon))
                names.append(p)
            except ValueError:
                skipped.append(p)
        if not targets:
            return None, ("Couldn't locate any of those places near the "
                          f"route ({', '.join(places)}) — try road names "
                          "plus the city, or landmarks."), False
        result = route_via_chain(points, targets, provider,
                                 buffer_m=max(radius_m, VIA_BUFFER_MIN_M))
        if result is None:
            return None, ("Couldn't route through those places — the "
                          "route is unchanged."), False
        place = " + ".join(names)
    else:
        if not place:
            return None, "That edit needs a place or address.", False
        try:
            zlat, zlon, zname = geocode_flexible(place, near=near)
        except ValueError as e:
            return None, (f"Couldn't find {place!r} near your route "
                          f"({e}). The route is unchanged."), False
        if mode == "via":
            print(f"Routing through: {zname}")
            result = route_via(points, (zlat, zlon),
                               provider, buffer_m=max(radius_m, VIA_BUFFER_MIN_M))
            if result is None:
                return None, (f"Couldn't splice the route through "
                              f"{place!r} — it's unchanged."), False
        elif mode in ("move_start", "move_end"):
            where = "start" if mode == "move_start" else "end"
            if is_at(points[0 if where == "start" else -1], (zlat, zlon)):
                return None, f"The ride already {where}s there — nothing to change.", False
            print(f"Moving the {where} to: {zname}")
            result = move_endpoint(points, (zlat, zlon), provider, at=where)
            if result is None:
                return None, (f"Couldn't move the {where} there — the "
                              "route is unchanged."), False
        elif mode == "anchor":
            print(f"Making it a round trip from: {zname}")
            result = anchor_at(points, (zlat, zlon), provider)
            if result is None:
                return None, ("The ride already starts and ends there — "
                              "nothing to change."), False
        elif mode == "connect":
            if is_connected(points, (zlat, zlon), connect_return):
                ends = "starts and ends" if connect_return else "starts"
                return None, f"The ride already {ends} there — nothing to change.", False
            print(f"Connecting from: {zname}"
                  + (" (and back at the end)" if connect_return else ""))
            result = connect_from(points, (zlat, zlon), provider,
                                  with_return=connect_return)
            if result is None:
                return None, ("Couldn't route between there and the ride — "
                              "the route is unchanged."), False
        else:
            # a named ROAD is a line — try its real OSM geometry first, so
            # 'avoid Whitney Way' guards the road, not one point on it
            from routes.road_avoid import (MIN_RIDING_RUN_M, detour_around_road,
                                           fetch_road, looks_like_road,
                                           on_road_meters)
            # only road-like names get road mode: 'Pheasant Branch
            # Conservancy' must not match 'Pheasant Branch Road' by regex
            road_ways = (fetch_road(place.split(",")[0], zlat, zlon, ROAD_LOOKUP_RADIUS_M)
                         if looks_like_road(place) else [])
            if looks_like_road(place) and not road_ways:
                return None, f"Cannot verify avoidance of {place!r}: road geometry is unavailable. The route is unchanged.", False
            road_result = None
            before_m = 0.0
            if road_ways:
                before_m = on_road_meters(points, road_ways)
                # under MIN_RIDING_RUN_M is an intersection crossing, which
                # can measure ~2x the centerline band; riding it is more
                if before_m >= MIN_RIDING_RUN_M:
                    print(f"Avoiding the road itself: {zname} "
                          f"(riding {before_m / METERS_PER_MILE:.1f} mi along it)")
                    road_result = detour_around_road(points, road_ways,
                                                     provider)
            if road_result is not None:
                result = road_result
                result.road_mode = True
                after_m = on_road_meters(result.points, road_ways)
                result.fail_reason = result.fail_reason or ""
                if after_m <= AVOID_ROAD_TOLERANCE_M:
                    print("  verified: no longer rides along it")
                else:
                    result.failed_detours = max(result.failed_detours, 1)
                    result.fail_reason = (f"still rides "
                                          f"{after_m / METERS_PER_MILE:.1f} mi of it")
            elif road_ways and before_m < MIN_RIDING_RUN_M:
                return None, (f"The route only crosses {place!r}; it doesn't "
                              "ride along it, so there is nothing to avoid. "
                              "The route is unchanged."), False
            elif road_ways:
                return None, f"Could not find a verified road detour around {place!r}; the route is unchanged.", False
            else:
                print(f"Detouring around: {zname} (r={radius_m:.0f} m)")
                result = detour_around(points, (zlat, zlon, radius_m),
                                       provider)
            if (result is not None and result.detours == 0
                    and result.failed_detours > 0):
                return None, (f"Couldn't avoid {place!r}: "
                              f"{result.fail_reason}. The route is "
                              "unchanged."), False
            if result is None:
                return None, (f"The route never passes through {place!r} — "
                              "nothing to change."), False

    if mode == "via":
        requested = targets if places and len(places) > 1 else [(zlat, zlon)]
        if _already_passes(points, result.points, requested):
            message = f"The ride already goes past {' and '.join(names or [str(place)])} — nothing to change."
            if skipped:
                message += f" Couldn't locate and skipped: {', '.join(skipped)}."
            return None, message, False
        if not waypoints_in_order(result.points, requested, WAYPOINT_TOLERANCE_M):
            result.warnings.append("The routed geometry did not visit every requested waypoint in order.")

    os.makedirs(out_dir, exist_ok=True)
    base = os.path.basename(route_path).rsplit(".", 1)[0]
    base = base.split("_edit")[0]
    out_path = artifact_path(out_dir, f"{base}_edit")

    verbs = {"via": "via", "avoid": "around", "extend": "",
             "shorten": "", "move_start": "start at",
             "move_end": "end at", "connect": "connect",
             "anchor": "round trip from"}
    change = f"{verbs.get(mode, mode)} {place}".strip()
    desc = (f"{result.distance_m / METERS_PER_MILE:.1f} mi, "
            f"{result.ascent_m / METERS_PER_FOOT:.0f} ft "
            f"(edit: {change})")
    write_track(result.points, _edit_name(route_path), desc, out_path)
    record_parent(out_path, route_path)
    build_preview([out_path, route_path], os.path.splitext(out_path)[0] + ".html")
    select_route(out_path, out_dir)
    note_outcome(out_dir, True)

    delta = result.added_m - result.removed_m
    print(f"Replaced {result.removed_m / METERS_PER_MILE:.1f} mi with "
          f"{result.added_m / METERS_PER_MILE:.1f} mi across "
          f"{result.detours} detour(s) ({delta / METERS_PER_MILE:+.1f} mi)")
    print(f"Edited route: {result.distance_m / METERS_PER_MILE:.1f} mi, "
          f"{result.ascent_m / METERS_PER_FOOT:.0f} ft, "
          f"{result.overlap_frac:.0%} repeat -> {out_path}")
    message = (f"Done — {change}: now "
               f"{result.distance_m / METERS_PER_MILE:.1f} mi "
               f"({delta / METERS_PER_MILE:+.1f} mi).")
    ok: Outcome = True
    if skipped:
        message += f" Couldn't locate and skipped: {', '.join(skipped)}."
        ok = "partial"
    if result.failed_detours:
        if getattr(provider, "unreachable", False):
            # not the roads' fault; asking again reroutes what's left
            result.fail_reason = ("the routing server stopped responding — "
                                  "ask again once it's back")
        message = (f"Partly done — rerouted {result.detours} section(s) "
                   f"around {place}, but {result.failed_detours} couldn't "
                   f"be ({result.fail_reason}). "
                   f"Now {result.distance_m / METERS_PER_MILE:.1f} mi.")
        ok = "partial"
    if mode == "avoid" and result.road_mode:
        # road mode verified itself by measuring on-road meters
        if ok is True:
            message += " Verified: no longer rides along it."
    elif mode == "avoid":
        # verify the OUTCOME: does the final route actually clear the zone?
        min_d = _nearest_m(result.points, (zlat, zlon))
        if min_d >= radius_m:
            if ok is True:
                message += " Verified clear of the area."
        elif ok is True:
            message = (f"Partly done — the route was rerouted but still "
                       f"passes within {min_d:.0f} m of {place}. "
                       f"Now {result.distance_m / METERS_PER_MILE:.1f} mi.")
            ok = "partial"
    if result.warnings:
        message = "Partly done — " + message.removeprefix("Done — ")
        message += " " + " ".join(result.warnings)
        if getattr(provider, "unreachable", False):
            # asking a saved "5 miles longer" again would add 5 more
            again = ("ask again once it's back to add the way home" if mode == "connect"
                     else "undo this and ask again once it's back")
            message += f" The routing server stopped responding — {again}."
        ok = "partial"
    return out_path, message, ok

