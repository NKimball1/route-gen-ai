"""An interval search the router died on says so.

It asks for twelve directions out. When the router stopped answering, the
rider was told "No verified suitable stretch found. Try a larger travel
budget"; when it stopped partway, the spots came back with no word that the
other directions had never been looked at. Rides and edits already said so.
"""
import pytest

from routes import service
from tests.test_service_honesty import _install_parse, _parse, _router_up


@pytest.fixture
def search(monkeypatch, tmp_path):
    _router_up(monkeypatch)
    _install_parse(monkeypatch, _parse(
        request_type="interval_spot", route=None,
        interval={"reps": 2, "rep_minutes": 5, "kind": "flat", "max_travel_minutes": 20}))
    monkeypatch.setattr("routes.spot_service.geocode", lambda address: (43.0717, -89.3805, "Monona Terrace"))
    monkeypatch.setattr("routes.spot_service.describe_stretch", lambda points: "Lake Rd")
    monkeypatch.setattr("routes.spot_service.build_preview", lambda *a: None)
    monkeypatch.setattr("routes.interruptions.fetch_controls", lambda *a, **kw: [])

    def go(answers, dies):
        """Flat straight roads for the first `answers` directions, then nothing."""
        legs = []

        def leg(self, waypoints, **kw):
            legs.append(1)
            if len(legs) > answers:
                self.unreachable = dies
                return None
            (a, b), n = waypoints, 300
            return {"points": [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n, 260.0)
                               for k in range(n + 1)], "distance_m": 8000.0, "ascent_m": 0.0}
        monkeypatch.setattr("routes.providers.BRouterProvider.route", leg)
        result = service.handle_request("2x5 flat", workdir=str(tmp_path))
        assert len(legs) == 12 and len(result["candidates"]) == min(answers, 3)
        return result
    return go


def test_a_search_the_router_never_answered_names_the_router(search, capsys):
    result = search(answers=0, dies=True)
    assert result["ok"] is False
    assert "routing server" in result["summary"] and "Nothing is wrong with your request" in result["summary"]
    assert "travel budget" not in result["summary"]
    out = capsys.readouterr().out
    assert "routing server" in out and "larger travel radius" not in out


def test_a_search_cut_short_says_it_is_incomplete(search):
    result = search(answers=2, dies=True)
    assert result["ok"] == "partial" and result["summary"].startswith("Found 2 interval spot(s)")
    assert "some directions weren't searched" in result["summary"]


@pytest.mark.parametrize("answers, words", [(0, "Try a larger travel budget"), (2, "Found 2 interval spot(s)")])
def test_directions_with_no_road_are_not_the_routers_fault(search, answers, words):
    result = search(answers, dies=False)
    assert words in result["summary"] and "routing server" not in result["summary"]
