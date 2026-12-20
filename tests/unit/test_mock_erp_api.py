from __future__ import annotations

import time

from mock_erp.app import create_app
from mock_erp.config import ServerSettings
from fastapi.testclient import TestClient

from .conftest import API_HEADERS, valid_order


def test_create_then_get(erp):
    resp = erp.post("/api/v1/orders", json=valid_order("EXT-1"), headers=API_HEADERS)
    assert resp.status_code == 201
    body = resp.json()
    assert body["erp_order_no"] == "SO-000001"
    assert body["created_via"] == "api"
    assert body["unit_price"] == "19.90"

    got = erp.get("/api/v1/orders/EXT-1", headers=API_HEADERS)
    assert got.status_code == 200
    assert got.json()["erp_order_no"] == "SO-000001"
    assert got.json()["matches"] == 1


def test_get_missing_is_404(erp):
    assert erp.get("/api/v1/orders/NOPE", headers=API_HEADERS).status_code == 404


def test_api_key_required(erp):
    assert erp.get("/api/v1/orders/X").status_code == 401
    assert erp.post("/api/v1/orders", json=valid_order(), headers={"X-Api-Key": "wrong"}).status_code == 401


def test_invalid_payload_is_400(erp):
    resp = erp.post("/api/v1/orders", json=valid_order(sku="bad sku"), headers=API_HEADERS)
    assert resp.status_code == 400
    assert resp.json()["error"] == "validation_error"
    assert resp.json()["details"][0]["field"] == "sku"


def test_malformed_json_is_400(erp):
    resp = erp.post("/api/v1/orders", content=b"{not json", headers={**API_HEADERS, "Content-Type": "application/json"})
    assert resp.status_code == 400


def test_wholesale_not_implemented(erp):
    resp = erp.post("/api/v1/orders", json=valid_order(order_type="wholesale"), headers=API_HEADERS)
    assert resp.status_code == 501
    assert erp.get("/api/v1/orders/EXT-001", headers=API_HEADERS).status_code == 404


def test_global_unavailable_mode(make_erp):
    erp = make_erp(api_post_mode="unavailable", api_get_mode="unavailable")
    assert erp.post("/api/v1/orders", json=valid_order(), headers=API_HEADERS).status_code == 503
    assert erp.get("/api/v1/orders/EXT-001", headers=API_HEADERS).status_code == 503


def test_header_override(erp):
    resp = erp.post("/api/v1/orders", json=valid_order(), headers={**API_HEADERS, "X-Chaos-Api": "503"})
    assert resp.status_code == 503
    resp = erp.post("/api/v1/orders", json=valid_order(), headers={**API_HEADERS, "X-Chaos-Api": "501"})
    assert resp.status_code == 501


def test_fault_rules_by_external_id(make_erp):
    erp = make_erp(rules=[{"match": "*-U*", "target": "api_post", "fault": "503"}])
    assert erp.post("/api/v1/orders", json=valid_order("B-U01"), headers=API_HEADERS).status_code == 503
    assert erp.post("/api/v1/orders", json=valid_order("B-R01"), headers=API_HEADERS).status_code == 201


def test_timeout_commit_writes_before_stalling(make_erp):
    erp = make_erp(api_post_mode="timeout_commit", api_stall_seconds=0.3)
    started = time.monotonic()
    resp = erp.post("/api/v1/orders", json=valid_order("GHOST-1"), headers=API_HEADERS)
    assert resp.status_code == 504
    assert time.monotonic() - started >= 0.3
    # The write happened even though the caller got a timeout.
    erp.put("/__admin/chaos", json={"api_post_mode": "normal"})
    assert erp.get("/api/v1/orders/GHOST-1", headers=API_HEADERS).status_code == 200


def test_plain_timeout_does_not_write(make_erp):
    erp = make_erp(api_post_mode="timeout", api_stall_seconds=0.1)
    assert erp.post("/api/v1/orders", json=valid_order("T-1"), headers=API_HEADERS).status_code == 504
    assert erp.get("/api/v1/orders/T-1", headers=API_HEADERS).status_code == 404


def test_no_unique_constraint_on_purpose(erp):
    """The legacy ERP happily stores duplicates; preventing them is the agent's job."""
    for _ in range(2):
        assert erp.post("/api/v1/orders", json=valid_order("DUP-1"), headers=API_HEADERS).status_code == 201
    assert erp.get("/api/v1/orders/DUP-1", headers=API_HEADERS).json()["matches"] == 2
    assert erp.get("/__admin/stats").json()["duplicate_external_ids"] == {"DUP-1": 2}


def test_persistence_across_restart(tmp_path):
    db = str(tmp_path / "persist.db")
    first = TestClient(create_app(ServerSettings(db_path=db)))
    assert first.post("/api/v1/orders", json=valid_order("P-1"), headers=API_HEADERS).status_code == 201
    second = TestClient(create_app(ServerSettings(db_path=db)))
    resp = second.get("/api/v1/orders/P-1", headers=API_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["erp_order_no"] == "SO-000001"


def test_admin_chaos_update_and_reset(erp):
    resp = erp.put("/__admin/chaos", json={"api_post_mode": "not_implemented"})
    assert resp.status_code == 200
    assert erp.post("/api/v1/orders", json=valid_order(), headers=API_HEADERS).status_code == 501
    assert erp.put("/__admin/chaos", json={"modal_rate": 2}).status_code == 400
    assert erp.post("/__admin/reset").json() == {"ok": True}
    assert erp.get("/__admin/chaos").json()["api_post_mode"] == "normal"


def test_admin_can_be_disabled(tmp_path):
    client = TestClient(create_app(ServerSettings(db_path=str(tmp_path / "x.db"), admin_enabled=False)))
    assert client.get("/__admin/stats").status_code == 404
    assert client.post("/__admin/reset").status_code == 404
