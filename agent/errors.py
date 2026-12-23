"""Error taxonomy. Every failure is classified into exactly one of these before the
orchestrator decides what to do (see docs/blueprint.md §3)."""

from __future__ import annotations

from typing import Optional


class SyncError(Exception):
    """Base class. ``code`` is a stable machine-readable reason used in logs and results."""

    code = "sync_error"

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        ambiguous: bool = False,
        artifacts: Optional[list[str]] = None,
        structural: bool = False,
    ):
        super().__init__(message)
        if code:
            self.code = code
        # True when a create request may have been committed even though we saw a failure.
        self.ambiguous = ambiguous
        # True when a browser step failed because the page is not what we expect (an element
        # never appeared, a click found nothing, the page did not load) - the signature of a
        # changed legacy UI. Counts toward the browser circuit breaker. Waiting for the result
        # after a registered submit is never structural: that is the backend, not the page.
        self.structural = structural
        # Browser step the failure happened in (preflight / form / submit / confirm); set by the worker.
        self.phase: Optional[str] = None
        self.artifacts: list[str] = list(artifacts or [])


class NonRetryableError(SyncError):
    """Fail fast: bad data, bad credentials. Retrying or switching route cannot help."""

    code = "non_retryable"


class FallbackRequired(SyncError):
    """The current route (the REST API) cannot serve this order; degrade to the browser."""

    code = "fallback_required"

    def __init__(self, message: str, *, counts_toward_breaker: bool = True, **kwargs):
        super().__init__(message, **kwargs)
        # 501 for one order type says nothing about API health, so it must not trip the breaker.
        self.counts_toward_breaker = counts_toward_breaker


class RetryableError(SyncError):
    """Transient failure on the current route; back off and try again (pre-flight first)."""

    code = "retryable"


class OperationTimeout(RetryableError):
    """A single attempt ran past its hard deadline."""

    code = "operation_timeout"


class RemoteAlreadyExists(SyncError):
    """The ERP reported the order already exists (HTTP 409)."""

    code = "already_exists"


class LedgerError(Exception):
    """This run does not hold the lease it needs: another run took the order over. The order fails
    with its own error_code (see docs/blueprint.md §3.3); the rest of the batch goes on."""
