"""The 2014 web backoffice: session login, order list/search, new-order form."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import templates
from .models import WEB_FIELD_MAP, WEB_ORDER_TYPE_CODES, validate_order

router = APIRouter(prefix="/legacy")
SESSION_COOKIE = "LEGACY_SESSID"
PAGE_SIZE = 20


def _user(request: Request) -> str | None:
    return request.app.state.db.session_user(request.cookies.get(SESSION_COOKIE))


def _to_login(request: Request) -> RedirectResponse:
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/legacy/login?next={quote(target, safe='')}", status_code=303)


async def _form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}


def _safe_next(value: str | None) -> str:
    return value if value and value.startswith("/legacy/") and "//" not in value else "/legacy/orders"


@router.get("")
async def root():
    return RedirectResponse("/legacy/orders", status_code=303)


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    effects = request.app.state.chaos.page_effects(request.headers, allow_modal=False)
    await asyncio.sleep(effects.delay_s)
    return templates.login_page(next_url=_safe_next(request.query_params.get("next")))


@router.post("/login")
async def login_submit(request: Request):
    settings, db = request.app.state.settings, request.app.state.db
    form = await _form(request)
    next_url = _safe_next(form.get("next"))
    if form.get("txtUser") != settings.legacy_user or form.get("txtPwd") != settings.legacy_password:
        return HTMLResponse(templates.login_page(error="帳號或密碼錯誤", next_url=next_url), status_code=200)
    token = db.create_session(settings.legacy_user, settings.session_ttl_s)
    resp = RedirectResponse(next_url, status_code=303)
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", path="/legacy")
    return resp


@router.get("/logout")
async def logout(request: Request):
    request.app.state.db.delete_session(request.cookies.get(SESSION_COOKIE))
    resp = RedirectResponse("/legacy/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/legacy")
    return resp


@router.get("/orders", response_class=HTMLResponse)
async def orders(request: Request):
    user = _user(request)
    if not user:
        return _to_login(request)
    effects = request.app.state.chaos.page_effects(request.headers, allow_modal=True)
    await asyncio.sleep(effects.delay_s)
    q = (request.query_params.get("txtQuery") or "").strip()
    exact = request.query_params.get("rdoMode") == "exact"
    try:
        page = max(1, int(request.query_params.get("pg", "1")))
    except ValueError:
        page = 1
    rows, total = request.app.state.db.search(q, exact=exact, page=page, page_size=PAGE_SIZE)
    return templates.orders_page(
        user=user, rows=rows, total=total, query=q, exact=exact, page=page, page_size=PAGE_SIZE, effects=effects,
        revision=request.app.state.chaos.config.ui_revision,
    )


@router.get("/orders/new", response_class=HTMLResponse)
async def new_order(request: Request):
    user = _user(request)
    if not user:
        return _to_login(request)
    effects = request.app.state.chaos.page_effects(request.headers, allow_modal=True)
    await asyncio.sleep(effects.delay_s)
    return templates.new_order_page(user=user, effects=effects, revision=request.app.state.chaos.config.ui_revision)


@router.post("/orders/submit")
async def submit_order(request: Request):
    db, chaos = request.app.state.db, request.app.state.chaos
    if not _user(request):
        return JSONResponse(status_code=401, content={"ok": False, "msg": "連線逾時，請重新登入"})
    form = await _form(request)
    data = {WEB_FIELD_MAP[k]: v for k, v in form.items() if k in WEB_FIELD_MAP}
    data["order_type"] = WEB_ORDER_TYPE_CODES.get(data.get("order_type", ""), "")

    effects = chaos.submit_effects(data.get("external_id"), request.headers)
    await asyncio.sleep(effects.delay_s)
    if effects.broken:
        return PlainTextResponse("Server Error in '/' Application. (0x80004005)", status_code=500)

    order, errors = validate_order(data)
    if order is None:
        return {"ok": False, "msg": "；".join(e["msg"] for e in errors)}

    row = db.insert_order(
        external_id=order.external_id,
        customer_code=order.customer_code,
        sku=order.sku,
        quantity=order.quantity,
        unit_price_cents=order.unit_price_cents,
        order_type=order.order_type,
        created_via="web",
    )
    if effects.freeze:
        # Committed already; the browser just never hears back in time.
        await asyncio.sleep(chaos.config.freeze_seconds)
    return {"ok": True, "erp_order_no": row.erp_order_no}
