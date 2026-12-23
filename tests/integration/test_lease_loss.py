"""Two agents share one ledger; the first loses its lease in front of the filled-in form.
Real ERP subprocess and real Chromium: the ERP must end up with one order, sent by the second agent."""

from __future__ import annotations

import pytest

from agent.browser_worker import PlaywrightWorker
from agent.config import AgentConfig
from agent.ledger import IdempotencyLedger
from agent.models import OrderIn, Route, Status
from agent.orchestrator import HybridSyncAgent

pytestmark = pytest.mark.integration


class Clock:
    now = 1_000.0

    def __call__(self) -> float:
        return self.now


def wholesale(key: str) -> OrderIn:
    return OrderIn(external_order_id=key, customer_code="C0007", sku="XYZ-0042", quantity=2,
                   unit_price="120.50", order_type="wholesale")


def test_agent_that_lost_its_lease_leaves_the_filled_form_unsent(erp_server, erp_admin, tmp_path):
    clock = Clock()
    config = AgentConfig(
        erp_base_url=erp_server.base_url,
        ledger_path=str(tmp_path / "ledger.db"),
        artifacts_dir=str(tmp_path / "failures"),
        logs_dir=str(tmp_path / "logs"),
        lease_s=1,
    )
    contested = wholesale("LEASE-1")
    rival_ledger = IdempotencyLedger(config.ledger_path, clock=clock)

    class SlowWorker(PlaywrightWorker):
        """Filling in the form takes so long that the lease runs out and a rival takes the order."""

        def _fill_and_verify(self, page, order, deadline):
            super()._fill_and_verify(page, order, deadline)
            if order.external_order_id == contested.external_order_id:
                clock.now += 3600
                rival_ledger.acquire(contested.external_order_id, contested.payload_hash(), "rival-run", 60)

    with HybridSyncAgent(config, ledger=IdempotencyLedger(config.ledger_path, clock=clock),
                         worker_factory=lambda c, a, log: SlowWorker(c, a, log)) as slow:
        report = slow.run([contested, wholesale("LEASE-2")])
    lost, after = report.results
    assert (lost.status, lost.error_code, lost.route_used) == (Status.FAILED, "ledger_lease_lost", Route.NONE)
    assert (after.status, after.route_used) == (Status.COMPLETED, Route.BROWSER)
    assert erp_admin.stats()["total_orders"] == 1, "only LEASE-2 was sent"

    with HybridSyncAgent(config, run_id="rival-run", ledger=rival_ledger) as rival:
        r = rival.sync_one(contested)
    assert (r.status, r.route_used) == (Status.COMPLETED, Route.BROWSER)
    stats = erp_admin.stats()
    assert stats["total_orders"] == 2 and stats["duplicate_external_ids"] == {}
