"""Run report: summary metrics and a terminal table that aligns CJK text."""

from __future__ import annotations

import unicodedata
from typing import Optional

from pydantic import BaseModel

from .models import Route, Status, SyncResult


class RunReport(BaseModel):
    run_id: str
    started_at: str
    finished_at: str
    results: list[SyncResult]
    browser_launches: int = 0
    browser_breaker_state: str = "closed"
    browser_breaker_opens: int = 0
    browser_breaker_threshold: Optional[int] = None
    log_path: Optional[str] = None

    def summary(self) -> dict:
        n = len(self.results)
        ok = [r for r in self.results if r.status is Status.COMPLETED]
        routes = {r.value: 0 for r in Route}
        for r in self.results:
            routes[r.route_used.value] += 1
        latencies = sorted(r.latency_ms for r in self.results)
        circuit_open = sum(1 for r in self.results if r.status is Status.CIRCUIT_OPEN)
        return {
            "total": n,
            "completed": len(ok),
            "failed": n - len(ok) - circuit_open,
            "circuit_open": circuit_open,
            "success_rate": round(len(ok) / n, 4) if n else 0.0,
            "routes": routes,
            "duplicates_blocked": sum(1 for r in self.results if r.duplicate_blocked),
            "fallbacks": sum(1 for r in self.results if r.fallback_reason),
            "avg_latency_ms": int(sum(latencies) / n) if n else 0,
            "p95_latency_ms": latencies[min(n - 1, int(round(0.95 * (n - 1))))] if n else 0,
            "browser_launches": self.browser_launches,
            "browser_breaker": {
                "state": self.browser_breaker_state,
                "opened": self.browser_breaker_opens,
                "threshold": self.browser_breaker_threshold,
                "short_circuited": circuit_open,
            },
            "screenshots": [a for r in self.results for a in r.artifacts if a.endswith(".png")],
        }


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _width(text))


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [max(_width(h), *(_width(r[i]) for r in rows)) if rows else _width(h) for i, h in enumerate(headers)]
    line = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    out = [line, "| " + " | ".join(_pad(h, w) for h, w in zip(headers, widths)) + " |", line]
    out += ["| " + " | ".join(_pad(c, w) for c, w in zip(r, widths)) + " |" for r in rows]
    out.append(line)
    return "\n".join(out)


def _pct(part: int, whole: int) -> str:
    return f"{(100 * part / whole):.1f}%" if whole else "0.0%"


def _breaker_text(b: dict) -> str:
    text = b["state"].upper()
    if b["opened"]:
        text += f"（本次開啟 {b['opened']} 次"
        text += f"，門檻：連續 {b['threshold']} 筆網頁結構性失敗）" if b["threshold"] else "）"
    return text


def render_summary(report: RunReport) -> str:
    s = report.summary()
    n = s["total"]
    r = s["routes"]
    lines = [
        "",
        f"=== Hybrid Legacy Agent 執行摘要  run_id={report.run_id} ===",
        _table(
            ["指標", "數值"],
            [
                ["訂單總數", str(n)],
                ["成功 / 失敗 / 熔斷中斷", f"{s['completed']} / {s['failed']} / {s['circuit_open']}"],
                ["成功率", _pct(s["completed"], n)],
                ["API 路由", f"{r['api']} ({_pct(r['api'], n)})"],
                ["Browser 路由", f"{r['browser']} ({_pct(r['browser'], n)})"],
                ["冪等跳過 (skipped_idempotent)", f"{r['skipped_idempotent']} ({_pct(r['skipped_idempotent'], n)})"],
                ["未送出 (none)", str(r["none"])],
                ["觸發降級次數", str(s["fallbacks"])],
                ["擋下的重複下單次數", str(s["duplicates_blocked"])],
                ["平均耗時 / p95", f"{s['avg_latency_ms']} ms / {s['p95_latency_ms']} ms"],
                ["瀏覽器啟動次數", str(s["browser_launches"])],
                ["網頁熔斷器", _breaker_text(s["browser_breaker"])],
                ["熔斷快速中斷 (CIRCUIT_OPEN)", str(s["circuit_open"])],
            ],
        ),
        "",
        "明細：",
        _table(
            ["order_id", "status", "route", "tries", "ms", "dup", "fallback", "ERP 單號 / 錯誤"],
            [
                [
                    x.order_id,
                    x.status.value,
                    x.route_used.value,
                    str(x.attempts),
                    str(x.latency_ms),
                    "Y" if x.duplicate_blocked else "",
                    x.fallback_reason or "",
                    " ".join(filter(None, [x.erp_order_no, x.error_code])),
                ]
                for x in report.results
            ],
        ),
    ]
    shots = s["screenshots"]
    lines.append("")
    lines.append(f"失敗截圖（{len(shots)} 張）：" if shots else "失敗截圖：無")
    lines += [f"  {p}" for p in shots]
    if report.log_path:
        lines.append(f"JSON Log：{report.log_path}")
    return "\n".join(lines)
