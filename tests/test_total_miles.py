"""A length edit never lands further from the miles asked for than the ride was.

"Make it 24.4 miles total", asked of a ride that already was, came out as a
0.02 mile trim, and the smallest cut on offer took off 1.3 miles: the rider
got 23.1. The ones that added next to nothing saved a copy.
A change that small is now turned down with the nearest one on offer.
"""
import re

import pytest

from routes import service, storage
from routes.editing import _cum
from routes.gpx_out import write_track
from routes.preview import _parse_gpx
from routes.spec import METERS_PER_MILE
from tests.test_edit_router_dies import TRACK, edit
from tests.test_service_honesty import _install_parse, _parse, _router_up

LONG = [(43.07 + (la - 43.07) * 6, lo, e) for la, lo, e in TRACK]
MILES = _cum(LONG)[-1] / METERS_PER_MILE      # 24.41


class Straight:
    """Straight roads everywhere, or with `detour` set, ones that go round."""
    def __init__(self):
        self.legs, self.detour = 0, 0.0

    def route(self, waypoints, avoid=None, protect=None):
        self.legs += 1
        if self.detour:
            a, b = waypoints[0], waypoints[-1]
            waypoints = [a, (a[0], a[1] - self.detour), b]
        points = [(a[0] + (b[0] - a[0]) * k / 20, a[1] + (b[1] - a[1]) * k / 20, 260.0)
                  for a, b in zip(waypoints, waypoints[1:]) for k in range(21)]
        return {"points": points, "distance_m": _cum(points)[-1], "ascent_m": 0.0}


@pytest.fixture
def total(monkeypatch, tmp_path):
    router = Straight()
    route = storage.artifact_path(str(tmp_path), "ride")
    write_track(LONG, "Ride", "24 mi", route)
    storage.publish(route, str(tmp_path))
    _router_up(monkeypatch)
    monkeypatch.setattr("routes.providers.BRouterProvider.route",
                        lambda self, *a, **kw: router.route(*a, **kw))

    def go(miles=None, detour=0.0, **request):
        router.detour = detour
        _install_parse(monkeypatch, _parse(request_type="edit_route", address=None, route=None,
                                           edit=edit(target_miles=miles, **request)))
        result = service.handle_request("make it", workdir=str(tmp_path))
        return result, storage.current_route(str(tmp_path)) != route, router.legs
    return go


def length(result):
    return _cum(_parse_gpx(result["candidates"][0]["gpx"]))[-1] / METERS_PER_MILE


@pytest.mark.parametrize("off", [0, 0.02, -0.02])
def test_a_ride_already_that_long_is_left_alone(total, off):
    result, saved, legs = total(MILES + off)
    assert "already 24.4 miles" in result["summary"] and result["ok"] is False
    assert not saved and legs == 0


OFFER = re.compile(r"closest option found is ([\d.]+) miles (longer|shorter) \(([\d.]+) mi in all\)")


@pytest.mark.parametrize("off, detour", [(-0.1, 0), (0.1, 0.12)], ids=["shorten", "extend"])
def test_a_small_change_that_only_comes_big_is_offered_not_made(total, off, detour):
    result, saved, _ = total(MILES + off, detour)
    assert not saved and result["ok"] is False and "unchanged" in result["summary"]
    miles, way, in_all = OFFER.search(result["summary"]).groups()
    assert way == ("longer" if off > 0 else "shorter") and float(miles) >= 0.2
    assert abs(MILES + (1 if off > 0 else -1) * float(miles) - float(in_all)) <= 0.11

    # and asking for what it offered gets it
    result, saved, _ = total(float(in_all), detour)
    assert saved and result["ok"] is True
    assert abs(length(result) - float(in_all)) < 0.15 * float(miles) + 0.1


@pytest.mark.parametrize("target", [20, 28])
def test_a_real_change_of_length_still_happens(total, target):
    result, saved, _ = total(target)
    assert saved
    assert abs(length(result) - target) < 1


@pytest.mark.parametrize("miles", [23, 40], ids=["nearly all of it", "more than there is"])
def test_cutting_nearly_the_whole_ride_says_why_not(total, miles):
    result, saved, legs = total(mode="shorten", miles_delta=miles)
    summary = result["summary"]
    assert not saved and legs == 0 and "unchanged" in summary
    assert f"{miles} miles" in summary and "24.4 miles now" in summary and "1.9" in summary
    assert "good way" not in summary


def test_cutting_most_of_the_ride_is_still_allowed(total):
    _, saved, legs = total(mode="shorten", miles_delta=15)
    assert saved and legs
