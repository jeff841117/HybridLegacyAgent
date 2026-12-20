"""Agent configuration (env-overridable, all timeouts in seconds)."""

from __future__ import annotations

import os
from typing import Optional

from pydantic import BaseModel, Field


class AgentConfig(BaseModel):
    erp_base_url: str = "http://127.0.0.1:8000"
    api_key: str = "demo-api-key"
    legacy_user: str = "clerk01"
    legacy_password: str = "legacy-pass-2014"

    # REST API
    api_connect_timeout_s: float = Field(default=2.0, gt=0)
    api_timeout_s: float = Field(default=3.0, gt=0)

    # Browser: every attempt has a hard deadline; each step is capped by what is left of it.
    headless: bool = True
    # None = Playwright's bundled Chromium; "chrome" / "msedge" = the browser installed on this machine.
    browser_channel: Optional[str] = None
    slow_mo_ms: float = Field(default=0.0, ge=0)  # pause after every browser action (for watching / recording)
    record_video_dir: Optional[str] = None  # record one .webm per browser context into this folder
    browser_attempt_timeout_s: float = Field(default=30.0, gt=0)
    browser_step_timeout_s: float = Field(default=12.0, gt=0)
    confirm_timeout_s: float = Field(default=10.0, gt=0)
    artifact_timeout_s: float = Field(default=5.0, gt=0)

    # Retry policy
    max_attempts: int = Field(default=4, ge=1, le=20)
    backoff_base_s: float = Field(default=0.5, ge=0)
    backoff_cap_s: float = Field(default=8.0, ge=0)

    # Circuit breaker for the REST API
    breaker_threshold: int = Field(default=3, ge=1)
    breaker_cooldown_s: float = Field(default=30.0, ge=0)

    # Circuit breaker for the browser route: N orders in a row whose browser path ended in a
    # structural failure (the legacy UI changed) -> browser orders fail fast with CIRCUIT_OPEN.
    browser_breaker_threshold: int = Field(default=3, ge=1)
    browser_breaker_cooldown_s: float = Field(default=60.0, ge=0)

    # Local idempotency ledger
    ledger_path: str = ".state/agent_ledger.db"
    lease_s: float = Field(default=300.0, gt=0)

    # Observability
    artifacts_dir: str = "artifacts/failures"
    logs_dir: str = "artifacts/logs"
    log_to_stderr: bool = False

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None, **overrides) -> "AgentConfig":
        e = dict(os.environ if env is None else env)
        mapping = {
            "HLA_ERP_URL": "erp_base_url",
            "HLA_API_KEY": "api_key",
            "HLA_LEGACY_USER": "legacy_user",
            "HLA_LEGACY_PASSWORD": "legacy_password",
            "HLA_LEDGER_PATH": "ledger_path",
            "HLA_ARTIFACTS_DIR": "artifacts_dir",
            "HLA_LOGS_DIR": "logs_dir",
            "HLA_MAX_ATTEMPTS": "max_attempts",
            "HLA_HEADLESS": "headless",
            "HLA_BROWSER_BREAKER_THRESHOLD": "browser_breaker_threshold",
            "HLA_BROWSER_BREAKER_COOLDOWN_S": "browser_breaker_cooldown_s",
            "HLA_BROWSER_CHANNEL": "browser_channel",
            "HLA_SLOW_MO_MS": "slow_mo_ms",
            "HLA_RECORD_VIDEO_DIR": "record_video_dir",
        }
        values = {field: e[name] for name, field in mapping.items() if e.get(name)}
        if "headless" in values:
            values["headless"] = values["headless"].strip().lower() not in {"0", "false", "no", "off"}
        values.update(overrides)
        return cls(**values)
