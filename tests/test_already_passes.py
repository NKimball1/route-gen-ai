"""Going through a place the ride already passes isn't an edit.

"Go through X" rerouted a mile and a half around X whether or not the ride
went there: it answered "Done", moved the ride onto other streets nearby,
and got no nearer to X than it already was.
"""
import pytest

from routes import service, storage
from routes.gpx_out import write_track
from tests.test_edit_router_dies import TRACK, edit
from tests.test_service_honesty import _install_parse, _parse, _router_up
from tests.test_total_miles import Straight

PLACES = {
    "First St": (43.0800, -89.3900),        # the ride goes north past these two
    "Second St": (43.0850, -89.3900),
    "the bike path": (43.0850, -89.39025),  # 20 m beside it
    "the island": (43.0850, -89.3912),      # 100 m off, where no road goes
}


@pytest.fixture
def through(monkeypatch, tmp_path):
    router = Straight()
    route = storage.artifact_path(str(tmp_path), "lake_loop")
    write_track(TRACK, "Lake Loop", "4 mi", route)
    storage.publish(route, str(tmp_path))
    _router_up(monkeypatch)

    def leg(self, waypoints, **kw):
        ashore = [PLACES["Second St"] if w == PLACES["the island"] else w for w in waypoints]
        return router.route(ashore)

    def look_up(place, **kw):
        if place not in PLACES:
            raise ValueError("no match")
        return (*PLACES[place], place)
    monkeypatch.setattr("routes.providers.BRouterProvider.route", leg)
    monkeypatch.setattr("routes.edit_service.geocode_flexible", look_up)

    def go(*places):
        _install_parse(monkeypatch, _parse(request_type="edit_route", address=None, route=None,
                                           edit=edit(mode="via", places=list(places))))
        result = service.handle_request("go through it", workdir=str(tmp_path))
        return result, storage.current_route(str(tmp_path)) != route
    return go


@pytest.mark.parametrize("places, words", [
    (["First St"], "already goes past First St —"),
    (["the island"], "already goes past the island —"),
    (["First St", "Second St"], "already goes past First St and Second St —"),
], ids=["on the way", "as near as it gets", "both on the way"])
def test_a_place_already_on_the_ride_changes_nothing(through, places, words):
    result, saved = through(*places)
    assert not saved and result["ok"] is False
    assert words in result["summary"] and "nothing to change" in result["summary"]


def test_a_place_it_could_not_find_is_still_mentioned(through):
    result, saved = through("First St", "Second St", "Nowhere Ln")
    assert not saved and "skipped: Nowhere Ln" in result["summary"]


@pytest.mark.parametrize("places", [["the bike path"], ["Second St", "First St"]],
                         ids=["the path beside the road", "the other order"])
def test_a_change_that_gets_somewhere_is_still_made(through, places):
    result, saved = through(*places)
    assert saved and result["ok"] is True
