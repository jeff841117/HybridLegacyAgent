"""HybridSyncAgent: API first, browser fallback, never a duplicate order.

Per-order flow and the meaning of every result field: docs/blueprint.md §2.3–2.4.
"""

from __future__ import annotations

import random
import sqlite3
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional, Protocol, Union

from pydantic import ValidationError

from .api_client import ErpApiClient
from .browser_worker import BrowserOutcome, PlaywrightWorker
from .config import AgentConfig
from .errors import FallbackRequired, LedgerError, NonRetryableError, RemoteAlreadyExists, RetryableError, SyncError
from .ledger import Acquire, IdempotencyLedger
from .models import OrderIn, Route, Status, SyncResult
from .observability import ArtifactStore, JsonLogger, stderr_or_none
from .report import RunReport
from .resilience import CircuitBreaker, Deadline, backoff_delay


class ApiClientLike(Protocol):
    def get_order(self, external_id: str, deadline: Optional[Deadline] = None) -> Optional[dict]: ...
    def create_order(self, order: OrderIn, deadline: Optional[Deadline] = None) -> dict: ...
    def close(self) -> None: ...


class BrowserWorkerLike(Protocol):
    def sync_order(self, order: OrderIn, *, deadline: Deadline, on_submit: Callable[[], None]) -> BrowserOutcome: ...
    def close(self) -> None: ...


WorkerFactory = Callable[[AgentConfig, ArtifactStore, JsonLogger], BrowserWorkerLike]


# Everything the local ledger can throw at us: the lease is gone, or SQLite itself failed
# (locked, disk full, damaged file).
_LEDGER_ERRORS = (LedgerError, sqlite3.Error)

# How much longer than the attempt's own deadline the lease confirmed before a create request lasts:
# time for a request sent at the very last moment to be written by the ERP.
_LEASE_MARGIN_S = 5.0


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


class _Unexpected(Exception):
    def __init__(self, original: BaseException):
        super().__init__(repr(original))
        self.original = original

    def as_retryable(self) -> RetryableError:
        return RetryableError(f"unexpected error: {self.original!r}", code="unexpected_error", ambiguous=True)


@dataclass(frozen=True)
class _Outcome:
    erp_order_no: str
    found_existing: bool
    remote: Optional[dict] = None


@dataclass
class _Attempt:
    """Mutable bookkeeping for one order within one run."""

    order: OrderIn
    attempts: int = 0
    retries: int = 0
    api_allowed: bool = True
    submitted_route: Optional[Route] = None  # last route whose create request may have been accepted
    last_route: Optional[Route] = None
    fallback_reason: Optional[str] = None
    artifacts: list[str] = field(default_factory=list)
    last_error: Optional[SyncError] = None
    browser_granted: bool = False  # passed the browser breaker once; keeps the browser for its retries
    # What this order's last browser attempt says about the legacy UI: "structural" (broken),
    # "healthy" (the page worked up to a registered submit), None (no verdict).
    browser_verdict: Optional[str] = None


def _browser_verdict(exc: SyncError) -> Optional[str]:
    if exc.structural:
        return "structural"
    # The click registered and only the answer was missing (or the form itself rejected the data,
    # or read back a truncated value): the page is fine, whatever the backend did.
    if exc.phase == "confirm" or exc.code == "form_value_mismatch":
        return "healthy"
    return None  # launch failure, attempt deadline, a bug: says nothing about the UI


def _ledger_reason(exc: Exception) -> str:
    if isinstance(exc, LedgerError):
        return "租約已由另一個執行接手"
    return f"本機帳本無法存取（{exc}）"


