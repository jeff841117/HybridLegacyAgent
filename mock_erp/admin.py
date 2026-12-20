"""Test/demo control plane. Disabled with ERP_ADMIN_ENABLED=0."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from .config import ChaosConfig

router = APIRouter(prefix="/__admin")


def _guard(request: Request) -> None:
    if not request.app.state.settings.admin_enabled:
        raise HTTPException(status_code=404)


@router.get("/chaos")
async def get_chaos(request: Request):
    _guard(request)
    return request.app.state.chaos.config.model_dump()


@router.put("/chaos")
async def put_chaos(request: Request):
    """Merge the JSON body into the current chaos config (partial update)."""
    _guard(request)
    patch = await request.json()
    current = request.app.state.chaos.config.model_dump()
    try:
        new = ChaosConfig.model_validate({**current, **patch})
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors(include_url=False, include_context=False))
    request.app.state.chaos.update(new)
    return new.model_dump()


@router.post("/reset")
async def reset(request: Request):
    _guard(request)
    request.app.state.db.reset()
    request.app.state.chaos.update(ChaosConfig())
    return {"ok": True}


@router.get("/stats")
async def stats(request: Request):
    _guard(request)
    return request.app.state.db.stats()
