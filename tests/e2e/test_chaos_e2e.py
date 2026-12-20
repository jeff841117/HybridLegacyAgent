"""End-to-end chaos run: real ERP subprocess in Chaos Mode + real Chromium.

Three runs against the same ERP:
  run 1  21 mixed orders (incl. resends and a payload conflict) with random modal/delay/freeze
  run 2  the same batch again with the same local ledger      -> nothing new may reach the ERP
  run 3  local ledger wiped AND API lookups down (503)        -> browser list pre-flight must
                                                                 still stop every duplicate
Then the ERP's SQLite file is opened directly to prove there is no duplicate external_id.

Seed: HLA_E2E_SEED (default 20261218). Evidence: artifacts/failures/ and artifacts/logs/ (run record
e2e_last_run.json goes there too; HLA_UPDATE_RECORDS=1 refreshes the committed copy the README quotes).
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections import Counter
from pathlib import Path

import httpx
import pytest

from agent import AgentConfig, HybridSyncAgent, Route, Status
from agent.report import render_summary
from mock_erp.runner import ErpProcess, find_free_port
from scenario import CHAOS_PROFILE, build_batch, chaos_rules, unique_valid_ids

from .records import write_record

pytestmark = pytest.mark.e2e

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = PROJECT_ROOT / "artifacts" / "failures"
LOGS = PROJECT_ROOT / "artifacts" / "logs"
SEED = int(os.environ.get("HLA_E2E_SEED", "20261218"))


def _agent_config(base_url: str, ledger: Path) -> AgentConfig:
    return AgentConfig(
        erp_base_url=base_url,
        ledger_path=str(ledger),
        artifacts_dir=str(ARTIFACTS),
        logs_dir=str(LOGS),
        api_timeout_s=2.0,
        confirm_timeout_s=6.0,
        browser_attempt_timeout_s=30.0,
        max_attempts=4,
        backoff_base_s=0.5,
        backoff_cap_s=4.0,
    )


@pytest.fixture(scope="module")
def chaos_runs(tmp_path_factory):
    root = tmp_path_factory.mktemp("e2e")
    prefix = f"E2E{SEED % 10000:04d}{uuid.uuid4().hex[:4].upper()}"
    batch = build_batch(prefix)
    env = {
        "ERP_CHAOS": "1",
        "ERP_CHAOS_MODAL_RATE": str(CHAOS_PROFILE["modal_rate"]),
        "ERP_CHAOS_DELAY_RATE": str(CHAOS_PROFILE["delay_rate"]),
        "ERP_CHAOS_FREEZE_RATE": str(CHAOS_PROFILE["freeze_rate"]),
        "ERP_FREEZE_SECONDS": str(CHAOS_PROFILE["freeze_seconds"]),
        "ERP_API_STALL_SECONDS": str(CHAOS_PROFILE["api_stall_seconds"]),
        "ERP_CHAOS_SEED": str(SEED),
        "ERP_CHAOS_RULES": json.dumps(chaos_rules(prefix)),
    }
    erp_db = root / "erp.db"
    with ErpProcess(find_free_port(), erp_db, env=env, log_path=root / "erp.log") as erp:
        chaos_cfg = httpx.get(f"{erp.base_url}/__admin/chaos").json()
        assert chaos_cfg["modal_rate"] > 0 and chaos_cfg["delay_rate"] > 0 and chaos_cfg["freeze_rate"] > 0

        ledger = root / "ledger.db"
        orders = [c.order for c in batch]
        rerun = [c.order for c in batch if c.kind != "broken"]

        with HybridSyncAgent(_agent_config(erp.base_url, ledger), run_id=f"{prefix}-run1") as a1:
            run1 = a1.run(orders)
            events1 = list(a1.log.events)
        rows_after_run1 = _erp_rows(erp_db, prefix)

        with HybridSyncAgent(_agent_config(erp.base_url, ledger), run_id=f"{prefix}-run2") as a2:
            run2 = a2.run(rerun)

        # Lose the local ledger AND take the API lookup down: only the web list can save us now.
        httpx.put(f"{erp.base_url}/__admin/chaos", json={"api_get_mode": "unavailable"}).raise_for_status()
        by_code = {c.code: c for c in batch if c.kind not in {"duplicate", "conflict"}}
        changed = next(c.order for c in batch if c.kind == "conflict")
        run3_orders = [changed] + [c.order for code, c in by_code.items() if code not in {"R02", "B01"}]
        with HybridSyncAgent(_agent_config(erp.base_url, root / "fresh-ledger.db"), run_id=f"{prefix}-run3") as a3:
            run3 = a3.run(run3_orders)
            events3 = list(a3.log.events)

    for report in (run1, run2, run3):
        print(render_summary(report))
    data = {
        "prefix": prefix, "seed": SEED, "batch": batch, "erp_db": erp_db,
        "run1": run1, "run2": run2, "run3": run3, "events1": events1, "events3": events3,
        "rows_after_run1": rows_after_run1,
    }
    _write_evidence(data)
    return data


def _erp_rows(db: Path, prefix: str) -> list[tuple[str, str]]:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT external_id, created_via FROM orders WHERE external_id LIKE ? ORDER BY id", (f"{prefix}-%",)
        ).fetchall()


def _write_evidence(data: dict) -> None:
    out = {"seed": data["seed"], "prefix": data["prefix"]}
    for name in ("run1", "run2", "run3"):
        report = data[name]
        out[name] = {"run_id": report.run_id, "summary": report.summary(), "log": report.log_path}
    rows = _erp_rows(data["erp_db"], data["prefix"])
    out["erp_rows"] = len(rows)
    out["erp_duplicates"] = {k: n for k, n in Counter(r[0] for r in rows).items() if n > 1}
    write_record("e2e_last_run.json", out)


def _by_code(report, prefix: str) -> dict[str, list]:
    out: dict[str, list] = {}
    for r in report.results:
        out.setdefault(r.order_id.removeprefix(f"{prefix}-"), []).append(r)
    return out


# ----------------------------------------------------------------------------- invariants
def test_erp_has_zero_duplicates_and_exactly_the_valid_orders(chaos_runs):
    prefix = chaos_runs["prefix"]
    with sqlite3.connect(chaos_runs["erp_db"]) as conn:
        dups = conn.execute(
            "SELECT external_id, COUNT(*) FROM orders WHERE external_id LIKE ? GROUP BY external_id HAVING COUNT(*) > 1",
            (f"{prefix}-%",),
        ).fetchall()
        ids = {r[0] for r in conn.execute("SELECT external_id FROM orders WHERE external_id LIKE ?", (f"{prefix}-%",))}
    assert dups == [], f"duplicate orders in ERP: {dups}"
    assert ids == unique_valid_ids(chaos_runs["batch"])
    assert f"{prefix}-X01" not in ids and f"{prefix}-B01" not in ids


def test_reruns_never_reach_the_erp(chaos_runs):
    prefix = chaos_runs["prefix"]
    assert _erp_rows(chaos_runs["erp_db"], prefix) == chaos_runs["rows_after_run1"]


# ----------------------------------------------------------------------------- run 1 routing
def test_run1_routes_follow_the_decision_table(chaos_runs):
    prefix, run1 = chaos_runs["prefix"], chaos_runs["run1"]
    assert len(run1.results) >= 15
    by = _by_code(run1, prefix)

    for code in ("R01", "R02", "R03", "R04", "R05", "R06"):
        first = by[code][0]
        assert (first.status, first.route_used, first.attempts) == (Status.COMPLETED, Route.API, 1), first

    for code, reason in [("W01", "api_not_implemented"), ("W02", "api_not_implemented"), ("W03", "api_not_implemented"),
                         ("W04", "api_not_implemented"), ("U01", "api_http_503"), ("U02", "api_http_503")]:
        first = by[code][0]
        assert first.status is Status.COMPLETED and first.route_used is Route.BROWSER, first
        assert first.fallback_reason == reason

    ghost = by["T01"][0]
    assert (ghost.status, ghost.route_used, ghost.duplicate_blocked) == (Status.COMPLETED, Route.API, True), ghost
    assert ghost.fallback_reason == "api_timeout"


def test_run1_fake_freeze_is_recovered_without_resubmitting(chaos_runs):
    by = _by_code(chaos_runs["run1"], chaos_runs["prefix"])
    for code in ("F01", "F02"):
        r = by[code][0]
        assert (r.status, r.route_used, r.duplicate_blocked) == (Status.COMPLETED, Route.BROWSER, True), r
        assert r.attempts >= 3
        assert r.artifact_path and Path(r.artifact_path).exists()


def test_run1_invalid_order_fails_fast_without_browser(chaos_runs):
    prefix = chaos_runs["prefix"]
    x = _by_code(chaos_runs["run1"], prefix)["X01"][0]
    assert (x.status, x.route_used, x.attempts, x.error_code) == (Status.FAILED, Route.API, 1, "validation_error")
    browser_attempts = [e for e in chaos_runs["events1"]
                        if e.get("order_id") == f"{prefix}-X01" and e["event"] == "attempt_start" and e["route"] == "browser"]
    assert browser_attempts == []


def test_run1_resends_and_conflicts_are_blocked(chaos_runs):
    by = _by_code(chaos_runs["run1"], chaos_runs["prefix"])
    for code in ("R01", "W01", "F01"):
        resend = by[code][1]
        assert (resend.status, resend.route_used, resend.attempts, resend.duplicate_blocked) == (
            Status.COMPLETED, Route.SKIPPED, 0, True)
    conflict = by["R02"][1]
    assert (conflict.status, conflict.error_code) == (Status.FAILED, "idempotency_conflict")


def test_deliberate_failure_leaves_screenshots_in_artifacts_failures(chaos_runs):
    prefix, run1 = chaos_runs["prefix"], chaos_runs["run1"]
    broken = _by_code(run1, prefix)["B01"][0]
    assert (broken.status, broken.error_code) == (Status.FAILED, "retries_exhausted")
    pngs = [Path(p) for p in broken.artifacts if p.endswith(".png")]
    htmls = [Path(p) for p in broken.artifacts if p.endswith(".html")]
    assert len(pngs) == 3 and len(htmls) == 3  # one pair per browser attempt
    for png in pngs:
        assert png.parent.resolve() == ARTIFACTS.resolve()
        assert png.name.startswith(f"{run1.run_id}_{prefix}-B01_")
        assert png.stat().st_size > 1000 and png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    on_disk = sorted(ARTIFACTS.glob(f"{run1.run_id}_*.png"))
    assert len(on_disk) == len(run1.summary()["screenshots"])


def test_chaos_actually_happened(chaos_runs):
    events = chaos_runs["events1"] + chaos_runs["events3"]
    kinds = Counter(e["event"] for e in events)
    assert kinds["modal_dismissed"] >= 1, "no modal ever blocked the agent: chaos mode not effective"
    assert kinds["fallback"] >= 7
    assert kinds["backoff"] >= 1


# ----------------------------------------------------------------------------- reruns
def test_run2_same_ledger_skips_everything(chaos_runs):
    run2 = chaos_runs["run2"]
    for r in run2.results:
        code = r.order_id.split("-")[-1]
        if code == "X01":
            assert r.status is Status.FAILED and r.error_code == "validation_error"
        elif r.error_code == "idempotency_conflict":
            assert r.status is Status.FAILED
        else:
            assert (r.status, r.route_used, r.attempts) == (Status.COMPLETED, Route.SKIPPED, 0), r


def test_run3_lost_ledger_and_api_down_still_no_duplicates(chaos_runs):
    prefix, run3 = chaos_runs["prefix"], chaos_runs["run3"]
    by = _by_code(run3, prefix)
    mismatch = by["R02"][0]
    assert (mismatch.status, mismatch.error_code, mismatch.duplicate_blocked) == (
        Status.FAILED, "remote_payload_mismatch", True)
    for code, results in by.items():
        if code in {"R02", "X01"}:
            continue
        r = results[0]
        assert (r.status, r.route_used, r.duplicate_blocked) == (Status.COMPLETED, Route.SKIPPED, True), r
    x = by["X01"][0]
    assert x.status is Status.FAILED and x.error_code == "web_validation_error"
    kinds = Counter(e["event"] for e in chaos_runs["events3"])
    assert kinds["circuit_open"] >= 1, "API lookups kept failing; the breaker should have opened"


def test_every_order_result_log_line_has_required_fields(chaos_runs):
    for report in (chaos_runs["run1"], chaos_runs["run3"]):
        lines = [json.loads(l) for l in Path(report.log_path).read_text(encoding="utf-8").splitlines()]
        results = [l for l in lines if l["event"] == "order_result"]
        assert len(results) == len(report.results)
        for rec in results:
            for key in ("run_id", "order_id", "route_used", "attempts", "latency_ms", "status", "artifact_path"):
                assert key in rec
