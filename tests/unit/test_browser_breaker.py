"""Browser circuit breaker: N orders in a row that fail on the legacy UI -> browser orders fail fast."""

from __future__ import annotations

import random
from typing import Callable

from agent.browser_worker import BrowserOutcome
from agent.config import AgentConfig
from agent.errors import NonRetryableError, OperationTimeout, RetryableError
from agent.models import OrderIn, Route, Status
from agent.orchestrator import HybridSyncAgent
from agent.report import render_summary

from .test_orchestrator import FakeApi, FakeErp, order


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class UiWorker:
    """Plays the legacy web UI. ``mode``:
    "changed"  every selector times out before submit (the vendor renamed the ids)
    "ok"       works
    "frozen"   submit registers, the answer never comes (backend problem, not the UI)
    "launch"   the browser cannot start (environment problem, not the UI)
    "invalid"  the form rejects the data"""

    def __init__(self, erp: FakeErp):
        self.erp = erp
        self.mode = "changed"
        self.calls: list[str] = []

    def sync_order(self, order: OrderIn, *, deadline, on_submit: Callable[[], None]) -> BrowserOutcome:
        key = order.external_order_id
        self.calls.append(key)
        if self.mode == "launch":
            raise RetryableError("browser launch failed", code="browser_launch_failed")
        if self.mode == "changed":
            err = OperationTimeout("browser step timed out (preflight): Locator.wait_for: Timeout 12000ms exceeded",
                                   code="browser_timeout", structural=True, artifacts=[f"{key}.png", f"{key}.html"])
            err.phase = "preflight"
            raise err
        existing = self.erp.find(key)
        if existing:
            return BrowserOutcome(existing, found_existing=True)
        if self.mode == "invalid":
            err = NonRetryableError("料號格式不正確", code="web_validation_error")
            err.phase = "confirm"
            raise err
        on_submit()
        if self.mode == "frozen":
            err = OperationTimeout("browser step timed out (confirm)", code="browser_timeout", ambiguous=True)
            err.phase = "confirm"
            raise err
        return BrowserOutcome(self.erp.insert(key), found_existing=False)

    def close(self):
        pass


class Rig:
    def __init__(self, tmp_path, api: FakeApi | None = None, **cfg):
        self.erp = api.erp if api else FakeErp()
        self.api = api or FakeApi(self.erp)
        self.worker = UiWorker(self.erp)
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.config = AgentConfig(
            ledger_path=str(tmp_path / "ledger.db"), artifacts_dir=str(tmp_path / "failures"),
            logs_dir=str(tmp_path / "logs"), **cfg,
        )

    def agent(self) -> HybridSyncAgent:
        return HybridSyncAgent(self.config, api_client=self.api, worker_factory=lambda *_: self.worker,
                               sleep=self.sleeps.append, rng=random.Random(1), clock=self.clock)


def web(key: str) -> OrderIn:  # wholesale: the API answers 501, so it needs the browser
    return order(key, order_type="wholesale")


def events(agent: HybridSyncAgent, name: str) -> list[dict]:
    return [e for e in agent.log.events if e["event"] == name]


def test_opens_after_three_orders_and_fourth_fails_fast_without_the_browser(tmp_path):
    rig = Rig(tmp_path)
    with rig.agent() as agent:
        first = [agent.sync_one(web(f"W-{i}")) for i in (1, 2, 3)]
        assert agent.browser_breaker.state == "open"
        sleeps_before, calls_before = len(rig.sleeps), len(rig.worker.calls)
        fourth = agent.sync_one(web("W-4"))

    # orders 1-3 keep their retries (a selector timeout may be transient) and fail on the UI
    for r in first:
        assert (r.status, r.error_code, r.attempts) == (Status.FAILED, "retries_exhausted", 4), r
    assert rig.worker.calls[:9] == ["W-1"] * 3 + ["W-2"] * 3 + ["W-3"] * 3  # retries count once per order
    # order 4: no browser call, no retry, no backoff
    assert (fourth.status, fourth.error_code, fourth.route_used) == (Status.CIRCUIT_OPEN, "browser_circuit_open", Route.NONE)
    assert fourth.attempts == 1  # only the API attempt that answered 501
    assert fourth.fallback_reason == "api_not_implemented"
    assert len(rig.worker.calls) == calls_before and len(rig.sleeps) == sleeps_before
    assert rig.erp.rows == []
    assert agent.ledger.get("W-4").status == "FAILED"  # retried by the next run, never lost

    opened = events(agent, "browser_circuit_open")
    assert len(opened) == 1 and opened[0]["order_id"] == "W-3" and opened[0]["consecutive"] == 3
    assert [e["consecutive"] for e in events(agent, "browser_structural_failure")] == [1, 2, 3]
    assert events(agent, "browser_short_circuited")[0]["order_id"] == "W-4"
    result_event = [e for e in events(agent, "order_result") if e["order_id"] == "W-4"][0]
    assert result_event["status"] == "CIRCUIT_OPEN" and result_event["level"] == "WARN"


def test_api_orders_are_not_affected_while_open(tmp_path):
    rig = Rig(tmp_path)
    with rig.agent() as agent:
        for i in (1, 2, 3):
            agent.sync_one(web(f"W-{i}"))
        mixed = [agent.sync_one(order("R-1")), agent.sync_one(web("W-4")), agent.sync_one(order("R-2"))]
        report_summary = agent.run([])  # an empty run still reports the breaker state
    assert [(r.status, r.route_used) for r in mixed] == [
        (Status.COMPLETED, Route.API), (Status.CIRCUIT_OPEN, Route.NONE), (Status.COMPLETED, Route.API)]
    assert rig.erp.count("R-1") == rig.erp.count("R-2") == 1
    assert report_summary.browser_breaker_state == "open"


