"""An overloaded router is asked again, not read as "no way through".

The public BRouter drops requests when it is busy, with the same HTTP 400 it
gives an impossible leg; only the text differs. One dropped leg turned "go
through the park" into "Couldn't splice the route through the park", and the
same request worked a minute later.
"""
import pytest
import requests

from routes import providers
from routes.providers import BRouterProvider
from tests.test_edit_router_dies import BUSY

NO_WAY = "datafile W40_N30.rd5 not found\n"
LEG = [(43.0747, -89.3842), (43.0723, -89.3811)]


def answer(status, text):
    response = requests.Response()
    response.status_code, response._content = status, text.encode()
    return response


OK = answer(200, '{"features": [{"properties": {"track-length": "400", "messages": []}, "geometry": '
                 '{"coordinates": [[-89.3842, 43.0747, 260], [-89.3811, 43.0723, 261]]}}]}')


@pytest.fixture
def router(monkeypatch):
    waits = []
    monkeypatch.setattr(providers.time, "sleep", waits.append)

    def go(*answers):
        left = list(answers)
        monkeypatch.setattr("routes.providers.requests.get", lambda *a, **k: left.pop(0))
        return BRouterProvider(), left, waits
    return go


def test_a_busy_router_is_asked_once_more(router):
    provider, left, waits = router(answer(400, BUSY), OK)
    leg = provider.route(LEG)
    assert leg and leg["points"][0][:2] == LEG[0]
    assert not provider.unreachable and left == [] and len(waits) == 1


def test_a_router_still_busy_is_the_routers_fault(router, capsys):
    provider, left, waits = router(answer(400, BUSY), answer(400, BUSY), answer(400, BUSY), OK)
    assert provider.route(LEG) is None
    assert provider.unreachable and "too busy" in capsys.readouterr().out
    # the rest of the job doesn't pile on
    assert provider.route(LEG) is None
    assert len(waits) == 1 and left == [OK]


def test_a_leg_with_no_way_through_is_not_asked_again(router):
    provider, left, waits = router(answer(400, NO_WAY), OK)
    assert provider.route(LEG) is None
    assert not provider.unreachable and left == [OK] and waits == []
