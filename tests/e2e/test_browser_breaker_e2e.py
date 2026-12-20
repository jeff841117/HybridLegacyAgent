"""End-to-end: the ERP vendor shipped a UI update (every id renamed) mid-life.

Real ERP subprocess started with ERP_UI_REVISION=2025 + real API client + real Chromium.
Batch (arrival order): W01 W02 W03 W04 R01 W05 R02 W06 R03
  W* wholesale orders: the API answers 501, so they need the browser -> the browser finds none
     of its selectors. W01-W03 fail on the UI (with retries and screenshots) and open the
     browser circuit breaker; from W04 on they must fail fast (CIRCUIT_OPEN) without the browser.
  R* retail orders: the API takes them, before and after the breaker opened.
Evidence: artifacts/logs/e2e_breaker_last_run.json; HLA_UPDATE_RECORDS=1 refreshes the committed copy
artifacts/e2e_breaker_last_run.json that the README quotes.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

import pytest

from agent import AgentConfig, HybridSyncAgent, Route, Status
from agent.report import render_summary
from mock_erp.runner import ErpProcess, find_free_port

from .records import write_record

pytestmark = pytest.mark.e2e

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FAST_FAIL_MS = 200  # "milliseconds, not seconds": one local API round trip, no browser


def _order(key: str, wholesale: bool) -> dict:
    return {"external_order_id": key, "customer_code": "C0100", "sku": "WHL-0100" if wholesale else "ABC-0100",
            "quantity": 10 if wholesale else 1, "unit_price": "25.00",
            "order_type": "wholesale" if wholesale else "retail"}


@pytest.fixture(scope="module")
def ui_changed_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("e2e-breaker")
    prefix = f"UI{uuid.uuid4().hex[:4].upper()}"
    codes = ["W01", "W02", "W03", "W04", "R01", "W05", "R02", "W06", "R03"]
    batch = [_order(f"{prefix}-{c}", wholesale=c.startswith("W")) for c in codes]
    erp_db = root / "erp.db"
    with ErpProcess(find_free_port(), erp_db, env={"ERP_UI_REVISION": "2025"}, log_path=root / "erp.log") as erp:
        cfg = AgentConfig(
            erp_base_url=erp.base_url,
            ledger_path=str(root / "ledger.db"),
            artifacts_dir=str(root / "failures"),
            logs_dir=str(root / "logs"),
            browser_step_timeout_s=2.0,  # each failing selector waits 2 s instead of 12 s: keeps the test short
            backoff_base_s=0.1,
            backoff_cap_s=0.5,
        )
        with HybridSyncAgent(cfg, run_id=f"{prefix}-run") as agent:
            report = agent.run(batch)
            events = list(agent.log.events)
    by_code = {r.order_id.split("-", 1)[1]: r for r in report.results}
    summary = report.summary()
    write_record("e2e_breaker_last_run.json",
                 {"summary": summary, "results": [r.model_dump(mode="json") for r in report.results]}, indent=1)
    print(render_summary(report))
    return {"report": report, "by_code": by_code, "events": events, "erp_db": erp_db, "summary": summary}


def test_first_three_browser_orders_fail_on_the_changed_ui(ui_changed_run):
    for code in ("W01", "W02", "W03"):
        r = ui_changed_run["by_code"][code]
        assert (r.status, r.error_code, r.attempts) == (Status.FAILED, "retries_exhausted", 4), r
        assert "browser_timeout" in r.error
        assert any(p.endswith(".png") for p in r.artifacts) and all(Path(p).is_file() for p in r.artifacts)
    structural = [e for e in ui_changed_run["events"] if e["event"] == "browser_structural_failure"]
    assert [e["consecutive"] for e in structural] == [1, 2, 3]
    failed_attempts = [e for e in ui_changed_run["events"] if e["event"] == "attempt_failed" and e["route"] == "browser"]
    assert failed_attempts and all(e["structural"] for e in failed_attempts)


def test_from_the_fourth_browser_order_on_it_fails_fast_without_the_browser(ui_changed_run):
    events = ui_changed_run["events"]
    for code in ("W04", "W05", "W06"):
        r = ui_changed_run["by_code"][code]
        assert (r.status, r.error_code, r.route_used) == (Status.CIRCUIT_OPEN, "browser_circuit_open", Route.NONE), r
        assert r.attempts == 1  # the API attempt (501); no browser attempt, no retry
        assert r.latency_ms < FAST_FAIL_MS, r
        assert r.artifacts == []
        browser_attempts = [e for e in events if e["event"] == "attempt_start" and e["order_id"] == r.order_id
                            and e["route"] == "browser"]
        assert browser_attempts == []
    opened = [e for e in events if e["event"] == "browser_circuit_open"]
    assert len(opened) == 1 and opened[0]["order_id"].endswith("-W03")
    assert ui_changed_run["report"].browser_launches == 1  # launched for W01, never again


def test_api_orders_go_through_before_and_after_the_breaker_opened(ui_changed_run):
    for code in ("R01", "R02", "R03"):
        r = ui_changed_run["by_code"][code]
        assert (r.status, r.route_used, r.attempts) == (Status.COMPLETED, Route.API, 1), r


def test_erp_got_only_the_api_orders_and_no_duplicate(ui_changed_run):
    with sqlite3.connect(ui_changed_run["erp_db"]) as conn:
        rows = conn.execute("SELECT external_id, created_via FROM orders ORDER BY id").fetchall()
        dups = conn.execute(
            "SELECT external_id, COUNT(*) FROM orders GROUP BY external_id HAVING COUNT(*) > 1").fetchall()
    assert [(eid.split("-", 1)[1], via) for eid, via in rows] == [("R01", "api"), ("R02", "api"), ("R03", "api")]
    assert dups == []


def test_summary_and_log_show_the_breaker(ui_changed_run):
    s = ui_changed_run["summary"]
    assert (s["completed"], s["failed"], s["circuit_open"]) == (3, 3, 3)
    assert s["browser_breaker"] == {"state": "open", "opened": 1, "threshold": 3, "short_circuited": 3}
    table = render_summary(ui_changed_run["report"])
    assert "OPEN（本次開啟 1 次" in table and "熔斷快速中斷 (CIRCUIT_OPEN)" in table
    finished = [e for e in ui_changed_run["events"] if e["event"] == "run_finished"][0]
    assert finished["summary"]["browser_breaker"]["state"] == "open"
    short = [e["order_id"].split("-", 1)[1] for e in ui_changed_run["events"] if e["event"] == "browser_short_circuited"]
    assert short == ["W04", "W05", "W06"]
