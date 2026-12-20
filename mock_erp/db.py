"""SQLite persistence for the mock ERP.

``orders.external_id`` is deliberately NOT unique: the legacy ERP never de-duplicated,
so any duplicate-prevention seen in tests is the agent's doing, not the database's.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id      TEXT    NOT NULL,
    customer_code    TEXT    NOT NULL,
    sku              TEXT    NOT NULL,
    quantity         INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL,
    order_type       TEXT    NOT NULL,
    created_via      TEXT    NOT NULL,
    created_at       TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_external_id ON orders(external_id);

CREATE TABLE IF NOT EXISTS legacy_sessions (
    token       TEXT PRIMARY KEY,
    username    TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);
"""


def erp_order_no(row_id: int) -> str:
    return f"SO-{row_id:06d}"


@dataclass(frozen=True)
class OrderRow:
    id: int
    external_id: str
    customer_code: str
    sku: str
    quantity: int
    unit_price_cents: int
    order_type: str
    created_via: str
    created_at: str

    @property
    def erp_order_no(self) -> str:
        return erp_order_no(self.id)

    @property
    def unit_price(self) -> str:
        return f"{self.unit_price_cents // 100}.{self.unit_price_cents % 100:02d}"

    def to_dict(self) -> dict:
        return {
            "erp_order_no": self.erp_order_no,
            "external_id": self.external_id,
            "customer_code": self.customer_code,
            "sku": self.sku,
            "quantity": self.quantity,
            "unit_price": self.unit_price,
            "order_type": self.order_type,
            "created_via": self.created_via,
            "created_at": self.created_at,
        }


class ErpDatabase:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
        finally:
            conn.close()

    # -- orders -----------------------------------------------------------------
    def insert_order(
        self,
        *,
        external_id: str,
        customer_code: str,
        sku: str,
        quantity: int,
        unit_price_cents: int,
        order_type: str,
        created_via: str,
    ) -> OrderRow:
        created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO orders (external_id, customer_code, sku, quantity, unit_price_cents,"
                " order_type, created_via, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (external_id, customer_code, sku, quantity, unit_price_cents, order_type, created_via, created_at),
            )
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (cur.lastrowid,)).fetchone()
        return OrderRow(**dict(row))

    def find_by_external_id(self, external_id: str) -> list[OrderRow]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE external_id = ? ORDER BY id", (external_id,)
            ).fetchall()
        return [OrderRow(**dict(r)) for r in rows]

    def search(self, query: str, *, exact: bool, page: int, page_size: int) -> tuple[list[OrderRow], int]:
        where, params = "", ()
        if query:
            if exact:
                where, params = "WHERE external_id = ?", (query,)
            else:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                where, params = "WHERE external_id LIKE ? ESCAPE '\\'", (f"%{escaped}%",)
        with self._conn() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM orders {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM orders {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, page_size, max(page - 1, 0) * page_size),
            ).fetchall()
        return [OrderRow(**dict(r)) for r in rows], total

    def stats(self) -> dict:
        with self._conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            dups = conn.execute(
                "SELECT external_id, COUNT(*) AS n FROM orders GROUP BY external_id HAVING n > 1"
            ).fetchall()
            by_via = conn.execute("SELECT created_via, COUNT(*) FROM orders GROUP BY created_via").fetchall()
        return {
            "total_orders": total,
            "duplicate_external_ids": {r["external_id"]: r["n"] for r in dups},
            "by_channel": {r[0]: r[1] for r in by_via},
        }

    def reset(self) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM orders")
            conn.execute("DELETE FROM legacy_sessions")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'orders'")

    # -- sessions ---------------------------------------------------------------
    def create_session(self, username: str, ttl_s: float) -> str:
        token = secrets.token_urlsafe(24)
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO legacy_sessions (token, username, created_at, expires_at) VALUES (?,?,?,?)",
                (token, username, now, now + ttl_s),
            )
        return token

    def session_user(self, token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT username, expires_at FROM legacy_sessions WHERE token = ?", (token,)
            ).fetchone()
        if row is None or row["expires_at"] < time.time():
            return None
        return row["username"]

    def delete_session(self, token: Optional[str]) -> None:
        if token:
            with self._conn() as conn:
                conn.execute("DELETE FROM legacy_sessions WHERE token = ?", (token,))
