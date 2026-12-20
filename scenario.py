"""The mixed demo/E2E batch: every path through the agent, plus chaos rules that force them.

Each order id is ``{prefix}-{code}``; the chaos rules are scoped to the prefix so a shared
ERP is not affected outside this batch.

| code      | what it exercises                                   | expected outcome                                  |
|-----------|-----------------------------------------------------|---------------------------------------------------|
| R01..R06  | healthy API                                         | route=api                                         |
| W01..W04  | wholesale -> API 501 (not implemented)              | route=browser, fallback=api_not_implemented       |
| U01..U02  | API POST 503                                        | route=browser, fallback=api_http_503              |
| T01       | API POST commits, then times out (ghost write)      | route=api, duplicate_blocked (browser pre-flight) |
| F01..F02  | browser submit commits, then the page freezes       | route=browser, duplicate_blocked, screenshots     |
| X01       | invalid SKU -> API 400                              | FAILED fast, browser never touched                |
| B01       | backoffice broken (submit returns 500, spins)       | FAILED after retries, screenshots every attempt   |
| R01/W01/F01 again | the upstream re-sends                       | route=skipped_idempotent                          |
| R02 (qty changed) | same id, different payload                  | FAILED idempotency_conflict                       |
"""

from __future__ import annotations

from dataclasses import dataclass

# Random chaos on top of the deterministic rules ("Chaos Mode").
CHAOS_PROFILE = {
    "modal_rate": 0.6,
    "delay_rate": 0.4,
    "delay_min_s": 1.0,
    "delay_max_s": 3.0,
    "freeze_rate": 0.2,
    "freeze_seconds": 15.0,
    "api_stall_seconds": 6.0,
}


@dataclass(frozen=True)
class Case:
    code: str
    kind: str
    order: dict


def chaos_rules(prefix: str) -> list[dict]:
    return [
        {"match": f"{prefix}-U*", "target": "api_post", "fault": "503"},
        {"match": f"{prefix}-T*", "target": "api_post", "fault": "timeout_commit"},
        {"match": f"{prefix}-F*", "target": "web_submit", "fault": "freeze"},
        {"match": f"{prefix}-B*", "target": "web_submit", "fault": "broken"},
    ]


def _order(prefix: str, code: str, n: int, *, wholesale: bool = False, **kw) -> dict:
    o = {
        "external_order_id": f"{prefix}-{code}",
        "customer_code": f"C{1000 + n:04d}",
        "sku": f"{'WHL' if wholesale else 'ABC'}-{n:04d}",
        "quantity": n * 3 if wholesale else n,
        "unit_price": f"{n * 10 + 0.5:.2f}",
        "order_type": "wholesale" if wholesale else "retail",
    }
    o.update(kw)
    return o


def build_batch(prefix: str) -> list[Case]:
    """21 orders, interleaved so API failures never line up three in a row (keeps the breaker closed)."""
    o = lambda code, n, kind, **kw: Case(code, kind, _order(prefix, code, n, **kw))  # noqa: E731
    first = [
        o("R01", 1, "api"),
        o("W01", 2, "fallback_501", wholesale=True),
        o("U01", 3, "fallback_503"),
        o("R02", 4, "api"),
        o("T01", 5, "ghost_write"),
        o("W02", 6, "fallback_501", wholesale=True),
        o("R03", 7, "api"),
        o("U02", 8, "fallback_503"),
        o("F01", 9, "freeze", wholesale=True),
        o("R04", 10, "api"),
        o("X01", 11, "invalid", sku="abc_123"),
        o("W03", 12, "fallback_501", wholesale=True),
        o("R05", 13, "api"),
        o("F02", 14, "freeze", wholesale=True),
        o("W04", 15, "fallback_501", wholesale=True),
        o("R06", 16, "api"),
        o("B01", 17, "broken", wholesale=True),
    ]
    by_code = {c.code: c for c in first}
    resend = [Case(code, "duplicate", dict(by_code[code].order)) for code in ("R01", "W01", "F01")]
    conflict = Case("R02", "conflict", {**by_code["R02"].order, "quantity": 999})
    return first + resend + [conflict]


VALID_KINDS = {"api", "fallback_501", "fallback_503", "ghost_write", "freeze"}


def unique_valid_ids(batch: list[Case]) -> set[str]:
    return {c.order["external_order_id"] for c in batch if c.kind in VALID_KINDS}
