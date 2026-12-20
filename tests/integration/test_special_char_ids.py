"""Regression: upstream ids with URL-special characters against the real mock ERP.

Before the fix the API pre-flight sent "PO-7#2" as "PO-7": the ERP answered for PO-7, and the
agent reported PO-7#2 as an already-existing order (COMPLETED, PO-7's ERP number) although it
was never created. The ERP only accepts [A-Za-z0-9_-] ids, so the right outcome is a rejection.
"""

from __future__ import annotations

import pytest

from agent.config import AgentConfig
from agent.models import Route, Status
from agent.orchestrator import HybridSyncAgent

CONTENT = dict(customer_code="C0001", sku="ABC-1234", quantity=2, unit_price="10.00")


@pytest.fixture
def agent(erp_server, tmp_path):
    cfg = AgentConfig(
        erp_base_url=erp_server.base_url,
        ledger_path=str(tmp_path / "ledger.db"),
        artifacts_dir=str(tmp_path / "failures"),
        logs_dir=str(tmp_path / "logs"),
        backoff_base_s=0.05,
        backoff_cap_s=0.1,
    )
    with HybridSyncAgent(cfg, run_id="special-ids") as a:
        yield a


@pytest.mark.parametrize(
    "external_id, error_code",
    [
        ("PO-7#2", "validation_error"),  # API: GET finds nothing -> POST -> 400 fail-fast
        ("PO-7?line=2", "validation_error"),
        ("PO-7/2", "web_validation_error"),  # "/" is not routable by the ERP API -> browser -> form rejects it
    ],
)
def test_id_with_special_characters_is_never_matched_to_another_order(erp_admin, agent, external_id, error_code):
    erp_admin.create_via_api(external_id="PO-7", order_type="retail", **CONTENT)

    result = agent.sync_one({"external_order_id": external_id, **CONTENT})

    assert result.status is Status.FAILED
    assert result.error_code == error_code
    assert result.erp_order_no is None
    assert result.duplicate_blocked is False
    assert result.route_used is not Route.SKIPPED
    stats = erp_admin.stats()
    assert stats["total_orders"] == 1
    assert stats["duplicate_external_ids"] == {}
