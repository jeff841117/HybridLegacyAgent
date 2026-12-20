"""Hybrid Legacy Agent: API-first, browser-fallback order sync with strict idempotency."""

from .config import AgentConfig
from .models import OrderIn, Route, Status, SyncResult
from .orchestrator import HybridSyncAgent
from .report import RunReport, render_summary

__all__ = ["AgentConfig", "HybridSyncAgent", "OrderIn", "Route", "RunReport", "Status", "SyncResult", "render_summary"]
