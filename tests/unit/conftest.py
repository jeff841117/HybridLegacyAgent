from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from mock_erp.app import create_app
from mock_erp.config import ChaosConfig, ServerSettings

API_HEADERS = {"X-Api-Key": "demo-api-key"}


def valid_order(external_id: str = "EXT-001", **overrides) -> dict:
    order = {
        "external_id": external_id,
        "customer_code": "C0001",
        "sku": "ABC-1234",
        "quantity": 3,
        "unit_price": "19.90",
        "order_type": "retail",
    }
    order.update(overrides)
    return order


@pytest.fixture
def make_erp(tmp_path):
    """Build a TestClient for a fresh ERP; pass ChaosConfig kwargs to tune chaos."""

    def _make(db_name: str = "erp.db", **chaos) -> TestClient:
        settings = ServerSettings(db_path=str(tmp_path / db_name), chaos=ChaosConfig(**chaos))
        return TestClient(create_app(settings))

    return _make


@pytest.fixture
def erp(make_erp) -> TestClient:
    return make_erp()


def login(client: TestClient) -> None:
    resp = client.post(
        "/legacy/login",
        data={"txtUser": "clerk01", "txtPwd": "legacy-pass-2014", "next": "/legacy/orders"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
