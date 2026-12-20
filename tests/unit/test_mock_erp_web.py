from __future__ import annotations

import time

from .conftest import API_HEADERS, login

FORM = {
    "txtExtRef": "WEB-001",
    "txtCustCode": "C0002",
    "txtSku": "XYZ-0001",
    "txtQty": "5",
    "txtPrice": "120.00",
    "ddlOrderType": "W",
}


def test_pages_require_login(erp):
    for path in ["/legacy/orders", "/legacy/orders/new"]:
        resp = erp.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/legacy/login?next=")
    assert erp.post("/legacy/orders/submit", data=FORM).status_code == 401


def test_bad_password_stays_on_login(erp):
    resp = erp.post("/legacy/login", data={"txtUser": "clerk01", "txtPwd": "nope"}, follow_redirects=False)
    assert resp.status_code == 200
    assert "帳號或密碼錯誤" in resp.text
    assert "LEGACY_SESSID" not in resp.cookies


def test_login_and_submit_wholesale_order(erp):
    login(erp)
    page = erp.get("/legacy/orders/new")
    assert page.status_code == 200
    assert 'id="btnSubmit"' in page.text
    assert "divNotice" not in page.text  # no chaos configured

    resp = erp.post("/legacy/orders/submit", data=FORM)
    assert resp.json() == {"ok": True, "erp_order_no": "SO-000001"}

    got = erp.get("/api/v1/orders/WEB-001", headers=API_HEADERS).json()
    assert got["order_type"] == "wholesale"
    assert got["created_via"] == "web"


def test_web_validation_error_message(erp):
    login(erp)
    resp = erp.post("/legacy/orders/submit", data={**FORM, "txtSku": "x"})
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is False
    assert "料號" in body["msg"]


def test_order_list_search_exact_vs_like(erp):
    login(erp)
    for ext in ["ORD-1", "ORD-10", "ORD-11"]:
        erp.post("/legacy/orders/submit", data={**FORM, "txtExtRef": ext})
    like = erp.get("/legacy/orders", params={"txtQuery": "ORD-1", "rdoMode": "like"}).text
    exact = erp.get("/legacy/orders", params={"txtQuery": "ORD-1", "rdoMode": "exact"}).text
    assert "共 3 筆" in like
    assert "共 1 筆" in exact
    assert ">ORD-1<" in exact and ">ORD-10<" not in exact
    assert "查無資料" in erp.get("/legacy/orders", params={"txtQuery": "NONE", "rdoMode": "exact"}).text


def test_modal_forced_by_header(erp):
    login(erp)
    page = erp.get("/legacy/orders/new", headers={"X-Chaos": "modal=1,modal_after_ms=0"})
    assert 'id="divNotice"' in page.text
    assert 'id="btnNoticeOk"' in page.text


def test_delay_forced_by_header(erp):
    login(erp)
    started = time.monotonic()
    erp.get("/legacy/orders/new", headers={"X-Chaos": "delay=0.4"})
    assert time.monotonic() - started >= 0.4


def test_freeze_commits_before_hanging(make_erp):
    erp = make_erp(freeze_seconds=0.5)
    login(erp)
    started = time.monotonic()
    resp = erp.post("/legacy/orders/submit", data=FORM, headers={"X-Chaos": "freeze=1"})
    assert time.monotonic() - started >= 0.5
    assert resp.json()["ok"] is True
    assert erp.get("/api/v1/orders/WEB-001", headers=API_HEADERS).status_code == 200


def test_broken_submit_writes_nothing(erp):
    login(erp)
    resp = erp.post("/legacy/orders/submit", data=FORM, headers={"X-Chaos": "broken=1"})
    assert resp.status_code == 500
    assert erp.get("/api/v1/orders/WEB-001", headers=API_HEADERS).status_code == 404


def test_session_expiry_forces_relogin(make_erp, tmp_path):
    from fastapi.testclient import TestClient

    from mock_erp.app import create_app
    from mock_erp.config import ServerSettings

    client = TestClient(create_app(ServerSettings(db_path=str(tmp_path / "s.db"), session_ttl_s=0.2)))
    login(client)
    assert client.get("/legacy/orders", follow_redirects=False).status_code == 200
    time.sleep(0.3)
    assert client.get("/legacy/orders", follow_redirects=False).status_code == 303


def test_login_next_is_restricted_to_legacy_paths(erp):
    resp = erp.post(
        "/legacy/login",
        data={"txtUser": "clerk01", "txtPwd": "legacy-pass-2014", "next": "https://evil.example/"},
        follow_redirects=False,
    )
    assert resp.headers["location"] == "/legacy/orders"


def test_ui_revision_2025_renames_every_id_but_still_works(make_erp):
    """The "vendor shipped a UI update" chaos switch: same pages and flow, new element ids."""
    erp = make_erp(ui_revision="2025")
    login(erp)
    new_page = erp.get("/legacy/orders/new").text
    for old in ('id="frmOrder"', 'id="btnSubmit"', "getElementById('frmOrder')"):
        assert old not in new_page
    for new in ('id="orderEntryForm"', 'id="btnSaveOrder"', "getElementById('orderEntryForm')"):
        assert new in new_page
    # the page is still usable by a human: the same submit endpoint and field names
    assert erp.post("/legacy/orders/submit", data=FORM).json() == {"ok": True, "erp_order_no": "SO-000001"}
    listing = erp.get("/legacy/orders", params={"txtQuery": "WEB-001", "rdoMode": "exact"}).text
    assert 'id="gvOrders"' not in listing and 'id="lblCount"' not in listing
    assert 'id="tblOrderList"' in listing and "WEB-001" in listing


def test_ui_revision_can_be_switched_at_runtime(erp):
    login(erp)
    assert 'id="btnSubmit"' in erp.get("/legacy/orders/new").text
    assert erp.put("/__admin/chaos", json={"ui_revision": "2025"}).json()["ui_revision"] == "2025"
    assert 'id="btnSaveOrder"' in erp.get("/legacy/orders/new").text
    assert erp.put("/__admin/chaos", json={"ui_revision": "1999"}).status_code == 400  # admin rejects bad chaos with 400
