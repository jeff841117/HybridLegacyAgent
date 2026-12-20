"""Chaos engine: decides which faults a request gets.

All randomness comes from one seeded RNG so a given seed + request sequence reproduces
the same chaos. Header overrides (``X-Chaos`` / ``X-Chaos-Api``) make single requests
deterministic for unit tests and curl experiments.
"""

from __future__ import annotations

import fnmatch
import random
import threading
from dataclasses import dataclass
from typing import Mapping, Optional

from .config import ChaosConfig


@dataclass(frozen=True)
class PageEffects:
    delay_s: float = 0.0
    modal: bool = False
    modal_after_ms: int = 0


@dataclass(frozen=True)
class SubmitEffects:
    delay_s: float = 0.0
    freeze: bool = False
    broken: bool = False


def parse_chaos_header(value: Optional[str]) -> dict[str, str]:
    """``"modal=1, delay=0.5,freeze=0"`` -> ``{"modal": "1", "delay": "0.5", "freeze": "0"}``."""
    result: dict[str, str] = {}
    for part in (value or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip().lower()] = v.strip()
    return result


class ChaosEngine:
    def __init__(self, config: ChaosConfig):
        self._lock = threading.Lock()
        self._config = config
        self._rng = random.Random(config.seed)

    # -- config -----------------------------------------------------------------
    @property
    def config(self) -> ChaosConfig:
        return self._config

    def update(self, config: ChaosConfig) -> None:
        with self._lock:
            reseed = config.seed != self._config.seed
            self._config = config
            if reseed:
                self._rng = random.Random(config.seed)

    # -- helpers ----------------------------------------------------------------
    def _roll(self, rate: float) -> bool:
        if rate <= 0:
            return False
        if rate >= 1:
            return True
        with self._lock:
            return self._rng.random() < rate

    def _delay(self) -> float:
        cfg = self._config
        if not self._roll(cfg.delay_rate):
            return 0.0
        with self._lock:
            return round(self._rng.uniform(cfg.delay_min_s, cfg.delay_max_s), 3)

    def _rule_fault(self, target: str, external_id: Optional[str]) -> Optional[str]:
        if not external_id:
            return None
        for rule in self._config.rules:
            if rule.target == target and fnmatch.fnmatchcase(external_id, rule.match):
                return rule.fault
        return None

    def _headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        if not self._config.allow_headers:
            return {}
        return parse_chaos_header(headers.get("x-chaos"))

    # -- API ----------------------------------------------------------------------
    def api_post_fault(self, external_id: Optional[str], headers: Mapping[str, str]) -> Optional[str]:
        """Return one of ``501 / 503 / timeout / timeout_commit`` or ``None``."""
        if self._config.allow_headers and headers.get("x-chaos-api"):
            forced = headers["x-chaos-api"].strip().lower()
            return None if forced in {"0", "none", "normal"} else forced
        rule = self._rule_fault("api_post", external_id)
        if rule:
            return rule
        return {
            "normal": None,
            "not_implemented": "501",
            "unavailable": "503",
            "timeout": "timeout",
            "timeout_commit": "timeout_commit",
        }[self._config.api_post_mode]

    def api_get_fault(self, external_id: Optional[str], headers: Mapping[str, str]) -> Optional[str]:
        if self._config.allow_headers and headers.get("x-chaos-api"):
            forced = headers["x-chaos-api"].strip().lower()
            return None if forced in {"0", "none", "normal"} else forced
        rule = self._rule_fault("api_get", external_id)
        if rule:
            return rule
        return {"normal": None, "unavailable": "503", "timeout": "timeout"}[self._config.api_get_mode]

    # -- legacy web ---------------------------------------------------------------
    def page_effects(self, headers: Mapping[str, str], *, allow_modal: bool) -> PageEffects:
        h = self._headers(headers)
        delay = float(h["delay"]) if "delay" in h else self._delay()
        modal = False
        if allow_modal:
            modal = h["modal"] == "1" if "modal" in h else self._roll(self._config.modal_rate)
        after = 0
        if modal:
            if "modal_after_ms" in h:
                after = int(h["modal_after_ms"])
            else:
                with self._lock:
                    after = self._rng.randint(self._config.modal_after_min_ms, self._config.modal_after_max_ms)
        return PageEffects(delay_s=delay, modal=modal, modal_after_ms=after)

    def submit_effects(self, external_id: Optional[str], headers: Mapping[str, str]) -> SubmitEffects:
        h = self._headers(headers)
        delay = float(h["delay"]) if "delay" in h else self._delay()
        rule = self._rule_fault("web_submit", external_id)
        broken = h.get("broken") == "1" or rule == "broken"
        if "freeze" in h:
            freeze = h["freeze"] == "1"
        elif rule == "freeze":
            freeze = True
        else:
            freeze = self._roll(self._config.freeze_rate)
        return SubmitEffects(delay_s=delay, freeze=freeze and not broken, broken=broken)
