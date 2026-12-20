"""Decision logic of HybridSyncAgent against in-memory fakes (no network, no browser)."""

from __future__ import annotations

import json
import random
from typing import Callable, Optional

import pytest

from agent.browser_worker import BrowserOutcome
from agent.config import AgentConfig
from agent.errors import FallbackRequired, NonRetryableError, OperationTimeout, RetryableError
from agent.ledger import IdempotencyLedger
from agent.models import OrderIn, Route, Status
from agent.orchestrator import HybridSyncAgent


# --------------------------------------------------------------------------- fakes
class FakeErp:
    """The remote truth. Like the real legacy ERP, it does NOT de-duplicate."""

    def __init__(self):
        self.rows: list[tuple[str, str]] = []  # (erp_no, external_id)

    def insert(self, key: str) -> str:
        no = f"SO-{len(self.rows) + 1:06d}"
        self.rows.append((no, key))
        return no

    def find(self, key: str) -> Optional[str]:
        return next((no for no, k in self.rows if k == key), None)

    def count(self, key: str) -> int:
        return sum(1 for _, k in self.rows if k == key)


class FakeApi:
    """``post_faults[key]`` is a list consumed per POST: an exception to raise, or
    ``"commit_then_timeout"`` (the ghost write)."""

    def __init__(self, erp: FakeErp, post_faults=None, get_fault: Optional[Exception] = None):
        self.erp = erp
        self.post_faults = post_faults or {}
        self.get_fault = get_fault
        self.posts: list[str] = []
        self.gets: list[str] = []

    def get_order(self, external_id, deadline=None):
        self.gets.append(external_id)
        if self.get_fault:
            raise self.get_fault
        no = self.erp.find(external_id)
        return {"erp_order_no": no} if no else None

    def create_order(self, order, deadline=None):
        key = order.external_order_id
        self.posts.append(key)
        faults = self.post_faults.get(key) or []
        fault = faults.pop(0) if faults else None
        if fault == "commit_then_timeout":
            self.erp.insert(key)
            raise FallbackRequired("timed out", code="api_timeout", ambiguous=True)
        if isinstance(fault, Exception):
            raise fault
        if order.order_type == "wholesale":
            raise FallbackRequired("501", code="api_not_implemented", counts_toward_breaker=False)
        return {"erp_order_no": self.erp.insert(key)}

    def close(self):
        pass


class FakeWorker:
    """``script[key]`` is a list consumed per attempt: "freeze" (commit then time out),
    "fail" (retryable, nothing written), "preflight_down" (lookup fails), "invalid" (web validation),
    "crash" (unexpected exception)."""

    def __init__(self, erp: FakeErp, script=None):
        self.erp = erp
        self.script = script or {}
        self.submits: list[str] = []
        self.closed = False

    def sync_order(self, order: OrderIn, *, deadline, on_submit: Callable[[], None]) -> BrowserOutcome:
        key = order.external_order_id
        steps = self.script.get(key) or []
        step = steps.pop(0) if steps else None
        if step == "preflight_down":
            raise RetryableError("list page failed", code="browser_error", artifacts=[f"{key}.png", f"{key}.html"])
        if step == "crash":
            raise KeyError("bug in parser")
        existing = self.erp.find(key)
        if existing:
            return BrowserOutcome(existing, found_existing=True)
        if step == "invalid":
            raise NonRetryableError("料號格式不正確", code="web_validation_error", artifacts=[f"{key}.png"])
        on_submit()
        self.submits.append(key)
        if step == "fail":
            raise OperationTimeout("never confirmed", code="browser_timeout", ambiguous=True, artifacts=[f"{key}.png"])
        no = self.erp.insert(key)
        if step == "freeze":
            raise OperationTimeout("frozen", code="browser_timeout", ambiguous=True, artifacts=[f"{key}.png", f"{key}.html"])
        return BrowserOutcome(no, found_existing=False)

    def close(self):
        self.closed = True


def order(key: str, **kw) -> OrderIn:
    base = dict(external_order_id=key, customer_code="C0001", sku="ABC-1234", quantity=1, unit_price="10.00")
    base.update(kw)
    return OrderIn(**base)


