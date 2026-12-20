"""PlaywrightWorker against the real legacy backoffice (subprocess ERP + headless Chromium)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.browser_worker import PlaywrightWorker
from agent.config import AgentConfig
from agent.errors import NonRetryableError, OperationTimeout, RetryableError
from agent.models import OrderIn
from agent.observability import ArtifactStore, JsonLogger
from agent.resilience import Deadline

pytestmark = pytest.mark.integration


def make_order(key: str, **kw) -> OrderIn:
    base = dict(external_order_id=key, customer_code="C0007", sku="XYZ-0042", quantity=12,
                unit_price="120.50", order_type="wholesale")
    base.update(kw)
    return OrderIn(**base)


@pytest.fixture
def make_worker(erp_server, tmp_path):
    workers: list[PlaywrightWorker] = []

    def _make(**overrides) -> PlaywrightWorker:
        cfg = AgentConfig(
            erp_base_url=erp_server.base_url,
            artifacts_dir=str(tmp_path / "failures"),
            logs_dir=str(tmp_path / "logs"),
            **{"confirm_timeout_s": 3.0, "browser_attempt_timeout_s": 20.0, **overrides},
        )
        log = JsonLogger("itest", cfg.logs_dir)
        worker = PlaywrightWorker(cfg, ArtifactStore(cfg.artifacts_dir), log)
        workers.append(worker)
        return worker

    yield _make
    for w in workers:
        w.close()
        w.log.close()


def submit(worker: PlaywrightWorker, order: OrderIn, seconds: float = 20.0):
    calls: list[bool] = []
    outcome = worker.sync_order(order, deadline=Deadline(seconds), on_submit=lambda: calls.append(True))
    return outcome, calls


def test_creates_order_through_login_and_blocking_modal(erp_admin, make_worker):
    erp_admin.chaos(modal_rate=1, modal_after_min_ms=0, modal_after_max_ms=0)
    worker = make_worker()
    outcome, calls = submit(worker, make_order("IT-MODAL-1"))
    assert outcome.found_existing is False and outcome.erp_order_no.startswith("SO-")
    assert calls == [True]
    assert worker.modals_dismissed >= 1
    events = [e["event"] for e in worker.log.events]
    assert "legacy_login" in events and "modal_dismissed" in events
    stats = erp_admin.stats()
    assert stats["total_orders"] == 1 and stats["by_channel"] == {"web": 1}


def test_late_modal_is_handled(erp_admin, make_worker):
    erp_admin.chaos(modal_rate=1, modal_after_min_ms=200, modal_after_max_ms=900)
    worker = make_worker()
    for i in range(3):
        outcome, _ = submit(worker, make_order(f"IT-LATE-{i}"))
        assert outcome.found_existing is False
    assert erp_admin.stats()["total_orders"] == 3
    assert erp_admin.stats()["duplicate_external_ids"] == {}


def test_preflight_hit_skips_submit(erp_admin, make_worker):
    created = erp_admin.create_via_api(external_id="IT-PRE-1", customer_code="C0007", sku="XYZ-0042",
                                       quantity=12, unit_price="120.50", order_type="retail")
    worker = make_worker()
    outcome, calls = submit(worker, make_order("IT-PRE-1", order_type="retail"))
    assert outcome.found_existing is True
    assert outcome.erp_order_no == created["erp_order_no"]
    assert outcome.remote["quantity"] == "12" and outcome.remote["order_type"] == "retail"
    assert calls == [], "submit must not be clicked when the order already exists"
    assert erp_admin.stats()["total_orders"] == 1


def test_exact_match_does_not_confuse_prefixes(erp_admin, make_worker):
    for ext in ["IT-PFX-1", "IT-PFX-10", "IT-PFX-11"]:
        erp_admin.create_via_api(external_id=ext, customer_code="C0007", sku="XYZ-0042",
                                 quantity=1, unit_price="1.00", order_type="retail")
    worker = make_worker()
    assert worker.find_order("IT-PFX-1", Deadline(15))["external_id"] == "IT-PFX-1"
    assert worker.find_order("IT-PFX-2", Deadline(15)) is None


def test_freeze_times_out_with_artifacts_then_preflight_finds_it(erp_admin, make_worker):
    erp_admin.chaos(freeze_seconds=8, rules=[{"match": "IT-FRZ-*", "target": "web_submit", "fault": "freeze"}])
    worker = make_worker(confirm_timeout_s=2.0)
    with pytest.raises(OperationTimeout) as ei:
        submit(worker, make_order("IT-FRZ-1"))
    pngs = [p for p in ei.value.artifacts if p.endswith(".png")]
    htmls = [p for p in ei.value.artifacts if p.endswith(".html")]
    assert len(pngs) == 1 and len(htmls) == 1
    assert Path(pngs[0]).stat().st_size > 1000
    assert Path(pngs[0]).name.startswith("itest_IT-FRZ-1_")
    assert "處理中" in Path(htmls[0]).read_text(encoding="utf-8")  # the stuck spinner is in the DOM evidence
    assert ei.value.structural is False and ei.value.phase == "confirm"  # backend hung, the page was fine
    # The backend committed before hanging; the retry's pre-flight must see it.
    outcome, calls = submit(worker, make_order("IT-FRZ-1"))
    assert outcome.found_existing is True and calls == []
    assert erp_admin.stats()["total_orders"] == 1


def test_broken_backoffice_fails_with_evidence_and_writes_nothing(erp_admin, make_worker):
    erp_admin.chaos(rules=[{"match": "IT-BRK-*", "target": "web_submit", "fault": "broken"}])
    worker = make_worker(confirm_timeout_s=2.0)
    with pytest.raises(OperationTimeout) as ei:
        submit(worker, make_order("IT-BRK-1"))
    assert any(p.endswith(".png") for p in ei.value.artifacts)
    assert erp_admin.stats()["total_orders"] == 0
    assert ei.value.structural is False and ei.value.phase == "confirm"


def test_web_validation_error_is_non_retryable(erp_admin, make_worker):
    worker = make_worker()
    with pytest.raises(NonRetryableError) as ei:
        submit(worker, make_order("IT-BAD-1", sku="bad sku"))
    assert ei.value.code == "web_validation_error"
    assert "料號" in str(ei.value)
    assert any(p.endswith(".png") for p in ei.value.artifacts)
    assert erp_admin.stats()["total_orders"] == 0


def test_maxlength_truncation_is_caught_before_submit(erp_admin, make_worker):
    worker = make_worker()
    with pytest.raises(NonRetryableError) as ei:
        submit(worker, make_order("IT-TRUNC-1", customer_code="C00001"))  # input maxlength=5
    assert ei.value.code == "form_value_mismatch"
    assert erp_admin.stats()["total_orders"] == 0


def test_wrong_password_fails_fast(erp_admin, make_worker):
    worker = make_worker(legacy_password="wrong")
    with pytest.raises(NonRetryableError) as ei:
        submit(worker, make_order("IT-PWD-1"))
    assert ei.value.code == "legacy_login_failed"


def test_relogs_in_after_session_loss(erp_admin, make_worker, erp_server):
    worker = make_worker()
    submit(worker, make_order("IT-SESS-1"))
    worker._page.goto(f"{erp_server.base_url}/legacy/logout")  # session gone (expiry, server restart...)
    outcome, _ = submit(worker, make_order("IT-SESS-2"))
    assert outcome.found_existing is False
    assert [e["event"] for e in worker.log.events].count("legacy_login") == 2


def test_hard_deadline_bounds_a_slow_page(erp_admin, make_worker):
    erp_admin.chaos(delay_rate=1, delay_min_s=3, delay_max_s=3)
    worker = make_worker()
    import time

    started = time.monotonic()
    with pytest.raises(RetryableError) as ei:
        submit(worker, make_order("IT-SLOW-1"), seconds=2.0)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0 + 6.0, f"attempt overran its deadline: {elapsed:.1f}s"  # + artifact capture budget
    assert ei.value.code in {"browser_timeout", "operation_timeout"}
    assert erp_admin.stats()["total_orders"] == 0


def test_modal_visible_at_submit_time_does_not_stall(erp_admin, make_worker, erp_server):
    """Regression: explicitly dismissing the modal raced the locator handler, and the explicit
    click then waited for the already-hidden OK button until the step timed out."""
    import time

    erp_admin.chaos(modal_rate=1, modal_after_min_ms=10000, modal_after_max_ms=10000)  # in DOM, shown by us
    worker = make_worker(browser_step_timeout_s=5.0)
    order = make_order("IT-RACE-1")
    worker.find_order(order.external_order_id, Deadline(15))  # logs in
    page = worker._page
    page.goto(f"{erp_server.base_url}/legacy/orders/new")
    worker._fill_and_verify(page, order, Deadline(15))
    page.evaluate("document.getElementById('divNotice').style.display = 'block'")

    started = time.monotonic()
    worker._click_submit(page, Deadline(15))
    assert time.monotonic() - started < 4.0
    assert worker._await_confirmation(page, Deadline(15)).startswith("SO-")
    assert worker.modals_dismissed == 1
    assert erp_admin.stats()["total_orders"] == 1


def test_changed_ui_is_a_structural_failure_with_evidence(erp_admin, make_worker):
    """The vendor renamed every id (ui_revision 2025): the agent's selectors find nothing.
    That is the signal the browser circuit breaker counts."""
    erp_admin.chaos(ui_revision="2025")
    worker = make_worker(browser_step_timeout_s=2.0)
    with pytest.raises(OperationTimeout) as ei:
        submit(worker, make_order("IT-UI-1"))
    assert ei.value.structural is True
    assert ei.value.phase == "preflight"  # the order list is the first page it reads
    assert ei.value.ambiguous is False  # nothing was sent
    assert any(p.endswith(".png") for p in ei.value.artifacts)
    html = next(p for p in ei.value.artifacts if p.endswith(".html"))
    assert 'id="tblOrderList"' in Path(html).read_text(encoding="utf-8")  # the evidence shows the new ids
    assert erp_admin.stats()["total_orders"] == 0


def test_step_cut_short_by_the_attempt_deadline_is_not_structural(erp_admin, make_worker):
    """A step that times out only because the attempt's budget ran out says nothing about the page."""
    erp_admin.chaos(ui_revision="2025")
    worker = make_worker(browser_step_timeout_s=12.0)
    worker.start()  # launch outside the budget, as a warm worker would be
    with pytest.raises(OperationTimeout) as ei:
        submit(worker, make_order("IT-UI-2"), seconds=1.5)
    assert ei.value.structural is False
