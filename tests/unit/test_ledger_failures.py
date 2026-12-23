"""The local ledger fails or the lease is lost in the middle of a batch: one order fails, the rest
goes on, nothing is sent without the lease, and an order that is in the ERP is never reported as unsent."""

from __future__ import annotations

import sqlite3
from typing import Callable, Optional

import pytest

import cli
from agent.browser_worker import BrowserOutcome
from agent.errors import FallbackRequired, NonRetryableError
from agent.ledger import Acquire, IdempotencyLedger
from agent.models import OrderIn, Route, Status
from agent.report import render_summary

from .test_orchestrator import FakeApi, FakeErp, Harness, order


class Clock:
    def __init__(self, now: float = 1_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Hooks:
    """Named moments in the life of an order; a test attaches what happens there."""

    def __init__(self):
        self._by_moment: dict[tuple[str, str], Callable[[], None]] = {}

    def at(self, moment: str, key: str, action: Callable[[], None]) -> None:
        self._by_moment[(moment, key)] = action

    def fire(self, moment: str, key: str) -> None:
        action = self._by_moment.pop((moment, key), None)
        if action:
            action()


class HookedErp(FakeErp):
    def __init__(self, hooks: Hooks):
        super().__init__()
        self.hooks = hooks

    def insert(self, key: str) -> str:
        no = super().insert(key)
        self.hooks.fire("committed", key)
        return no


class HookedApi(FakeApi):
    def get_order(self, external_id, deadline=None):
        found = super().get_order(external_id, deadline)
        self.erp.hooks.fire("looked_up", external_id)
        return found


class HookedWorker:
    """Same steps as the real worker: pre-flight, on_submit, (wait for the button), click."""

    def __init__(self, erp: HookedErp):
        self.erp = erp
        self.submits: list[str] = []

    def sync_order(self, order: OrderIn, *, deadline, on_submit: Callable[[], None]) -> BrowserOutcome:
        key = order.external_order_id
        existing = self.erp.find(key)
        if existing:
            return BrowserOutcome(existing, found_existing=True)
        self.erp.hooks.fire("form_filled", key)
        on_submit()
        self.erp.hooks.fire("waiting_for_button", key)
        self.submits.append(key)
        return BrowserOutcome(self.erp.insert(key), found_existing=False)

    def close(self):
        pass


class FlakyLedger(IdempotencyLedger):
    """Raises "database is locked" for the chosen (operation, order) pairs."""

    def __init__(self, path, broken: set[tuple[str, str]], clock: Optional[Clock] = None):
        super().__init__(path, **({"clock": clock} if clock else {}))
        self.broken = broken

    def _check(self, op: str, key: str) -> None:
        if (op, key) in self.broken:
            raise sqlite3.OperationalError("database is locked")

    def acquire(self, key, *args, **kw):
        self._check("acquire", key)
        return super().acquire(key, *args, **kw)

    def record_attempt(self, key, *args, **kw):
        self._check("record_attempt", key)
        return super().record_attempt(key, *args, **kw)

    def renew(self, key, *args, **kw):
        self._check("renew", key)
        return super().renew(key, *args, **kw)

    def complete(self, key, *args, **kw):
        self._check("complete", key)
        return super().complete(key, *args, **kw)

    def fail(self, key, *args, **kw):
        self._check("fail", key)
        return super().fail(key, *args, **kw)


class Setup:
    """Five orders (B-1..B-5), an agent with a 1-second lease, and a rival run on the same ledger."""

    def __init__(self, tmp_path, order_type: str = "retail", broken: Optional[set] = None, **cfg):
        self.hooks = Hooks()
        self.clock = Clock()
        self.erp = HookedErp(self.hooks)
        self.h = Harness(tmp_path, api=HookedApi(self.erp), **{"lease_s": 1, **cfg})
        self.h.worker = HookedWorker(self.erp)
        self.path = self.h.config.ledger_path
        self.ledger = FlakyLedger(self.path, broken or set(), clock=self.clock)
        self.orders = [order(f"B-{i}", order_type=order_type if i == 2 else "retail") for i in range(1, 6)]
        self.rival_outcomes: list[Acquire] = []

    @property
    def second(self) -> OrderIn:
        return self.orders[1]

    def rival_tries(self, seconds_later: float) -> Callable[[], None]:
        def action() -> None:
            self.clock.now += seconds_later
            rival = IdempotencyLedger(self.path, clock=self.clock)
            res = rival.acquire(self.second.external_order_id, self.second.payload_hash(), "rival-run", 60)
            self.rival_outcomes.append(res.outcome)

        return action

    def run(self, **kw):
        with self.h.agent(ledger=self.ledger, **kw) as agent:
            return agent, agent.run(self.orders)

    def sent(self) -> list[str]:
        return self.h.api.posts + self.h.worker.submits


def assert_batch_survived(agent, report, *, failed: int = 1) -> None:
    """All five orders are reported, only the second one failed, and the run was closed properly."""
    assert [r.order_id for r in report.results] == ["B-1", "B-2", "B-3", "B-4", "B-5"]
    assert [r.status for r in report.results].count(Status.FAILED) == failed
    assert all(r.status is Status.COMPLETED for i, r in enumerate(report.results) if i != 1)
    assert agent.log.events[-1]["event"] == "run_finished"


# --------------------------------------------------------------------------- the ERP has it, the ledger does not
@pytest.mark.parametrize("order_type, route", [("retail", Route.API), ("wholesale", Route.BROWSER)])
def test_lease_taken_over_after_the_order_was_created(tmp_path, order_type, route):
    s = Setup(tmp_path, order_type)
    s.hooks.at("committed", "B-2", s.rival_tries(seconds_later=3600))
    agent, report = s.run()
    assert s.rival_outcomes == [Acquire.PROCEED], "the rival really took the lease"
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert (r.error_code, r.erp_order_no, r.route_used) == ("ledger_not_closed", "SO-000002", route)
    assert "SO-000002" in r.error and "帳本" in r.error
    assert all(s.erp.count(o.external_order_id) == 1 for o in s.orders)


@pytest.mark.parametrize("order_type, route", [("retail", Route.API), ("wholesale", Route.BROWSER)])
def test_ledger_locked_after_the_order_was_created(tmp_path, order_type, route):
    s = Setup(tmp_path, order_type, broken={("complete", "B-2")})
    agent, report = s.run()
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert (r.error_code, r.erp_order_no, r.route_used) == ("ledger_not_closed", "SO-000002", route)
    assert "database is locked" in r.error

    # The entry is still PENDING. Once its lease is over, the next run looks first and closes it.
    s.ledger.broken.clear()
    s.clock.now += 3600
    _, rerun = s.run()
    assert all(x.status is Status.COMPLETED and x.route_used is Route.SKIPPED for x in rerun.results)
    assert rerun.results[1].erp_order_no == "SO-000002"
    assert s.ledger.get("B-2").status == "COMPLETED"
    assert all(s.erp.count(o.external_order_id) == 1 for o in s.orders)


def test_order_found_in_the_erp_keeps_its_number_when_the_ledger_is_locked(tmp_path):
    s = Setup(tmp_path, broken={("complete", "B-2")})
    s.erp.insert("B-2")
    agent, report = s.run()
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert (r.error_code, r.erp_order_no, r.route_used, r.duplicate_blocked) == (
        "ledger_not_closed", "SO-000001", Route.SKIPPED, True)


def test_summary_and_progress_show_both_the_erp_number_and_the_ledger_problem(tmp_path, capsys):
    s = Setup(tmp_path, broken={("complete", "B-2")})
    _, report = s.run()
    row = next(line for line in render_summary(report).splitlines() if "| B-2 " in line)
    assert "SO-000002" in row and "ledger_not_closed" in row
    cli._progress(report.results[1])
    line = capsys.readouterr().out
    assert "SO-000002" in line and "ledger_not_closed" in line


# --------------------------------------------------------------------------- the ledger fails before anything is sent
@pytest.mark.parametrize("operation", ["acquire", "record_attempt", "renew"])
@pytest.mark.parametrize("order_type", ["retail", "wholesale"])
def test_ledger_locked_before_sending(tmp_path, operation, order_type):
    s = Setup(tmp_path, order_type, broken={(operation, "B-2")})
    agent, report = s.run()
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert (r.error_code, r.erp_order_no, r.route_used) == ("ledger_unavailable", None, Route.NONE)
    assert "database is locked" in r.error
    assert "B-2" not in s.sent() and s.erp.count("B-2") == 0


def test_ledger_locked_while_recording_a_failure_keeps_the_real_reason(tmp_path):
    s = Setup(tmp_path, broken={("fail", "B-2")})
    s.h.api.post_faults["B-2"] = [NonRetryableError("料號不存在", code="validation_error")]
    agent, report = s.run()
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert r.error_code == "validation_error" and "料號不存在" in r.error
    assert "帳本" in r.error and "database is locked" in r.error


def test_ledger_locked_after_an_ambiguous_api_call_does_not_claim_it_was_never_sent(tmp_path):
    """The API timed out after the ERP had committed; then the ledger fails before the browser can check."""
    s = Setup(tmp_path)
    s.h.api.post_faults["B-2"] = ["commit_then_timeout"]
    s.hooks.at("committed", "B-2", lambda: s.ledger.broken.add(("record_attempt", "B-2")))
    agent, report = s.run()
    assert_batch_survived(agent, report)
    r = report.results[1]
    assert (r.error_code, r.route_used) == ("ledger_unavailable", Route.API)
    assert "可能已送達 ERP" in r.error and "沒有送出" not in r.error
    assert s.erp.count("B-2") == 1 and s.h.worker.submits == []


def test_ledger_failure_during_a_half_open_trial_does_not_lock_the_api_out(tmp_path):
    """The failing order was the breaker's one trial call; the slot must be given back."""
    s = Setup(tmp_path, breaker_threshold=1, breaker_cooldown_s=0, broken={("record_attempt", "B-2")})
    s.h.api.post_faults["B-1"] = [FallbackRequired("503", code="api_http_503")]  # opens the breaker
    agent, report = s.run()
    assert_batch_survived(agent, report)
    assert [r.route_used for r in report.results[2:]] == [Route.API] * 3


# --------------------------------------------------------------------------- never send without the lease
@pytest.mark.parametrize("order_type, moment", [("retail", "looked_up"), ("wholesale", "form_filled")])
def test_run_that_lost_its_lease_does_not_send(tmp_path, order_type, moment):
    """The lease runs out between "not in the ERP yet" and the create request, and a rival takes over."""
    s = Setup(tmp_path, order_type)
    s.hooks.at(moment, "B-2", s.rival_tries(seconds_later=3600))
    agent, report = s.run()
    assert s.rival_outcomes == [Acquire.PROCEED]
    r = report.results[1]
    assert "B-2" not in s.h.worker.submits and s.erp.count("B-2") == 0, "sending now belongs to the rival"
    assert (r.error_code, r.erp_order_no, r.route_used) == ("ledger_lease_lost", None, Route.NONE)
    assert_batch_survived(agent, report)
    assert s.ledger.get("B-2").lease_owner == "rival-run", "the rival's entry is left alone"


@pytest.mark.parametrize("order_type, moment", [("retail", "looked_up"), ("wholesale", "form_filled")])
def test_expired_lease_nobody_took_is_renewed_and_the_order_goes_through(tmp_path, order_type, moment):
    s = Setup(tmp_path, order_type)

    def slow() -> None:
        s.clock.now += 3600

    s.hooks.at(moment, "B-2", slow)
    agent, report = s.run()
    assert_batch_survived(agent, report, failed=0)
    assert report.results[1].status is Status.COMPLETED and s.erp.count("B-2") == 1


def test_nobody_can_take_over_while_the_submit_click_is_still_pending(tmp_path):
    """The click may wait for a modal up to the attempt's deadline, far beyond a 1-second lease.
    The lease confirmed before the click has to last that long, or the late click makes a second order."""
    s = Setup(tmp_path, "wholesale", browser_attempt_timeout_s=30)
    s.hooks.at("waiting_for_button", "B-2", s.rival_tries(seconds_later=29))
    agent, report = s.run()
    assert s.rival_outcomes == [Acquire.IN_PROGRESS]
    assert_batch_survived(agent, report, failed=0)
    assert report.results[1].status is Status.COMPLETED and s.erp.count("B-2") == 1


def test_renew_requires_the_lease(tmp_path):
    from agent.errors import LedgerError

    clock = Clock()
    ledger = IdempotencyLedger(tmp_path / "l.db", clock=clock)
    ledger.acquire("K", "h", "run-a", 60)
    ledger.renew("K", "run-a", 120)
    entry = ledger.get("K")
    assert (entry.lease_expires_at, entry.attempts) == (clock.now + 120, 0)
    with pytest.raises(LedgerError):
        ledger.renew("K", "run-b", 60)
    ledger.complete("K", "run-a", route_used="api", erp_order_no="SO-1")
    with pytest.raises(LedgerError):
        ledger.renew("K", "run-a", 60)


# --------------------------------------------------------------------------- absurd prices
@pytest.mark.parametrize("price", ["1e1000000", "-1e1000000", "1e999999", "1e-1000000"])
def test_absurd_price_fails_one_order_not_the_batch(tmp_path, price):
    s = Setup(tmp_path)
    raw = [o.model_dump(mode="json") for o in s.orders]
    raw[1]["unit_price"] = price
    s.orders = raw
    agent, report = s.run()
    assert_batch_survived(agent, report)
    assert (report.results[1].error_code, report.results[1].route_used) == ("invalid_input", Route.NONE)
    assert "B-2" not in s.sent()


@pytest.mark.parametrize("price", ["1000000.01", "-5", "0", "19.999"])
def test_prices_the_erp_should_judge_still_reach_the_erp(price):
    """The agent only stops values it cannot handle; business limits stay the ERP's decision (HTTP 400)."""
    assert order("P-1", unit_price=price).to_erp_api()["unit_price"] == price