class Harness:
    def __init__(self, tmp_path, *, api: Optional[FakeApi] = None, worker_script=None, ledger_name="ledger.db", **cfg):
        self.erp = api.erp if api else FakeErp()
        self.api = api or FakeApi(self.erp)
        self.worker = FakeWorker(self.erp, worker_script)
        self.factory_calls = 0
        self.sleeps: list[float] = []
        self.config = AgentConfig(
            ledger_path=str(tmp_path / ledger_name),
            artifacts_dir=str(tmp_path / "failures"),
            logs_dir=str(tmp_path / "logs"),
            **cfg,
        )

    def factory(self, *_):
        self.factory_calls += 1
        return self.worker

    def agent(self, **kw) -> HybridSyncAgent:
        return HybridSyncAgent(
            self.config,
            api_client=self.api,
            worker_factory=self.factory,
            sleep=self.sleeps.append,
            rng=random.Random(1),
            **kw,
        )


# --------------------------------------------------------------------------- tests
def test_happy_path_uses_api_only(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        r = agent.sync_one(order("A-1"))
    assert (r.status, r.route_used, r.attempts, r.duplicate_blocked) == (Status.COMPLETED, Route.API, 1, False)
    assert h.factory_calls == 0, "browser must not be started when the API works"


def test_400_fails_fast_without_browser_or_retry(tmp_path):
    api = FakeApi(FakeErp(), post_faults={"BAD-1": [NonRetryableError("sku", code="validation_error")]})
    h = Harness(tmp_path, api=api)
    with h.agent() as agent:
        r = agent.sync_one(order("BAD-1"))
    assert (r.status, r.route_used, r.attempts, r.error_code) == (Status.FAILED, Route.API, 1, "validation_error")
    assert h.factory_calls == 0
    assert h.sleeps == []
    assert agent.ledger.get("BAD-1").status == "FAILED"


def test_501_falls_back_to_browser_immediately(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        r = agent.sync_one(order("W-1", order_type="wholesale"))
    assert (r.status, r.route_used, r.attempts) == (Status.COMPLETED, Route.BROWSER, 2)
    assert r.fallback_reason == "api_not_implemented"
    assert h.sleeps == [], "switching route must not wait for backoff"
    assert agent.breaker.state == "closed", "501 says nothing about API health"


def test_503_falls_back_and_opens_breaker_after_threshold(tmp_path):
    unavailable = lambda: FallbackRequired("503", code="api_http_503")  # noqa: E731
    api = FakeApi(FakeErp(), post_faults={f"U-{i}": [unavailable()] for i in range(3)})
    h = Harness(tmp_path, api=api, breaker_threshold=3)
    with h.agent() as agent:
        results = [agent.sync_one(order(f"U-{i}")) for i in range(3)]
        assert agent.breaker.state == "open"
        posts_before = len(api.posts)
        r = agent.sync_one(order("R-after"))
    assert all(x.route_used is Route.BROWSER and x.status is Status.COMPLETED for x in results)
    assert r.route_used is Route.BROWSER and r.fallback_reason == "circuit_open"
    assert len(api.posts) == posts_before, "open circuit: no more API calls"


def test_api_ghost_write_is_caught_by_browser_preflight(tmp_path):
    api = FakeApi(FakeErp(), post_faults={"T-1": ["commit_then_timeout"]})
    h = Harness(tmp_path, api=api)
    with h.agent() as agent:
        r = agent.sync_one(order("T-1"))
    assert r.status is Status.COMPLETED
    assert r.route_used is Route.API, "the API call is what created it"
    assert r.duplicate_blocked is True
    assert h.worker.submits == [], "browser must not submit a second copy"
    assert h.erp.count("T-1") == 1


def test_frozen_browser_submit_is_not_resubmitted(tmp_path):
    h = Harness(tmp_path, worker_script={"F-1": ["freeze"]})
    with h.agent() as agent:
        r = agent.sync_one(order("F-1", order_type="wholesale"))
    assert (r.status, r.route_used, r.duplicate_blocked) == (Status.COMPLETED, Route.BROWSER, True)
    assert r.attempts == 3  # api(501) -> browser(freeze) -> browser(pre-flight hit)
    assert h.erp.count("F-1") == 1
    assert len(h.sleeps) == 1 and 0.25 <= h.sleeps[0] <= 0.5
    assert r.artifact_path == "F-1.png" and "F-1.html" in r.artifacts


def test_duplicate_in_batch_and_rerun_are_skipped(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        report = agent.run([order("D-1"), order("D-2"), order("D-1")])
    assert [r.route_used for r in report.results] == [Route.API, Route.API, Route.SKIPPED]
    assert report.results[2].attempts == 0 and report.results[2].duplicate_blocked
    with h.agent() as agent2:  # a later run with the same ledger
        rerun = agent2.run([order("D-1"), order("D-2")])
    assert all(r.route_used is Route.SKIPPED and r.status is Status.COMPLETED for r in rerun.results)
    assert len(h.api.posts) == 2
    assert h.erp.count("D-1") == 1


def test_lost_local_ledger_is_covered_by_remote_preflight(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        agent.sync_one(order("L-1"))
    h2 = Harness(tmp_path, api=h.api, ledger_name="fresh-ledger.db")  # local state wiped
    with h2.agent() as agent:
        r = agent.sync_one(order("L-1"))
    assert (r.route_used, r.duplicate_blocked, r.status) == (Route.SKIPPED, True, Status.COMPLETED)
    assert h.erp.count("L-1") == 1


def test_lost_ledger_and_api_down_still_no_duplicate(tmp_path):
    """Local state gone AND the API lookup is down: the browser list check must catch it."""
    erp = FakeErp()
    erp.insert("L-2")
    api = FakeApi(erp, get_fault=FallbackRequired("503", code="api_get_http_503"))
    h = Harness(tmp_path, api=api)
    with h.agent() as agent:
        r = agent.sync_one(order("L-2"))
    assert (r.route_used, r.duplicate_blocked) == (Route.SKIPPED, True)
    assert api.posts == [] and h.worker.submits == []
    assert erp.count("L-2") == 1


def test_preflight_failure_never_submits(tmp_path):
    h = Harness(tmp_path, worker_script={"P-1": ["preflight_down", "preflight_down"]})
    with h.agent() as agent:
        r = agent.sync_one(order("P-1", order_type="wholesale"))
    assert r.status is Status.COMPLETED
    assert h.worker.submits == ["P-1"], "submitted exactly once, only after a successful pre-flight"
    assert len(h.sleeps) == 2


def test_payload_conflict_is_rejected(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        agent.sync_one(order("C-1", quantity=1))
        r = agent.sync_one(order("C-1", quantity=99))
    assert (r.status, r.route_used, r.error_code) == (Status.FAILED, Route.NONE, "idempotency_conflict")
    assert h.erp.count("C-1") == 1


def test_retries_exhausted_then_next_run_recovers(tmp_path):
    h = Harness(tmp_path, worker_script={"X-1": ["fail", "fail", "fail"]}, max_attempts=4)
    with h.agent() as agent:
        r = agent.sync_one(order("X-1", order_type="wholesale"))
    assert (r.status, r.error_code, r.attempts) == (Status.FAILED, "retries_exhausted", 4)
    assert len(h.sleeps) == 2  # backoff before browser attempts 3 and 4, not after the last one
    assert agent.ledger.get("X-1").status == "FAILED"
    assert h.erp.count("X-1") == 0
    with h.agent() as agent2:
        r2 = agent2.sync_one(order("X-1", order_type="wholesale"))
    assert r2.status is Status.COMPLETED and h.erp.count("X-1") == 1
    assert agent2.ledger.get("X-1").attempts == 6


def test_web_validation_error_is_not_retried(tmp_path):
    h = Harness(tmp_path, worker_script={"V-1": ["invalid"]})
    with h.agent() as agent:
        r = agent.sync_one(order("V-1", order_type="wholesale"))
    assert (r.status, r.route_used, r.error_code, r.attempts) == (Status.FAILED, Route.BROWSER, "web_validation_error", 2)
    assert r.artifact_path == "V-1.png"
    assert h.sleeps == []


def test_unexpected_exception_is_retried_safely(tmp_path):
    h = Harness(tmp_path, worker_script={"E-1": ["crash"]})
    with h.agent() as agent:
        r = agent.sync_one(order("E-1", order_type="wholesale"))
    assert r.status is Status.COMPLETED and h.erp.count("E-1") == 1
    assert any(e["event"] == "unexpected_error" for e in agent.log.events)


def test_invalid_input_never_touches_anything(tmp_path):
    h = Harness(tmp_path)
    with h.agent() as agent:
        r = agent.sync_one({"external_order_id": "IN-1", "sku": "ABC-1234"})
    assert (r.status, r.route_used, r.error_code) == (Status.FAILED, Route.NONE, "invalid_input")
    assert h.api.posts == [] and agent.ledger.get("IN-1") is None


def test_stale_pending_from_crashed_run_is_reclaimed(tmp_path):
    h = Harness(tmp_path, lease_s=1)
    ledger = IdempotencyLedger(h.config.ledger_path, clock=lambda: 0.0)
    o = order("S-1")
    ledger.acquire("S-1", o.payload_hash(), "crashed-run", lease_s=1)  # lease expired long ago
    h.erp.insert("S-1")  # ...and it had already written to the ERP before dying
    with h.agent() as agent:
        r = agent.sync_one(o)
    assert (r.status, r.route_used, r.duplicate_blocked) == (Status.COMPLETED, Route.SKIPPED, True)
    assert h.erp.count("S-1") == 1
    assert any(e["event"] == "stale_lease_reclaimed" for e in agent.log.events)


def test_json_log_has_required_fields(tmp_path):
    h = Harness(tmp_path, worker_script={"F-9": ["freeze"]})
    with h.agent() as agent:
        agent.run([order("OK-9"), order("F-9", order_type="wholesale")])
        path = agent.log.path
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    results = [l for l in lines if l["event"] == "order_result"]
    assert len(results) == 2
    for rec in results:
        for key in ["run_id", "order_id", "route_used", "attempts", "latency_ms", "status", "artifact_path"]:
            assert key in rec, key
    assert results[1]["artifact_path"] == "F-9.png"
    assert {l["event"] for l in lines} >= {"run_started", "attempt_start", "fallback", "backoff", "preflight_hit", "run_finished"}


def test_remote_payload_mismatch_is_surfaced_not_resubmitted(tmp_path):
    """Local ledger lost + same key arrives with different content: never create a 2nd order."""
    erp = FakeErp()
    erp.insert("M-1")

    class RemoteWithFields(FakeApi):
        def get_order(self, external_id, deadline=None):
            found = super().get_order(external_id, deadline)
            return {**found, "customer_code": "C0001", "sku": "ABC-1234", "quantity": 1,
                    "unit_price": "10.00", "order_type": "retail"} if found else None

    h = Harness(tmp_path, api=RemoteWithFields(erp))
    with h.agent() as agent:
        same = agent.sync_one(order("M-1"))
        erp.insert("M-2")
        changed = agent.sync_one(order("M-2", quantity=5))
    assert same.status is Status.COMPLETED and same.route_used is Route.SKIPPED
    assert (changed.status, changed.error_code, changed.duplicate_blocked) == (Status.FAILED, "remote_payload_mismatch", True)
    assert "quantity" in changed.error
    assert h.api.posts == [] and erp.count("M-2") == 1
    assert agent.ledger.get("M-2").status == "FAILED"


def test_diff_remote_ignores_fields_the_channel_does_not_show():
    o = order("Z-1", unit_price="120.0", quantity=5, order_type="wholesale")
    assert o.diff_remote({"erp_order_no": "SO-1"}) == []
    assert o.diff_remote({"unit_price": "120.00", "quantity": "5", "order_type": "wholesale"}) == []
    assert o.diff_remote({"unit_price": "121.00", "sku": "ABC-9999"}) == ["sku", "unit_price"]
