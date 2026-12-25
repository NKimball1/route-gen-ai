"""Connecting a ride to where it already starts isn't an edit.

"Connect this to my place", asked of a ride that already leaves from there,
answered "Done - connect ...: now 4.1 mi (+0.0 mi)" and saved an identical
copy, so the next undo appeared to do nothing. Asking again after only the
way home had failed saved another copy each time it failed again.
"""
import pytest

from routes import edit_service, storage
from routes.editing import _cum
from routes.gpx_out import write_track

HOME = (43.0700, -89.3900)
OUT_AND_ON = [(round(43.0700 + i * 0.001, 3), -89.3900, 260.0) for i in range(30)]    # ends 3 km north
LOOP = OUT_AND_ON + [(43.0990 - i * 0.001, -89.3800, 260.0) for i in range(30)] + [(*HOME, 260.0)]


class Router:
    """Straight lines. BRouter answers a leg from a point to itself with
    0 m, so one that can't find the way still answers that."""
    def __init__(self, answers=True):
        self.answers, self.legs = answers, []

    def route(self, waypoints, avoid=None, protect=None):
        self.legs.append(waypoints)
        points = [(la, lo, 260.0) for la, lo in waypoints]
        if not self.answers and _cum(points)[-1] > 0:
            return None
        return {"points": points, "distance_m": _cum(points)[-1], "ascent_m": 0.0}


@pytest.fixture
def connect(monkeypatch, tmp_path):
    monkeypatch.setattr(edit_service, "geocode_flexible", lambda place, **kw: (*HOME, "home"))
    monkeypatch.setattr(edit_service, "build_preview", lambda *a: None)

    def go(track, router, back):
        monkeypatch.setattr(edit_service, "BRouterProvider", lambda **kw: router)
        route = storage.artifact_path(str(tmp_path), "ride")
        write_track(track, "Ride", "2 mi", route)
        storage.publish(route, str(tmp_path))
        out, message, ok = edit_service.run_edit(route, "home", mode="connect", connect_return=back,
                                                 out_dir=str(tmp_path))
        if out is None:
            assert ok is False and storage.current_route(str(tmp_path)) == route
        return out, message
    return go


@pytest.mark.parametrize("track, back, words", [
    (OUT_AND_ON, False, "already starts there"),
    (LOOP, False, "already starts there"),
    (LOOP, True, "already starts and ends there"),
], ids=["one way", "loop", "loop, and back"])
def test_a_ride_already_connected_is_left_alone(connect, track, back, words):
    router = Router()
    out, message = connect(track, router, back)
    assert out is None and words in message and router.legs == []


def test_only_the_missing_way_home_is_added(connect):
    router = Router()
    out, message = connect(OUT_AND_ON, router, True)
    assert out and message.startswith("Done")
    assert router.legs == [[OUT_AND_ON[-1][:2], HOME]]


def test_a_way_home_that_fails_again_saves_nothing(connect):
    out, message = connect(OUT_AND_ON, Router(answers=False), True)
    assert out is None and "Couldn't route" in message


def test_a_start_a_few_blocks_off_is_still_connected(connect):
    away = [(round(la + 0.004, 3), lo, e) for la, lo, e in OUT_AND_ON]     # 450 m up the road
    router = Router()
    out, _ = connect(away, router, False)
    assert out and router.legs == [[HOME, away[0][:2]]]
