"""A rider's job log doesn't carry notes for whoever runs the server.

With the router down, the log panel showed "ROUTING SERVER UNREACHABLE at
http://localhost:17777/brouter - is BRouter running? (start_brouter.cmd)":
the server's internal address and a script only its operator can run. The
rider gets plain words; the address and the fix go to the server's stderr.
"""
import io

import requests

from routes import service
from routes.providers import BRouterProvider
from tests.test_service_honesty import _install_parse, _parse, _patch_geocode

ROUTER = "http://localhost:17777/brouter"


def test_a_router_that_drops_mid_run_is_logged_in_rider_words(monkeypatch, capsys):
    monkeypatch.setenv("BROUTER_URL", ROUTER)

    def refused(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr("routes.providers.requests.get", refused)
    provider = BRouterProvider()
    assert provider.route([(43.0747, -89.3842), (43.0723, -89.3811)]) is None
    out, err = capsys.readouterr()
    assert "routing server didn't answer" in out.lower()
    assert ROUTER not in out and "start_brouter" not in out
    assert ROUTER in err and "start_brouter" in err
    assert provider.unreachable


def test_a_router_down_before_the_run_is_logged_in_rider_words(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BROUTER_URL", ROUTER)
    _install_parse(monkeypatch, _parse())
    _patch_geocode(monkeypatch, lambda a: (43.07, -89.38, "Monona Terrace"))
    monkeypatch.setattr("routes.providers.brouter_reachable", lambda url, timeout_s=1.0: False)
    log = io.StringIO()
    result = service.handle_request("a 20 mile loop", log_sink=log, workdir=str(tmp_path))
    assert "routing server" in result["summary"].lower()
    # under capsys the job's prints land in `out` (or the sink, outside it)
    out, err = capsys.readouterr()
    assert ROUTER not in out + log.getvalue() + result["summary"]
    assert ROUTER in err


def test_a_refused_routing_request_keeps_its_reason_but_not_the_address(monkeypatch, capsys):
    # requests' HTTPError carries the full URL: the router's address and
    # the ride's coordinates, in the rider's log for every rejected leg
    monkeypatch.setenv("BROUTER_URL", ROUTER)
    response = requests.Response()
    response.status_code, response.url = 400, ROUTER + "?lonlats=-89.384200%2C43.074700"

    class Rejected:
        def raise_for_status(self):
            raise requests.HTTPError(f"400 Client Error: Bad Request for url: {response.url}",
                                     response=response)

    monkeypatch.setattr("routes.providers.requests.get", lambda *a, **k: Rejected())
    assert BRouterProvider().route([(43.0747, -89.3842), (43.0723, -89.3811)]) is None
    out, err = capsys.readouterr()
    assert "request failed (HTTP 400)" in out and ROUTER not in out
    assert response.url in err
