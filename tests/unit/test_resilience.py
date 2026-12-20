from __future__ import annotations

import random

import pytest

from agent.errors import OperationTimeout
from agent.resilience import CircuitBreaker, Deadline, backoff_delay


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_backoff_grows_exponentially_with_jitter_and_cap():
    rng = random.Random(0)
    for n, raw in [(1, 0.5), (2, 1.0), (3, 2.0), (4, 4.0), (5, 8.0), (6, 8.0), (10, 8.0)]:
        d = backoff_delay(n, base_s=0.5, cap_s=8.0, rng=rng)
        assert raw * 0.5 <= d <= raw, (n, d)
    with pytest.raises(ValueError):
        backoff_delay(0, base_s=1, cap_s=1)


def test_deadline_caps_each_step_and_then_expires():
    clock = FakeClock()
    dl = Deadline(10, clock=clock)
    assert dl.timeout_s(4) == 4
    clock.t = 8
    assert dl.timeout_s(4) == pytest.approx(2)  # only 2s of budget left
    assert dl.timeout_ms(4) == pytest.approx(2000)
    clock.t = 10.5
    assert dl.expired()
    with pytest.raises(OperationTimeout):
        dl.timeout_s(4)


def test_circuit_breaker_lifecycle():
    clock = FakeClock()
    cb = CircuitBreaker(threshold=3, cooldown_s=30, clock=clock)
    assert cb.allow()
    assert cb.record_failure() is False
    assert cb.record_failure() is False
    assert cb.record_failure() is True  # third consecutive failure opens it
    assert cb.state == "open" and not cb.allow()

    clock.t = 31
    assert cb.state == "half_open"
    assert cb.allow() is True   # one trial
    assert cb.allow() is False  # no second concurrent trial
    assert cb.record_failure() is True  # trial failed -> open again
    assert not cb.allow()

    clock.t = 62
    assert cb.allow()
    cb.record_success()
    assert cb.state == "closed" and cb.allow()


def test_success_resets_consecutive_count():
    cb = CircuitBreaker(threshold=2, cooldown_s=30, clock=FakeClock())
    cb.record_failure()
    cb.record_success()
    assert cb.record_failure() is False
    assert cb.state == "closed"


def test_release_trial_does_not_change_state():
    clock = FakeClock()
    cb = CircuitBreaker(threshold=1, cooldown_s=5, clock=clock)
    cb.record_failure()
    clock.t = 6
    assert cb.allow()
    cb.release_trial()  # e.g. a 501 for one order: no verdict on API health
    assert cb.allow()
