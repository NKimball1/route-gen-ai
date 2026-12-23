"""An edit the router died on blames the router, not the rider's request.

Edits check the router before they start. When it went down after that,
"make it 5 miles longer" still answered "Couldn't find a good way to
extend this route by that much", which sends the rider to change a request
that was fine. New routes and interval searches already told the two apart.
"""
import pytest
import requests

from routes import service, storage
from routes.gpx_out import write_track
from tests.test_service_honesty import _install_parse, _parse, _router_up

# about 6 km north through Madison and back, so there is room to edit
TRACK = ([(43.0700 + i * 0.001, -89.3900, 260.0) for i in range(30)]
         + [(43.0990 - i * 0.001, -89.3800, 260.0) for i in range(30)])
MIDDLE = (43.0850, -89.3900, "Tenney Park")


def edit(**over):
    return {"mode": "extend", "place": None, "places": None, "radius_m": 500,
            "miles_delta": None, "target_miles": None, "connect_return": False,
            "revert_first": False, **over}


@pytest.fixture
def run(monkeypatch, tmp_path):
    route = storage.artifact_path(str(tmp_path), "lake_loop")
    write_track(TRACK, "Lake Loop", "4 mi", route)
    storage.publish(route, str(tmp_path))
    _router_up(monkeypatch)
    monkeypatch.setattr("routes.edit_service.geocode_flexible", lambda place, **kw: MIDDLE)

    def go(request, failure):
        def get(*a, **k):
            raise failure
        monkeypatch.setattr("routes.providers.requests.get", get)
        _install_parse(monkeypatch, _parse(request_type="edit_route", address=None,
                                           route=None, edit=request))
        result = service.handle_request("edit it", workdir=str(tmp_path))
        assert result["ok"] is False
        assert storage.current_route(str(tmp_path)) == route
        return result["summary"]
    return go


EDITS = {"extend": edit(miles_delta=2), "shorten": edit(mode="shorten", miles_delta=1),
         "via": edit(mode="via", place="Tenney Park"),
         "avoid": edit(mode="avoid", place="Tenney Park"),
         "connect": edit(mode="connect", place="Tenney Park")}


@pytest.mark.parametrize("request_", EDITS.values(), ids=EDITS.keys())
@pytest.mark.parametrize("failure", [requests.ConnectionError("refused"), requests.Timeout("slow")],
                         ids=["refused", "timeout"])
def test_a_router_that_dies_mid_edit_is_named(run, request_, failure):
    summary = run(request_, failure).lower()
    assert "routing server" in summary and "nothing is wrong with your request" in summary
    assert "unchanged" in summary and "couldn't" not in summary


@pytest.mark.parametrize("request_", EDITS.values(), ids=EDITS.keys())
def test_an_edit_the_router_refuses_still_says_what_failed(run, request_):
    # it answered (HTTP 400: no way through), so this one is about the request
    summary = run(request_, requests.HTTPError("400"))
    assert "routing server" not in summary and "unchanged" in summary
