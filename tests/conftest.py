"""Shared fixtures: a real mock-ERP subprocess for integration and E2E tests."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mock_erp.runner import ErpProcess, find_free_port

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ErpAdmin:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.http = httpx.Client(base_url=base_url, timeout=10)

    def reset(self) -> None:
        self.http.post("/__admin/reset").raise_for_status()

    def chaos(self, **patch) -> dict:
        resp = self.http.put("/__admin/chaos", json=patch)
        resp.raise_for_status()
        return resp.json()

    def stats(self) -> dict:
        return self.http.get("/__admin/stats").json()

    def create_via_api(self, **order) -> dict:
        resp = self.http.post("/api/v1/orders", json=order, headers={"X-Api-Key": "demo-api-key"})
        resp.raise_for_status()
        return resp.json()


@pytest.fixture(scope="session")
def erp_server(tmp_path_factory):
    """One quiet ERP for the integration tests; chaos is set per test through /__admin."""
    root = tmp_path_factory.mktemp("erp")
    proc = ErpProcess(find_free_port(), root / "erp.db", log_path=root / "erp.log").start()
    yield proc
    proc.stop()


@pytest.fixture
def erp_admin(erp_server) -> ErpAdmin:
    admin = ErpAdmin(erp_server.base_url)
    admin.reset()
    return admin