def test_threshold_is_configurable(tmp_path):
    rig = Rig(tmp_path, browser_breaker_threshold=1)
    with rig.agent() as agent:
        a, b = agent.sync_one(web("W-1")), agent.sync_one(web("W-2"))
    assert (a.status, b.status) == (Status.FAILED, Status.CIRCUIT_OPEN)


def test_backend_freeze_and_bad_data_and_launch_failures_do_not_count(tmp_path):
    """Only the UI being different counts. A frozen backend, rejected data or a browser that
    cannot start must never open the breaker (chaos runs produce all three)."""
    rig = Rig(tmp_path)
    with rig.agent() as agent:
        for mode, key in [("frozen", "F-1"), ("invalid", "V-1"), ("launch", "L-1")] * 2:
            rig.worker.mode = mode
            agent.sync_one(web(key + mode))
        assert agent.browser_breaker.state == "closed"
        assert agent.browser_breaker.consecutive_failures == 0
        assert events(agent, "browser_structural_failure") == []


def test_a_working_order_resets_the_streak(tmp_path):
    rig = Rig(tmp_path)
    with rig.agent() as agent:
        agent.sync_one(web("W-1"))
        agent.sync_one(web("W-2"))
        rig.worker.mode = "ok"
        assert agent.sync_one(web("W-ok")).status is Status.COMPLETED
        rig.worker.mode = "changed"
        agent.sync_one(web("W-3"))
        agent.sync_one(web("W-4"))
        assert agent.browser_breaker.state == "closed"  # 2 in a row again, not 4
        assert agent.sync_one(web("W-5")).status is Status.FAILED
        assert agent.browser_breaker.state == "open"
    assert events(agent, "browser_structural_streak_reset")[0]["previous_consecutive"] == 2


def test_half_open_trial_after_cooldown_then_closes(tmp_path):
    rig = Rig(tmp_path, browser_breaker_cooldown_s=60)
    with rig.agent() as agent:
        for i in (1, 2, 3):
            agent.sync_one(web(f"W-{i}"))
        rig.clock.now += 59
        assert agent.sync_one(web("W-4")).status is Status.CIRCUIT_OPEN
        rig.clock.now += 2
        rig.worker.mode = "ok"  # the vendor rolled the UI back / the selectors were fixed
        trial = agent.sync_one(web("W-5"))
        after = agent.sync_one(web("W-6"))
    assert trial.status is Status.COMPLETED and after.status is Status.COMPLETED
    assert agent.browser_breaker.state == "closed"
    assert [e["event"] for e in agent.log.events if e["event"].startswith("browser_circuit")] == [
        "browser_circuit_open", "browser_circuit_half_open", "browser_circuit_closed"]


def test_failed_trial_reopens_and_the_trial_keeps_its_retries(tmp_path):
    rig = Rig(tmp_path, browser_breaker_cooldown_s=60)
    with rig.agent() as agent:
        for i in (1, 2, 3):
            agent.sync_one(web(f"W-{i}"))
        rig.clock.now += 61
        trial = agent.sync_one(web("W-4"))
        nxt = agent.sync_one(web("W-5"))
    assert (trial.status, trial.attempts) == (Status.FAILED, 4)  # a whole order is the trial
    assert rig.worker.calls.count("W-4") == 3
    assert nxt.status is Status.CIRCUIT_OPEN and rig.worker.calls.count("W-5") == 0
    reopened = events(agent, "browser_circuit_open")
    assert [e["reopened"] for e in reopened] == [False, True]


def test_ghost_write_then_open_circuit_reports_where_it_may_have_landed(tmp_path):
    """The API may have committed the order before timing out. With the browser closed off the
    agent must not pretend nothing was sent: route_used=api, and the next run checks first."""
    erp = FakeErp()
    api = FakeApi(erp, post_faults={"T-1": ["commit_then_timeout"]})
    rig = Rig(tmp_path, api=api)
    with rig.agent() as agent:
        for i in (1, 2, 3):
            agent.sync_one(web(f"W-{i}"))
        r = agent.sync_one(order("T-1"))
    assert (r.status, r.route_used) == (Status.CIRCUIT_OPEN, Route.API)
    assert "may have reached the ERP" in r.error
    assert erp.count("T-1") == 1
    with rig.agent() as agent2:  # next run, breaker closed again: pre-flight finds it, nothing re-sent
        again = agent2.sync_one(order("T-1"))
    assert (again.status, again.duplicate_blocked) == (Status.COMPLETED, True)
    assert erp.count("T-1") == 1


def test_summary_and_table_show_the_breaker(tmp_path):
    rig = Rig(tmp_path)
    with rig.agent() as agent:
        report = agent.run([web(f"W-{i}") for i in range(1, 6)] + [order("R-1")])
    s = report.summary()
    assert (s["completed"], s["failed"], s["circuit_open"]) == (1, 3, 2)
    assert s["browser_breaker"] == {"state": "open", "opened": 1, "threshold": 3, "short_circuited": 2}
    table = render_summary(report)
    assert "OPEN（本次開啟 1 次，門檻：連續 3 筆網頁結構性失敗）" in table
    assert "熔斷快速中斷 (CIRCUIT_OPEN)" in table and "CIRCUIT_OPEN" in table
    finished = events(agent, "run_finished")[0]["summary"]
    assert finished["circuit_open"] == 2 and finished["browser_breaker"]["state"] == "open"
