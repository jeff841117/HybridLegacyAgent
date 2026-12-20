"""FastAPI app factory for the mock legacy ERP."""

from __future__ import annotations

from typing import Optional

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from . import admin, api, legacy
from .chaos import ChaosEngine
from .config import ServerSettings
from .db import ErpDatabase

SERVICE_NAME = "mock-legacy-erp"


def create_app(settings: Optional[ServerSettings] = None) -> FastAPI:
    settings = settings or ServerSettings.from_env()
    app = FastAPI(title="Mock Legacy ERP", version="2.3.1", docs_url="/api/docs", redoc_url=None)
    app.state.settings = settings
    app.state.db = ErpDatabase(settings.db_path)
    app.state.chaos = ChaosEngine(settings.chaos)

    app.include_router(api.router)
    app.include_router(legacy.router)
    app.include_router(admin.router)

    @app.get("/healthz")
    async def healthz():
        return {"service": SERVICE_NAME, "status": "ok"}

    @app.get("/")
    async def index():
        return RedirectResponse("/legacy/orders", status_code=303)

    return app
