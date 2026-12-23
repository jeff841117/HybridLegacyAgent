"""Local idempotency ledger (SQLite). Implements the state machine in docs/blueprint.md §2.

Every read-decide-write happens inside one ``BEGIN IMMEDIATE`` transaction, so two agent
processes sharing the file can never both hold the lease for the same key.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Iterator, Optional

from .errors import LedgerError

SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_ledger (
    idempotency_key   TEXT PRIMARY KEY,
    payload_hash      TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('PENDING','COMPLETED','FAILED')),
    route_used        TEXT,
    erp_order_no      TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    lease_owner       TEXT,
    lease_expires_at  REAL,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key  TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    from_status      TEXT,
    to_status        TEXT NOT NULL,
    detail           TEXT,
    at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_key ON sync_events(idempotency_key);
"""

PENDING, COMPLETED, FAILED = "PENDING", "COMPLETED", "FAILED"


class Acquire(str, Enum):
    PROCEED = "proceed"
    ALREADY_COMPLETED = "already_completed"
    CONFLICT = "conflict"
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class LedgerEntry:
    idempotency_key: str
    payload_hash: str
    status: str
    route_used: Optional[str]
    erp_order_no: Optional[str]
    attempts: int
    last_error: Optional[str]
    lease_owner: Optional[str]
    lease_expires_at: Optional[float]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AcquireResult:
    outcome: Acquire
    entry: Optional[LedgerEntry]
    previous_status: Optional[str] = None  # None = brand-new key
    reclaimed_stale_lease: bool = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class IdempotencyLedger:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    @staticmethod
    def _entry(row: Optional[sqlite3.Row]) -> Optional[LedgerEntry]:
        return LedgerEntry(**dict(row)) if row is not None else None

    def _event(self, conn, key: str, run_id: str, from_status: Optional[str], to_status: str, detail: str = ""):
        conn.execute(
            "INSERT INTO sync_events (idempotency_key, run_id, from_status, to_status, detail, at) VALUES (?,?,?,?,?,?)",
            (key, run_id, from_status, to_status, detail, _now_iso()),
        )

    # -- public API -----------------------------------------------------------
    def get(self, key: str) -> Optional[LedgerEntry]:
        with self._conn() as conn:
            return self._entry(conn.execute("SELECT * FROM sync_ledger WHERE idempotency_key = ?", (key,)).fetchone())

    def acquire(self, key: str, payload_hash: str, run_id: str, lease_s: float) -> AcquireResult:
        now = self._clock()
        with self._tx() as conn:
            row = self._entry(conn.execute("SELECT * FROM sync_ledger WHERE idempotency_key = ?", (key,)).fetchone())
            if row is None:
                ts = _now_iso()
                conn.execute(
                    "INSERT INTO sync_ledger (idempotency_key, payload_hash, status, attempts, lease_owner,"
                    " lease_expires_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (key, payload_hash, PENDING, 0, run_id, now + lease_s, ts, ts),
                )
                self._event(conn, key, run_id, None, PENDING, "acquired")
                entry = self._entry(conn.execute("SELECT * FROM sync_ledger WHERE idempotency_key = ?", (key,)).fetchone())
                return AcquireResult(Acquire.PROCEED, entry, previous_status=None)

            if row.payload_hash != payload_hash:
                return AcquireResult(Acquire.CONFLICT, row, previous_status=row.status)
            if row.status == COMPLETED:
                return AcquireResult(Acquire.ALREADY_COMPLETED, row, previous_status=COMPLETED)

            stale = row.status == PENDING and (row.lease_expires_at or 0) <= now
            if row.status == PENDING and not stale and row.lease_owner != run_id:
                return AcquireResult(Acquire.IN_PROGRESS, row, previous_status=PENDING)

            conn.execute(
                "UPDATE sync_ledger SET status = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ?"
                " WHERE idempotency_key = ?",
                (PENDING, run_id, now + lease_s, _now_iso(), key),
            )
            detail = "reclaimed stale lease" if stale else ("retry after FAILED" if row.status == FAILED else "re-entered")
            self._event(conn, key, run_id, row.status, PENDING, detail)
            entry = self._entry(conn.execute("SELECT * FROM sync_ledger WHERE idempotency_key = ?", (key,)).fetchone())
            return AcquireResult(Acquire.PROCEED, entry, previous_status=row.status, reclaimed_stale_lease=stale)

    def record_attempt(self, key: str, run_id: str, lease_s: float) -> int:
        """Count one attempt and renew the lease. Returns the cumulative attempt count."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sync_ledger SET attempts = attempts + 1, lease_expires_at = ?, updated_at = ?"
                " WHERE idempotency_key = ? AND status = ? AND lease_owner = ?",
                (self._clock() + lease_s, _now_iso(), key, PENDING, run_id),
            )
            if cur.rowcount != 1:
                raise LedgerError(f"lease for {key!r} is not held by run {run_id!r}")
            return conn.execute("SELECT attempts FROM sync_ledger WHERE idempotency_key = ?", (key,)).fetchone()[0]

    def renew(self, key: str, run_id: str, lease_s: float) -> None:
        """Prove this run still holds the lease and extend it, in one step. An expired lease nobody
        took over is renewed; one that was taken over raises LedgerError."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sync_ledger SET lease_expires_at = ?, updated_at = ?"
                " WHERE idempotency_key = ? AND status = ? AND lease_owner = ?",
                (self._clock() + lease_s, _now_iso(), key, PENDING, run_id),
            )
            if cur.rowcount != 1:
                raise LedgerError(f"lease for {key!r} is not held by run {run_id!r}")

    def complete(self, key: str, run_id: str, *, route_used: str, erp_order_no: Optional[str], detail: str = "") -> None:
        self._finish(key, run_id, COMPLETED, route_used=route_used, erp_order_no=erp_order_no, error=None, detail=detail)

    def fail(self, key: str, run_id: str, *, error: str) -> None:
        self._finish(key, run_id, FAILED, route_used=None, erp_order_no=None, error=error, detail=error)

    def _finish(self, key, run_id, to_status, *, route_used, erp_order_no, error, detail) -> None:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sync_ledger SET status = ?, route_used = COALESCE(?, route_used),"
                " erp_order_no = COALESCE(?, erp_order_no), last_error = ?, lease_owner = NULL,"
                " lease_expires_at = NULL, updated_at = ?"
                " WHERE idempotency_key = ? AND status = ? AND lease_owner = ?",
                (to_status, route_used, erp_order_no, error, _now_iso(), key, PENDING, run_id),
            )
            if cur.rowcount != 1:
                raise LedgerError(f"cannot move {key!r} to {to_status}: lease not held by run {run_id!r}")
            self._event(conn, key, run_id, PENDING, to_status, detail)

    def events(self, key: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT run_id, from_status, to_status, detail, at FROM sync_events"
                " WHERE idempotency_key = ? ORDER BY id",
                (key,),
            ).fetchall()
        return [dict(r) for r in rows]
