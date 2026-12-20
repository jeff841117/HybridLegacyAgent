from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from mock_erp.chaos import ChaosEngine, parse_chaos_header
from mock_erp.config import ChaosConfig, FaultRule, ServerSettings


def test_parse_chaos_header():
    assert parse_chaos_header(" modal=1, delay=0.5 ,freeze=0") == {"modal": "1", "delay": "0.5", "freeze": "0"}
    assert parse_chaos_header(None) == {}


def test_same_seed_same_chaos():
    cfg = ChaosConfig(modal_rate=0.5, delay_rate=0.5, freeze_rate=0.5, seed=42)
    a, b = ChaosEngine(cfg), ChaosEngine(cfg)
    seq_a = [(a.page_effects({}, allow_modal=True), a.submit_effects("X", {})) for _ in range(20)]
    seq_b = [(b.page_effects({}, allow_modal=True), b.submit_effects("X", {})) for _ in range(20)]
    assert seq_a == seq_b
    assert any(p.modal for p, _ in seq_a) and not all(p.modal for p, _ in seq_a)


def test_delay_within_range():
    eng = ChaosEngine(ChaosConfig(delay_rate=1, delay_min_s=1, delay_max_s=3, seed=1))
    delays = [eng.page_effects({}, allow_modal=False).delay_s for _ in range(50)]
    assert all(1 <= d <= 3 for d in delays)


def test_headers_ignored_when_disallowed():
    eng = ChaosEngine(ChaosConfig(allow_headers=False))
    assert eng.page_effects({"x-chaos": "modal=1"}, allow_modal=True).modal is False
    assert eng.api_post_fault("X", {"x-chaos-api": "503"}) is None


def test_rule_validation():
    FaultRule(match="*-F*", target="web_submit", fault="freeze")
    with pytest.raises(ValidationError):
        FaultRule(match="*", target="api_get", fault="freeze")
    with pytest.raises(ValidationError):
        ChaosConfig(delay_min_s=3, delay_max_s=1)


def test_settings_from_env():
    s = ServerSettings.from_env(
        {
            "ERP_CHAOS": "1",
            "ERP_CHAOS_FREEZE_RATE": "0.25",
            "ERP_CHAOS_SEED": "7",
            "ERP_API_POST_MODE": "unavailable",
            "ERP_CHAOS_RULES": json.dumps([{"match": "*-T*", "target": "api_post", "fault": "timeout_commit"}]),
            "ERP_DB_PATH": "x.db",
        }
    )
    assert s.chaos.modal_rate == 0.5  # default rate switched on by ERP_CHAOS=1
    assert s.chaos.freeze_rate == 0.25
    assert s.chaos.seed == 7
    assert s.chaos.api_post_mode == "unavailable"
    assert s.chaos.rules[0].fault == "timeout_commit"
    assert s.db_path == "x.db"
