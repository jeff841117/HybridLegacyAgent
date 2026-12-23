"""The real ErpApiClient behind the orchestrator, with a proxy that answers HTTP 200 + an HTML page."""

from __future__ import annotations

import json

import httpx
import pytest

from agent.api_client import ErpApiClient
from agent.models import Route, Status

from .test_orchestrator import FakeErp, Harness, order

PAGE = httpx.Response(200, text="<html><h1>系統維護中</h1></html>", headers={"content-type": "text/html"})


class Proxy:
    """In front of the ERP. ``page_on`` = the methods it answers with the maintenance page.
    A POST is passed on to the ERP first when ``commits`` is set, so the page hides a created order."""

    def __init__(self, erp: FakeErp, page_on: set[str], commits: bool = False):
        self.erp, self.page_on, self.commits = erp, page_on, commits
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.method)
        if request.method == "GET":
            if "GET" in self.page_on:
                return PAGE
            key = request.url.path.rsplit("/", 1)[-1]
            no = self.erp.find(key)
            if no is None:
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(200, json={"erp_order_no": no, "external_id": key})
        key = json.loads(request.read())["external_id"]
        if "POST" in self.page_on and not self.commits:
            return PAGE
        no = self.erp.insert(key)
        return PAGE if "POST" in self.page_on else httpx.Response(201, json={"erp_order_no": no})


def harness(tmp_path, page_on: set[str], commits: bool = False, **cfg) -> tuple[Harness, Proxy]:
    h = Harness(tmp_path, **cfg)
    proxy = Proxy(h.erp, page_on, commits)
    h.api = ErpApiClient("http://erp.test", "k", transport=httpx.MockTransport(proxy))
    return h, proxy


def test_lookup_answered_by_a_maintenance_page_goes_to_the_browser(tmp_path):
    h, proxy = harness(tmp_path, {"GET", "POST"})
    with h.agent() as agent:
        r = agent.sync_one(order("M-1"))
    assert (r.status, r.route_used, r.attempts) == (Status.COMPLETED, Route.BROWSER, 2)
    assert r.fallback_reason == "api_get_invalid_body"
    assert proxy.requests == ["GET"], "no blind POST after a lookup that proved nothing"
    assert h.erp.count("M-1") == 1


@pytest.mark.parametrize("commits, route, submits", [(True, Route.API, []), (False, Route.BROWSER, ["M-2"])])
def test_create_answered_by_a_maintenance_page_is_checked_before_resending(tmp_path, commits, route, submits):
    h, _ = harness(tmp_path, {"POST"}, commits)
    with h.agent() as agent:
        r = agent.sync_one(order("M-2"))
    assert (r.status, r.route_used, r.fallback_reason) == (Status.COMPLETED, route, "api_invalid_body")
    assert r.duplicate_blocked is commits
    assert h.worker.submits == submits
    assert h.erp.count("M-2") == 1


def test_next_run_looks_first_when_this_run_could_not_find_out(tmp_path):
    """Created behind the page, and the browser cannot check either: the next run must find it, not resend."""
    h, _ = harness(tmp_path, {"POST"}, commits=True, max_attempts=2)
    h.worker.script = {"M-3": ["preflight_down"]}
    with h.agent() as agent:
        first = agent.sync_one(order("M-3"))
    assert (first.status, first.route_used) == (Status.FAILED, Route.API)

    h.api = ErpApiClient("http://erp.test", "k", transport=httpx.MockTransport(Proxy(h.erp, set())))
    with h.agent() as agent:
        second = agent.sync_one(order("M-3"))
    assert (second.status, second.route_used, second.duplicate_blocked) == (Status.COMPLETED, Route.SKIPPED, True)
    assert h.erp.count("M-3") == 1


def test_repeated_maintenance_pages_open_the_api_breaker(tmp_path):
    h, proxy = harness(tmp_path, {"GET", "POST"}, breaker_threshold=3)
    with h.agent() as agent:
        report = agent.run([order(f"M-{i}") for i in range(5)])
    assert all(r.status is Status.COMPLETED and r.route_used is Route.BROWSER for r in report.results)
    assert len(proxy.requests) == 3, "after three pages in a row the API is left alone"