class HybridSyncAgent:
    def __init__(
        self,
        config: AgentConfig,
        *,
        run_id: Optional[str] = None,
        api_client: Optional[ApiClientLike] = None,
        worker_factory: Optional[WorkerFactory] = None,
        ledger: Optional[IdempotencyLedger] = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.run_id = run_id or new_run_id()
        self.log = JsonLogger(self.run_id, config.logs_dir, echo=stderr_or_none(config.log_to_stderr))
        self.artifacts = ArtifactStore(config.artifacts_dir)
        self.ledger = ledger or IdempotencyLedger(config.ledger_path)
        self.api = api_client or ErpApiClient(
            config.erp_base_url,
            config.api_key,
            timeout_s=config.api_timeout_s,
            connect_timeout_s=config.api_connect_timeout_s,
        )
        self._worker_factory: WorkerFactory = worker_factory or (lambda c, a, l: PlaywrightWorker(c, a, l))
        self._worker: Optional[BrowserWorkerLike] = None
        self.browser_launches = 0
        self.breaker = CircuitBreaker(config.breaker_threshold, config.breaker_cooldown_s, clock=clock)
        self.browser_breaker = CircuitBreaker(
            config.browser_breaker_threshold, config.browser_breaker_cooldown_s, clock=clock
        )
        self.browser_breaker_opens = 0
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._clock = clock

    # -- lifecycle -------------------------------------------------------------------
    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()
            self._worker = None
        self.api.close()
        self.log.close()

    def __enter__(self) -> "HybridSyncAgent":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _browser(self) -> BrowserWorkerLike:
        # Lazy: a batch that never needs the browser never pays for Chromium.
        if self._worker is None:
            self._worker = self._worker_factory(self.config, self.artifacts, self.log)
            self.browser_launches += 1
        return self._worker

    # -- batch -----------------------------------------------------------------------
    def run(
        self,
        orders: Iterable[Union[OrderIn, dict[str, Any]]],
        on_result: Optional[Callable[[SyncResult], None]] = None,
    ) -> RunReport:
        started = datetime.now(timezone.utc)
        self.log.event("run_started", config={k: v for k, v in self.config.model_dump().items() if "password" not in k and "key" not in k})
        results = []
        for o in orders:
            results.append(self.sync_one(o))
            if on_result:
                on_result(results[-1])
        report = RunReport(
            run_id=self.run_id,
            started_at=started.isoformat(timespec="seconds"),
            finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            results=results,
            browser_launches=self.browser_launches,
            browser_breaker_state=self.browser_breaker.state,
            browser_breaker_opens=self.browser_breaker_opens,
            browser_breaker_threshold=self.config.browser_breaker_threshold,
            log_path=str(self.log.path),
        )
        self.log.event("run_finished", summary=report.summary())
        return report

    # -- one order ---------------------------------------------------------------------
    def sync_one(self, raw: Union[OrderIn, dict[str, Any]]) -> SyncResult:
        t0 = self._clock()
        try:
            order = raw if isinstance(raw, OrderIn) else OrderIn.model_validate(raw)
        except ValidationError as exc:
            order_id = str(raw.get("external_order_id", "?")) if isinstance(raw, dict) else "?"
            return self._finish(
                t0, order_id, Status.FAILED, Route.NONE, 0, error_code="invalid_input", error=str(exc).splitlines()[0]
            )

        key = order.external_order_id
        try:
            acq = self.ledger.acquire(key, order.payload_hash(), self.run_id, self.config.lease_s)
        except _LEDGER_ERRORS as exc:
            return self._ledger_failed(t0, key, exc)
        if acq.outcome is Acquire.ALREADY_COMPLETED:
            self.log.event("preflight_hit", order_id=key, source="local_ledger", erp_order_no=acq.entry.erp_order_no)
            return self._finish(
                t0, key, Status.COMPLETED, Route.SKIPPED, 0, erp_order_no=acq.entry.erp_order_no, duplicate_blocked=True
            )
        if acq.outcome is Acquire.CONFLICT:
            return self._finish(
                t0, key, Status.FAILED, Route.NONE, 0, error_code="idempotency_conflict",
                error="same external_order_id was already used with a different payload",
            )
        if acq.outcome is Acquire.IN_PROGRESS:
            return self._finish(
                t0, key, Status.FAILED, Route.NONE, 0, error_code="in_progress_elsewhere",
                error=f"another run ({acq.entry.lease_owner}) holds the lease",
            )
        if acq.reclaimed_stale_lease:
            self.log.event("stale_lease_reclaimed", level="WARN", order_id=key, previous_owner=acq.entry.lease_owner)

        st = _Attempt(order)
        try:
            return self._sync_acquired(t0, st)
        except _LEDGER_ERRORS as exc:
            return self._ledger_failed(t0, key, exc, st)

    def _sync_acquired(self, t0: float, st: _Attempt) -> SyncResult:
        """Attempts for an order whose lease this run holds. A ledger error raised in here means the
        lease could not be confirmed before the next step, so the order stops there."""
        order, key = st.order, st.order.external_order_id
        while st.attempts < self.config.max_attempts:
            route = st.last_route = self._choose_route(st)
            if route is Route.BROWSER and not self._browser_gate(st):
                return self._short_circuit(t0, st)
            st.attempts += 1
            self.ledger.record_attempt(key, self.run_id, self.config.lease_s)
            self.log.event("attempt_start", order_id=key, attempt=st.attempts, route=route.value)
            try:
                outcome = self._run_route(route, st)
            except FallbackRequired as exc:
                self._on_fallback(st, exc)
                continue  # seamless: switch route right away, no backoff
            except NonRetryableError as exc:
                st.artifacts += exc.artifacts
                self.log.event("attempt_failed", level="ERROR", order_id=key, attempt=st.attempts, route=route.value,
                               error_code=exc.code, retryable=False, structural=exc.structural, error=str(exc))
                note = self._record_failure(key, f"{exc.code}: {exc}")
                return self._finish(t0, key, Status.FAILED, st.submitted_route or route, st.attempts,
                                    error_code=exc.code, error=f"{exc}{note}", st=st)
            except (RetryableError, _Unexpected) as exc:
                if isinstance(exc, _Unexpected):
                    exc = exc.as_retryable()
                st.artifacts += exc.artifacts
                st.last_error = exc
                self.log.event("attempt_failed", level="WARN", order_id=key, attempt=st.attempts, route=route.value,
                               error_code=exc.code, retryable=True, ambiguous=exc.ambiguous,
                               structural=exc.structural, error=str(exc), artifacts=exc.artifacts)
                if st.attempts < self.config.max_attempts:
                    st.retries += 1
                    delay = backoff_delay(st.retries, base_s=self.config.backoff_base_s,
                                          cap_s=self.config.backoff_cap_s, rng=self._rng)
                    self.log.event("backoff", order_id=key, retry=st.retries, delay_s=delay)
                    self._sleep(delay)
                continue

            # success
            erp_no, found_existing = outcome.erp_order_no, outcome.found_existing
            route_used = (st.submitted_route or Route.SKIPPED) if found_existing else route
            if found_existing:
                self.log.event("preflight_hit", order_id=key, source=route.value, erp_order_no=erp_no,
                               after_submit=st.submitted_route is not None)
                diffs = order.diff_remote(outcome.remote or {})
                if diffs:
                    # Same key, different content (local state was lost, or upstream reused an id).
                    # Never "fix" it by creating another order: stop and surface it.
                    msg = f"ERP already has {erp_no} for this key but with different {', '.join(diffs)}"
                    self.log.event("remote_payload_mismatch", level="ERROR", order_id=key, erp_order_no=erp_no,
                                   fields=diffs, remote=outcome.remote)
                    note = self._record_failure(key, f"remote_payload_mismatch: {msg}")
                    return self._finish(t0, key, Status.FAILED, route_used, st.attempts, erp_order_no=erp_no,
                                        duplicate_blocked=True, error_code="remote_payload_mismatch",
                                        error=f"{msg}{note}", st=st)
            try:
                self.ledger.complete(key, self.run_id, route_used=route_used.value, erp_order_no=erp_no,
                                     detail="preflight hit" if found_existing else f"created via {route.value}")
            except _LEDGER_ERRORS as exc:
                # The order IS in the ERP. Keep its number, so nobody takes this failure for "not sent".
                self._log_ledger_error("complete", key, exc, erp_order_no=erp_no)
                return self._finish(t0, key, Status.FAILED, route_used, st.attempts, erp_order_no=erp_no,
                                    duplicate_blocked=found_existing, error_code="ledger_not_closed",
                                    error=f"訂單已在 ERP（{erp_no}），但本機帳本未能結案：{_ledger_reason(exc)}。"
                                          "請勿手動重送，下次執行會先查重", st=st)
            return self._finish(t0, key, Status.COMPLETED, route_used, st.attempts, erp_order_no=erp_no,
                                duplicate_blocked=found_existing, st=st)

        err = st.last_error
        code = err.code if err else "retries_exhausted"
        note = self._record_failure(key, f"retries_exhausted: {code}")
        return self._finish(t0, key, Status.FAILED, st.submitted_route or st.last_route or Route.NONE, st.attempts,
                            error_code="retries_exhausted", error=f"last error {code}: {err}{note}", st=st)

    # -- ledger trouble ---------------------------------------------------------------------
    def _confirm_lease(self, st: _Attempt, deadline: Deadline) -> None:
        """Called right before every create request; raises if another run took the order over.
        The renewed lease outlasts this attempt's deadline, and nothing is sent after the deadline
        (e.g. a click that waits for a modal), so no other run can start on the order meanwhile."""
        lease_s = max(self.config.lease_s, deadline.remaining() + _LEASE_MARGIN_S)
        self.ledger.renew(st.order.external_order_id, self.run_id, lease_s)

    def _log_ledger_error(self, operation: str, key: str, exc: Exception, **fields: Any) -> None:
        self.log.event("ledger_error", level="ERROR", order_id=key, operation=operation, error=repr(exc), **fields)

    def _record_failure(self, key: str, error: str) -> str:
        """Mark the order FAILED in the ledger. If that fails too, the order's own error stays the
        reported one; the returned note is added to it."""
        try:
            self.ledger.fail(key, self.run_id, error=error)
            return ""
        except _LEDGER_ERRORS as exc:
            self._log_ledger_error("fail", key, exc)
            return f"（另外，本機帳本未能記下這次失敗：{_ledger_reason(exc)}）"

    def _ledger_failed(self, t0: float, key: str, exc: Exception, st: Optional[_Attempt] = None) -> SyncResult:
        """The ledger could not confirm that this order is ours, so nothing more is sent for it."""
        self._log_ledger_error("before_send", key, exc)
        self.breaker.release_trial()  # the API route may have been granted its one half-open trial
        submitted = st.submitted_route if st else None
        if submitted:
            sent = f"先前經由 {submitted.value} 的建單請求可能已送達 ERP，下次執行會先查重再決定"
        else:
            sent = "這次執行沒有任何建單請求被 ERP 受理"
        return self._finish(
            t0, key, Status.FAILED, submitted or Route.NONE, st.attempts if st else 0,
            error_code="ledger_lease_lost" if isinstance(exc, LedgerError) else "ledger_unavailable",
            error=f"{_ledger_reason(exc)}，已停止處理這筆訂單；{sent}", st=st,
        )

    # -- routes ---------------------------------------------------------------------------
    def _run_route(self, route: Route, st: _Attempt) -> _Outcome:
        try:
            if route is Route.API:
                return self._attempt_api(st)
            return self._attempt_browser(st)
        except (SyncError, *_LEDGER_ERRORS):
            raise
        except Exception as exc:  # noqa: BLE001 - a bug must not kill the batch; retry is safe (pre-flight first)
            self.log.event("unexpected_error", level="ERROR", order_id=st.order.external_order_id,
                           route=route.value, error=repr(exc), traceback=traceback.format_exc(limit=5))
            raise _Unexpected(exc) from exc

    def _choose_route(self, st: _Attempt) -> Route:
        if not st.api_allowed:
            return Route.BROWSER
        if self.breaker.allow():
            return Route.API
        st.api_allowed = False
        st.fallback_reason = st.fallback_reason or "circuit_open"
        self.log.event("fallback", order_id=st.order.external_order_id, reason="circuit_open",
                       breaker_state=self.breaker.state)
        return Route.BROWSER

    def _attempt_api(self, st: _Attempt) -> _Outcome:
        order = st.order
        deadline = Deadline(self.config.api_timeout_s * 3, clock=self._clock)
        try:
            existing = self.api.get_order(order.external_order_id, deadline)
            if existing:
                self.breaker.record_success()
                return _Outcome(existing["erp_order_no"], True, existing)
            self._confirm_lease(st, deadline)
            try:
                created = self.api.create_order(order, deadline)
            except RemoteAlreadyExists:
                again = self.api.get_order(order.external_order_id, deadline) or {}
                self.breaker.record_success()
                return _Outcome(again.get("erp_order_no", "UNKNOWN"), True, again)
            self.breaker.record_success()
            return _Outcome(created["erp_order_no"], False)
        except NonRetryableError:
            self.breaker.record_success()  # the API answered; it is healthy, the data is not
            raise
        except FallbackRequired as exc:
            if exc.ambiguous:
                st.submitted_route = Route.API
            if exc.counts_toward_breaker:
                if self.breaker.record_failure():
                    self.log.event("circuit_open", level="WARN", order_id=order.external_order_id,
                                   cooldown_s=self.config.breaker_cooldown_s, last_error=exc.code)
            else:
                self.breaker.release_trial()
            raise
        except Exception:
            self.breaker.release_trial()
            raise

    def _attempt_browser(self, st: _Attempt) -> _Outcome:
        deadline = Deadline(self.config.browser_attempt_timeout_s, clock=self._clock)

        def on_submit() -> None:
            self._confirm_lease(st, deadline)
            st.submitted_route = Route.BROWSER

        try:
            outcome = self._browser().sync_order(st.order, deadline=deadline, on_submit=on_submit)
        except SyncError as exc:
            st.browser_verdict = _browser_verdict(exc)
            raise
        except Exception:
            st.browser_verdict = None
            raise
        st.browser_verdict = "healthy"
        return _Outcome(outcome.erp_order_no, outcome.found_existing, outcome.remote)

    # -- browser circuit breaker -------------------------------------------------------------
    def _browser_gate(self, st: _Attempt) -> bool:
        """May this order use the browser? Asked once per order: a granted order keeps the
        browser for all its retries, so a half-open trial is one whole order."""
        if st.browser_granted:
            return True
        state = self.browser_breaker.state
        if not self.browser_breaker.allow():
            return False
        st.browser_granted = True
        if state == CircuitBreaker.HALF_OPEN:
            self.log.event("browser_circuit_half_open", level="WARN", order_id=st.order.external_order_id,
                           note="cooldown over: this order is the trial")
        return True

    def _settle_browser_breaker(self, st: _Attempt) -> None:
        """Called once when an order that used the browser finishes."""
        bb = self.browser_breaker
        key = st.order.external_order_id
        if st.browser_verdict == "structural":
            was = bb.state
            opened = bb.record_failure()
            self.log.event("browser_structural_failure", level="WARN", order_id=key,
                           consecutive=bb.consecutive_failures, threshold=bb.threshold,
                           last_error=st.last_error.code if st.last_error else None)
            if opened:
                self.browser_breaker_opens += 1
                self.log.event("browser_circuit_open", level="ERROR", order_id=key,
                               consecutive=bb.consecutive_failures, threshold=bb.threshold,
                               cooldown_s=bb.cooldown_s, reopened=was == CircuitBreaker.HALF_OPEN,
                               note="browser orders fail fast with CIRCUIT_OPEN; API orders are not affected")
        elif st.browser_verdict == "healthy":
            if bb.state != CircuitBreaker.CLOSED:
                self.log.event("browser_circuit_closed", order_id=key, previous_state=bb.state,
                               note="trial order got through the legacy UI")
            elif bb.consecutive_failures:
                self.log.event("browser_structural_streak_reset", order_id=key,
                               previous_consecutive=bb.consecutive_failures)
            bb.record_success()
        else:
            bb.release_trial()

    def _short_circuit(self, t0: float, st: _Attempt) -> SyncResult:
        key = st.order.external_order_id
        bb = self.browser_breaker
        msg = (f"browser circuit is {bb.state} after {bb.threshold} orders in a row failed on the legacy UI; "
               "the browser was not opened")
        if st.submitted_route:
            msg += (f"; an earlier create request via {st.submitted_route.value} may have reached the ERP, "
                    "the next run checks for it before sending anything")
        self.log.event("browser_short_circuited", level="WARN", order_id=key, breaker_state=bb.state,
                       attempts=st.attempts, fallback_reason=st.fallback_reason,
                       maybe_submitted_via=st.submitted_route.value if st.submitted_route else None)
        note = self._record_failure(key, f"browser_circuit_open: {msg}")
        return self._finish(t0, key, Status.CIRCUIT_OPEN, st.submitted_route or Route.NONE, st.attempts,
                            error_code="browser_circuit_open", error=f"{msg}{note}", st=st)

    def _on_fallback(self, st: _Attempt, exc: FallbackRequired) -> None:
        st.api_allowed = False
        st.fallback_reason = st.fallback_reason or exc.code
        self.log.event("fallback", order_id=st.order.external_order_id, attempt=st.attempts, reason=exc.code,
                       ambiguous=exc.ambiguous, error=str(exc), to="browser")

    # -- result -----------------------------------------------------------------------------
    def _finish(
        self,
        t0: float,
        order_id: str,
        status: Status,
        route: Route,
        attempts: int,
        *,
        erp_order_no: Optional[str] = None,
        duplicate_blocked: bool = False,
        error_code: Optional[str] = None,
        error: Optional[str] = None,
        st: Optional[_Attempt] = None,
    ) -> SyncResult:
        if st is not None and st.browser_granted:
            self._settle_browser_breaker(st)
        artifacts = list(st.artifacts) if st else []
        pngs = [a for a in artifacts if a.endswith(".png")]
        result = SyncResult(
            run_id=self.run_id,
            order_id=order_id,
            status=status,
            route_used=route,
            attempts=attempts,
            latency_ms=int((self._clock() - t0) * 1000),
            erp_order_no=erp_order_no,
            duplicate_blocked=duplicate_blocked,
            fallback_reason=st.fallback_reason if st else None,
            error_code=error_code,
            error=error,
            artifact_path=pngs[-1] if pngs else (artifacts[-1] if artifacts else None),
            artifacts=artifacts,
        )
        level = {Status.COMPLETED: "INFO", Status.CIRCUIT_OPEN: "WARN"}.get(status, "ERROR")
        self.log.event("order_result", level=level, **result.log_fields())
        return result
