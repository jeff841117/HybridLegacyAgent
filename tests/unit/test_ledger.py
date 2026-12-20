from __future__ import annotations

import threading

import pytest

from agent.errors import LedgerError
from agent.ledger import Acquire, IdempotencyLedger


class FakeClock:
    def __init__(self, t: float = 1_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def ledger(tmp_path, clock):
    return IdempotencyLedger(tmp_path / "ledger.db", clock=clock)


def test_new_key_proceeds_and_completes(ledger):
    res = ledger.acquire("K1", "h1", "run-a", lease_s=60)
    assert res.outcome is Acquire.PROCEED and res.previous_status is None
    assert ledger.get("K1").status == "PENDING"
    assert ledger.record_attempt("K1", "run-a", 60) == 1
    ledger.complete("K1", "run-a", route_used="api", erp_order_no="SO-000001")
    entry = ledger.get("K1")
    assert (entry.status, entry.route_used, entry.erp_order_no, entry.lease_owner) == ("COMPLETED", "api", "SO-000001", None)


def test_completed_is_terminal(ledger):
    ledger.acquire("K1", "h1", "run-a", 60)
    ledger.complete("K1", "run-a", route_used="api", erp_order_no="SO-1")
    again = ledger.acquire("K1", "h1", "run-b", 60)
    assert again.outcome is Acquire.ALREADY_COMPLETED
    assert again.entry.erp_order_no == "SO-1"
    with pytest.raises(LedgerError):
        ledger.fail("K1", "run-a", error="late failure")
    assert ledger.get("K1").status == "COMPLETED"


def test_same_key_different_payload_is_conflict(ledger):
    ledger.acquire("K1", "h1", "run-a", 60)
    assert ledger.acquire("K1", "DIFFERENT", "run-b", 60).outcome is Acquire.CONFLICT
    assert ledger.get("K1").lease_owner == "run-a"  # untouched


def test_live_lease_blocks_other_runs_until_it_expires(ledger, clock):
    ledger.acquire("K1", "h1", "run-a", lease_s=60)
    assert ledger.acquire("K1", "h1", "run-b", 60).outcome is Acquire.IN_PROGRESS
    clock.t += 61  # run-a crashed and its lease ran out
    res = ledger.acquire("K1", "h1", "run-b", 60)
    assert res.outcome is Acquire.PROCEED and res.reclaimed_stale_lease
    assert ledger.get("K1").lease_owner == "run-b"
    with pytest.raises(LedgerError):  # the crashed run can no longer write
        ledger.complete("K1", "run-a", route_used="api", erp_order_no="SO-9")


def test_failed_can_be_retried_and_attempts_accumulate(ledger):
    ledger.acquire("K1", "h1", "run-a", 60)
    ledger.record_attempt("K1", "run-a", 60)
    ledger.record_attempt("K1", "run-a", 60)
    ledger.fail("K1", "run-a", error="retries_exhausted")
    assert ledger.get("K1").status == "FAILED"
    res = ledger.acquire("K1", "h1", "run-b", 60)
    assert res.outcome is Acquire.PROCEED and res.previous_status == "FAILED"
    assert ledger.record_attempt("K1", "run-b", 60) == 3
    ledger.complete("K1", "run-b", route_used="browser", erp_order_no="SO-2")
    transitions = [(e["from_status"], e["to_status"]) for e in ledger.events("K1")]
    assert transitions == [(None, "PENDING"), ("PENDING", "FAILED"), ("FAILED", "PENDING"), ("PENDING", "COMPLETED")]


def test_record_attempt_requires_lease(ledger):
    ledger.acquire("K1", "h1", "run-a", 60)
    with pytest.raises(LedgerError):
        ledger.record_attempt("K1", "run-b", 60)


def test_concurrent_acquire_has_exactly_one_winner(tmp_path):
    path = tmp_path / "shared.db"
    IdempotencyLedger(path)  # create schema once
    barrier = threading.Barrier(8)
    outcomes: list[Acquire] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        ledger = IdempotencyLedger(path)  # separate connection per "process"
        barrier.wait()
        res = ledger.acquire("HOT-KEY", "h", f"run-{i}", 60)
        with lock:
            outcomes.append(res.outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count(Acquire.PROCEED) == 1
    assert outcomes.count(Acquire.IN_PROGRESS) == 7
