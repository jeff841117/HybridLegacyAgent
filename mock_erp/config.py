"""Mock ERP settings and chaos configuration.

Precedence for chaos (highest first): per-request headers > ``PUT /__admin/chaos`` > env vars.
"""

from __future__ import annotations

import json
import os
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

ApiPostMode = Literal["normal", "not_implemented", "unavailable", "timeout", "timeout_commit"]
ApiGetMode = Literal["normal", "unavailable", "timeout"]
FaultTarget = Literal["api_post", "api_get", "web_submit"]
# "2025" = the vendor shipped a UI update: same pages, same flow, new element ids.
UiRevision = Literal["2014", "2025"]
Fault = Literal["501", "503", "timeout", "timeout_commit", "freeze", "broken"]

_ALLOWED_FAULTS: dict[str, set[str]] = {
    "api_post": {"501", "503", "timeout", "timeout_commit"},
    "api_get": {"503", "timeout"},
    "web_submit": {"freeze", "broken"},
}

# Rates used when ERP_CHAOS=1 and no explicit rate is given.
DEFAULT_CHAOS_RATES = {"modal_rate": 0.5, "delay_rate": 0.3, "freeze_rate": 0.1}


class FaultRule(BaseModel):
    """Deterministic fault injection keyed on ``external_id`` (fnmatch glob, case-sensitive)."""

    match: str = Field(min_length=1)
    target: FaultTarget
    fault: Fault

    @model_validator(mode="after")
    def _fault_fits_target(self) -> "FaultRule":
        if self.fault not in _ALLOWED_FAULTS[self.target]:
            allowed = sorted(_ALLOWED_FAULTS[self.target])
            raise ValueError(f"fault {self.fault!r} is not valid for target {self.target!r}; use one of {allowed}")
        return self


class ChaosConfig(BaseModel):
    api_post_mode: ApiPostMode = "normal"
    api_get_mode: ApiGetMode = "normal"
    ui_revision: UiRevision = "2014"
    api_stall_seconds: float = Field(default=10.0, ge=0, le=120)

    modal_rate: float = Field(default=0.0, ge=0, le=1)
    modal_after_min_ms: int = Field(default=0, ge=0, le=10000)  # modal pops up this long after page load
    modal_after_max_ms: int = Field(default=1200, ge=0, le=10000)
    delay_rate: float = Field(default=0.0, ge=0, le=1)
    delay_min_s: float = Field(default=1.0, ge=0, le=30)
    delay_max_s: float = Field(default=3.0, ge=0, le=30)
    freeze_rate: float = Field(default=0.0, ge=0, le=1)
    freeze_seconds: float = Field(default=25.0, ge=0, le=300)

    seed: Optional[int] = None
    rules: list[FaultRule] = Field(default_factory=list)
    allow_headers: bool = True

    @model_validator(mode="after")
    def _delay_range(self) -> "ChaosConfig":
        if self.delay_max_s < self.delay_min_s:
            raise ValueError("delay_max_s must be >= delay_min_s")
        if self.modal_after_max_ms < self.modal_after_min_ms:
            raise ValueError("modal_after_max_ms must be >= modal_after_min_ms")
        return self


class ServerSettings(BaseModel):
    db_path: str = ".state/erp.db"
    api_key: str = "demo-api-key"
    legacy_user: str = "clerk01"
    legacy_password: str = "legacy-pass-2014"
    session_ttl_s: float = Field(default=1800, gt=0)
    admin_enabled: bool = True
    chaos: ChaosConfig = Field(default_factory=ChaosConfig)

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None) -> "ServerSettings":
        e = dict(os.environ if env is None else env)
        chaos: dict = {}
        if _truthy(e.get("ERP_CHAOS")):
            chaos.update(DEFAULT_CHAOS_RATES)
        for key, env_name in [
            ("modal_rate", "ERP_CHAOS_MODAL_RATE"),
            ("delay_rate", "ERP_CHAOS_DELAY_RATE"),
            ("delay_min_s", "ERP_CHAOS_DELAY_MIN"),
            ("delay_max_s", "ERP_CHAOS_DELAY_MAX"),
            ("freeze_rate", "ERP_CHAOS_FREEZE_RATE"),
            ("freeze_seconds", "ERP_FREEZE_SECONDS"),
            ("api_stall_seconds", "ERP_API_STALL_SECONDS"),
        ]:
            if e.get(env_name):
                chaos[key] = float(e[env_name])
        if e.get("ERP_CHAOS_SEED"):
            chaos["seed"] = int(e["ERP_CHAOS_SEED"])
        if e.get("ERP_API_POST_MODE"):
            chaos["api_post_mode"] = e["ERP_API_POST_MODE"]
        if e.get("ERP_API_GET_MODE"):
            chaos["api_get_mode"] = e["ERP_API_GET_MODE"]
        if e.get("ERP_UI_REVISION"):
            chaos["ui_revision"] = e["ERP_UI_REVISION"]
        if e.get("ERP_CHAOS_RULES"):
            chaos["rules"] = json.loads(e["ERP_CHAOS_RULES"])
        if e.get("ERP_CHAOS_ALLOW_HEADERS"):
            chaos["allow_headers"] = _truthy(e["ERP_CHAOS_ALLOW_HEADERS"])

        kwargs: dict = {"chaos": ChaosConfig(**chaos)}
        for key, env_name in [
            ("db_path", "ERP_DB_PATH"),
            ("api_key", "ERP_API_KEY"),
            ("legacy_user", "ERP_LEGACY_USER"),
            ("legacy_password", "ERP_LEGACY_PASSWORD"),
        ]:
            if e.get(env_name):
                kwargs[key] = e[env_name]
        if e.get("ERP_SESSION_TTL"):
            kwargs["session_ttl_s"] = float(e["ERP_SESSION_TTL"])
        if e.get("ERP_ADMIN_ENABLED"):
            kwargs["admin_enabled"] = _truthy(e["ERP_ADMIN_ENABLED"])
        return cls(**kwargs)


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}
