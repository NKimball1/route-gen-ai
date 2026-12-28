"""A length edit never lands further from the miles asked for than the ride was.

"Make it 24.4 miles total", asked of a ride that already was, came out as a
0.02 mile trim, and the smallest cut on offer took off 1.3 miles: the rider
got 23.1. The ones that added next to nothing saved a copy.
"""
import pytest

from routes import service, storage
from routes.editing import _cum, extend_route, shorten_route
from routes.gpx_out import write_track
from routes.preview import _parse_gpx
from routes.spec import METERS_PER_MILE
from tests.test_edit_router_dies import TRACK, edit
from tests.test_service_honesty import _install_parse, _parse, _router_up

LONG = [(43.07 + (la - 43.07) * 6, lo, e) for la, lo, e in TRACK]
MILES = _cum(LONG)[-1] / METERS_PER_MILE      # 24.41


class Straight:
    """Straight roads everywhere."""
    def __init__(self):
        self.legs = 0

    def route(self, waypoints, avoid=None, protect=None):
        self.legs += 1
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

    def go(miles):
        _install_parse(monkeypatch, _parse(request_type="edit_route", address=None, route=None,
                                           edit=edit(target_miles=miles)))
        result = service.handle_request("make it", workdir=str(tmp_path))
        return result, storage.current_route(str(tmp_path)) != route, router.legs
    return go


@pytest.mark.parametrize("off", [0, 0.02, -0.02])
def test_a_ride_already_that_long_is_left_alone(total, off):
    result, saved, legs = total(MILES + off)
    assert "already 24.4 miles" in result["summary"] and result["ok"] is False
    assert not saved and legs == 0


def test_a_small_trim_does_not_take_a_big_cut(total):
    result, saved, _ = total(MILES - 0.1)
    assert not saved and "unchanged" in result["summary"]


@pytest.mark.parametrize("target", [20, 28])
def test_a_real_change_of_length_still_happens(total, target):
    result, saved, _ = total(target)
    assert saved
    assert abs(_cum(_parse_gpx(result["candidates"][0]["gpx"]))[-1] / METERS_PER_MILE - target) < 1


class MilesRound(Straight):
    """The only way there is miles round."""
    def route(self, waypoints, avoid=None, protect=None):
        a, b = waypoints[0], waypoints[-1]
        return super().route([a, (a[0], a[1] - 0.12), b])


@pytest.mark.parametrize("change, router", [(shorten_route, Straight()), (extend_route, MilesRound())],
                         ids=["shorten", "extend"])
def test_an_edit_that_lands_further_off_is_not_an_answer(change, router):
    assert change(LONG, 0.1 * METERS_PER_MILE, router) is None
