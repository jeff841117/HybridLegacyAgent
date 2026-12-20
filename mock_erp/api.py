"""Partially working REST API v1 of the legacy ERP."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .chaos import ChaosEngine
from .db import ErpDatabase
from .models import validate_order

router = APIRouter(prefix="/api/v1")


def _deps(request: Request) -> tuple[ErpDatabase, ChaosEngine]:
    return request.app.state.db, request.app.state.chaos


def _error(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message, **extra})


def _check_api_key(request: Request) -> JSONResponse | None:
    if request.headers.get("x-api-key") != request.app.state.settings.api_key:
        return _error(401, "unauthorized", "missing or invalid X-Api-Key")
    return None


async def _apply_fault(fault: str | None, stall_s: float) -> JSONResponse | None:
    if fault == "501":
        return _error(501, "not_implemented", "this operation is not implemented in API v1")
    if fault == "503":
        return _error(503, "service_unavailable", "ERP API is under maintenance", retry_after=30)
    if fault == "timeout":
        await asyncio.sleep(stall_s)
        return _error(504, "gateway_timeout", "upstream timed out")
    return None


@router.get("/orders/{external_id}")
async def get_order(external_id: str, request: Request):
    db, chaos = _deps(request)
    if (denied := _check_api_key(request)) is not None:
        return denied
    fault = chaos.api_get_fault(external_id, request.headers)
    if (resp := await _apply_fault(fault, chaos.config.api_stall_seconds)) is not None:
        return resp
    rows = db.find_by_external_id(external_id)
    if not rows:
        return _error(404, "not_found", f"order {external_id} not found")
    body = rows[0].to_dict()
    body["matches"] = len(rows)
    return body


@router.post("/orders")
async def create_order(request: Request):
    db, chaos = _deps(request)
    if (denied := _check_api_key(request)) is not None:
        return denied
    try:
        payload = json.loads(await request.body() or b"null")
    except json.JSONDecodeError:
        return _error(400, "malformed_json", "request body is not valid JSON")
    if not isinstance(payload, dict):
        return _error(400, "malformed_json", "request body must be a JSON object")

    external_id = payload.get("external_id") if isinstance(payload.get("external_id"), str) else None
    fault = chaos.api_post_fault(external_id, request.headers)
    # Infrastructure faults happen before the app even looks at the payload.
    if fault in {"501", "503", "timeout"}:
        return await _apply_fault(fault, chaos.config.api_stall_seconds)

    order, errors = validate_order(payload)
    if order is None:
        return _error(400, "validation_error", "order payload failed validation", details=errors)
    if order.order_type == "wholesale":
        return _error(501, "not_implemented", "wholesale orders are not supported by API v1; use the web backoffice")

    row = db.insert_order(
        external_id=order.external_id,
        customer_code=order.customer_code,
        sku=order.sku,
        quantity=order.quantity,
        unit_price_cents=order.unit_price_cents,
        order_type=order.order_type,
        created_via="api",
    )
    if fault == "timeout_commit":
        # The worst case: the write is committed, but the caller never hears back.
        await asyncio.sleep(chaos.config.api_stall_seconds)
        return _error(504, "gateway_timeout", "upstream timed out")
    return JSONResponse(status_code=201, content=row.to_dict())
