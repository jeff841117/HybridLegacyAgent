"""Deadline, exponential backoff and a small circuit breaker. All clocks/RNGs injectable."""

from __future__ import annotations

import random
import time
from typing import Callable, Optional

from .errors import OperationTimeout


class Deadline:
    """Hard time budget for one attempt. Each step asks for ``timeout_ms(cap)`` so the
    sum of all steps can never exceed the budget."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + seconds
        self.seconds = seconds

    def remaining(self) -> float:
        return self._end - self._clock()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def timeout_s(self, cap_s: float, *, what: str = "step") -> float:
        left = self.remaining()
        if left <= 0:
            raise OperationTimeout(f"hard deadline of {self.seconds:.1f}s exceeded before {what}", ambiguous=False)
        return min(cap_s, left)

    def timeout_ms(self, cap_s: float, *, what: str = "step") -> float:
        return self.timeout_s(cap_s, what=what) * 1000


def backoff_delay(retry_number: int, *, base_s: float, cap_s: float, rng: Optional[random.Random] = None) -> float:
    """Exponential backoff with "equal jitter": ``min(cap, base*2^(n-1)) * U[0.5, 1.0]``."""
    if retry_number < 1:
        raise ValueError("retry_number starts at 1")
    raw = min(cap_s, base_s * (2 ** (retry_number - 1)))
    factor = (rng or random).uniform(0.5, 1.0)
    return round(raw * factor, 3)


class CircuitBreaker:
    """CLOSED -> (threshold consecutive failures) -> OPEN -> (cooldown) -> HALF_OPEN -> CLOSED/OPEN."""

    CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"

    def __init__(self, threshold: int, cooldown_s: float, clock: Callable[[], float] = time.monotonic):
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._half_open_in_flight = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return self.CLOSED
        if self._clock() - self._opened_at >= self.cooldown_s:
            return self.HALF_OPEN
        return self.OPEN

    @property
    def consecutive_failures(self) -> int:
        return self._failures

    def allow(self) -> bool:
        state = self.state
        if state == self.CLOSED:
            return True
        if state == self.HALF_OPEN and not self._half_open_in_flight:
            self._half_open_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._half_open_in_flight = False

    def record_failure(self) -> bool:
        """Returns True if this failure opened (or re-opened) the circuit."""
        self._failures += 1
        was_half_open = self._half_open_in_flight
        self._half_open_in_flight = False
        if was_half_open or self._failures >= self.threshold:
            self._opened_at = self._clock()
            return True
        return False

    def release_trial(self) -> None:
        """A half-open trial ended without a verdict on API health (e.g. 501 for one order)."""
        self._half_open_in_flight = False
