from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from agent.api_client import ErpApiClient
from agent.errors import FallbackRequired, NonRetryableError, RemoteAlreadyExists

ORDER_KW = dict(
    external_order_id="EXT-1", customer_code="C0001", sku="ABC-1234", quantity=1, unit_price=Decimal("9.90")
)


def client_for(handler) -> ErpApiClient:
    return ErpApiClient("http://erp.test", "k", transport=httpx.MockTransport(handler))


def responding(status: int, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body if body is not None else {"error": "x"})

    return handler


def raising(exc_type):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("boom", request=request)

    return handler


@pytest.fixture
def order():
    from agent.models import OrderIn

    return OrderIn(**ORDER_KW)


def test_create_success_sends_mapped_payload(order):
    seen = {}

    def handler(request):
        seen["json"] = request.read().decode()
        seen["key"] = request.headers["x-api-key"]
        return httpx.Response(201, json={"erp_order_no": "SO-000001"})

    assert client_for(handler).create_order(order)["erp_order_no"] == "SO-000001"
    assert '"external_id":"EXT-1"' in seen["json"].replace(" ", "")
    assert '"unit_price":"9.9"' in seen["json"].replace(" ", "")
    assert seen["key"] == "k"


@pytest.mark.parametrize("status", [400, 422])
def test_validation_errors_fail_fast(order, status):
    with pytest.raises(NonRetryableError) as ei:
        client_for(responding(status)).create_order(order)
    assert ei.value.code == "validation_error"


def test_auth_error_fails_fast(order):
    with pytest.raises(NonRetryableError) as ei:
        client_for(responding(401)).create_order(order)
    assert ei.value.code == "api_auth_error"


@pytest.mark.parametrize("status", [404, 405, 501])
def test_not_implemented_falls_back_without_tripping_breaker(order, status):
    with pytest.raises(FallbackRequired) as ei:
        client_for(responding(status)).create_order(order)
    assert ei.value.code == "api_not_implemented"
    assert ei.value.counts_toward_breaker is False
    assert ei.value.ambiguous is False


@pytest.mark.parametrize("status,ambiguous", [(503, False), (500, True), (502, True), (504, True)])
def test_server_errors_fall_back(order, status, ambiguous):
    with pytest.raises(FallbackRequired) as ei:
        client_for(responding(status)).create_order(order)
    assert ei.value.counts_toward_breaker is True
    assert ei.value.ambiguous is ambiguous


def test_rate_limit_falls_back(order):
    with pytest.raises(FallbackRequired) as ei:
        client_for(responding(429)).create_order(order)
    assert ei.value.code == "api_rate_limited"


def test_conflict_means_exists(order):
    with pytest.raises(RemoteAlreadyExists):
        client_for(responding(409)).create_order(order)


def test_read_timeout_is_ambiguous(order):
    with pytest.raises(FallbackRequired) as ei:
        client_for(raising(httpx.ReadTimeout)).create_order(order)
    assert ei.value.code == "api_timeout" and ei.value.ambiguous is True


def test_connect_error_is_not_ambiguous(order):
    with pytest.raises(FallbackRequired) as ei:
        client_for(raising(httpx.ConnectError)).create_order(order)
    assert ei.value.code == "api_unreachable" and ei.value.ambiguous is False


def test_get_found_and_not_found():
    found = {"erp_order_no": "SO-1", "external_id": "X"}
    assert client_for(responding(200, found)).get_order("X") == found
    assert client_for(responding(404, {"error": "not_found"})).get_order("X") is None


@pytest.mark.parametrize(
    "external_id, raw_path",
    [
        ("PO-7#2", b"/api/v1/orders/PO-7%232"),
        ("PO-7?line=2", b"/api/v1/orders/PO-7%3Fline%3D2"),
        ("PO/2024/7", b"/api/v1/orders/PO%2F2024%2F7"),
        ("訂單 1", b"/api/v1/orders/%E8%A8%82%E5%96%AE%201"),
    ],
)
def test_get_sends_the_whole_id_as_one_path_segment(external_id, raw_path):
    """Unencoded, '#' and '?' would cut the id short and the ERP would answer for another order."""
    seen = {}

    def handler(request):
        seen["raw_path"] = request.url.raw_path
        return httpx.Response(404, json={"error": "not_found"})

    assert client_for(handler).get_order(external_id) is None
    assert seen["raw_path"] == raw_path


def test_get_answer_for_another_order_is_not_trusted():
    """If the ERP returns a different order than the one asked for, never read it as 'already exists'."""
    with pytest.raises(FallbackRequired) as exc_info:
        client_for(responding(200, {"erp_order_no": "SO-1", "external_id": "PO-7"})).get_order("PO-7#2")
    assert exc_info.value.code == "api_get_id_mismatch"


def test_get_route_missing_is_not_treated_as_absent():
    """A 404 from a missing route must never be read as 'order does not exist'."""
    with pytest.raises(FallbackRequired):
        client_for(responding(404, {"detail": "Not Found"})).get_order("X")


@pytest.mark.parametrize("handler", [responding(503), raising(httpx.ReadTimeout), raising(httpx.ConnectError)])
def test_get_failures_fall_back(handler):
    with pytest.raises(FallbackRequired):
        client_for(handler).get_order("X")


MAINTENANCE_PAGE = "<html><body><h1>系統維護中</h1></body></html>"


def responding_text(status: int, text: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=text, headers={"content-type": "text/html; charset=utf-8"})

    return handler


@pytest.mark.parametrize("body", [MAINTENANCE_PAGE, "", '{"external_id": "X"}'], ids=["html", "empty", "no-number"])
def test_get_200_without_a_usable_order_falls_back(body):
    """A maintenance or proxy page answered 200: that is "could not check", never "does not exist"."""
    with pytest.raises(FallbackRequired) as ei:
        client_for(responding_text(200, body)).get_order("X")
    assert ei.value.code == "api_get_invalid_body"
    assert ei.value.counts_toward_breaker is True


@pytest.mark.parametrize("status", [200, 201])
@pytest.mark.parametrize("body", [MAINTENANCE_PAGE, "", "[]", '{"ok": true}'], ids=["html", "empty", "list", "no-number"])
def test_create_2xx_without_an_order_number_is_ambiguous(order, status, body):
    """Something answered, but not with an order number: the ERP may or may not have created it."""
    with pytest.raises(FallbackRequired) as ei:
        client_for(responding_text(status, body)).create_order(order)
    assert ei.value.code == "api_invalid_body"
    assert ei.value.ambiguous is True and ei.value.counts_toward_breaker is True


@pytest.mark.parametrize("exc_type", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError])
def test_connection_lost_after_connecting_is_ambiguous(order, exc_type):
    """The connection broke once the request was on its way: the ERP may have created the order."""
    with pytest.raises(FallbackRequired) as ei:
        client_for(raising(exc_type)).create_order(order)
    assert ei.value.code == "api_unreachable" and ei.value.ambiguous is True
