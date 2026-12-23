"""Hybrid Legacy Agent CLI.

    python cli.py demo                 # start (or attach to) the mock ERP, run the mixed chaos batch
    python cli.py demo --batch-id X    # replay batch X: everything must come back skipped_idempotent
    python cli.py sync orders.json     # sync your own orders (a JSON list) to a running ERP
    python cli.py serve --chaos        # run the mock ERP in the foreground
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx

from agent import AgentConfig, HybridSyncAgent, Route, Status, SyncResult, render_summary
from agent.ledger import IdempotencyLedger
from mock_erp.runner import ErpProcess, is_mock_erp, port_in_use
from scenario import CHAOS_PROFILE, Case, build_batch, chaos_rules

STATE_DIR = Path(".state")


def _utf8_stdout() -> None:
    # Windows pipes default to the ANSI code page; the summary table is Chinese.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _expected(case: Case, replay: bool) -> tuple[Status, Optional[Route], Optional[str]]:
    """What a correct agent must produce for each scenario case (first run vs. replay)."""
    if case.kind == "invalid":
        return Status.FAILED, Route.API, "validation_error"
    if case.kind == "broken":
        return Status.FAILED, None, "retries_exhausted"
    if case.kind == "conflict":
        return Status.FAILED, Route.NONE, "idempotency_conflict"
    if replay or case.kind == "duplicate":
        return Status.COMPLETED, Route.SKIPPED, None
    route = {"api": Route.API, "ghost_write": Route.API}.get(case.kind, Route.BROWSER)
    return Status.COMPLETED, route, None


def _matches(result: SyncResult, expected: tuple[Status, Optional[Route], Optional[str]]) -> bool:
    status, route, code = expected
    return result.status is status and (route is None or result.route_used is route) and result.error_code == code


def _progress(result: SyncResult) -> None:
    mark = {Status.COMPLETED: "OK  ", Status.CIRCUIT_OPEN: "OPEN"}.get(result.status, "FAIL")
    extra = " ".join(filter(None, [result.erp_order_no, result.error_code]))
    dup = " dup-blocked" if result.duplicate_blocked else ""
    print(f"  [{mark}] {result.order_id:<24} {result.route_used.value:<19} tries={result.attempts} "
          f"{result.latency_ms:>6} ms  {extra}{dup}", flush=True)


def cmd_demo(args: argparse.Namespace) -> int:
    STATE_DIR.mkdir(exist_ok=True)
    started: Optional[ErpProcess] = None
    base_url = (args.erp_url or f"http://127.0.0.1:{args.port}").rstrip("/")

    if is_mock_erp(base_url):
        print(f"連接到既有的 Mock ERP：{base_url}")
    elif args.erp_url:
        print(f"錯誤：{base_url} 不是可用的 Mock ERP（/healthz 沒回應）", file=sys.stderr)
        return 2
    elif port_in_use(args.port):
        print(f"錯誤：port {args.port} 已被其他程式占用，請改用 --port", file=sys.stderr)
        return 2
    else:
        started = ErpProcess(args.port, STATE_DIR / "erp.db", log_path=STATE_DIR / "erp.log").start()
        print(f"已啟動 Mock ERP：{base_url}（pid {started.proc.pid}，資料庫 {STATE_DIR / 'erp.db'}）")

    admin = httpx.Client(base_url=base_url, timeout=10)
    previous_chaos = admin.get("/__admin/chaos").json()
    try:
        prefix = args.batch_id or f"DEMO{datetime.now():%m%d%H%M%S}"
        batch = build_batch(prefix)
        patch = {"rules": previous_chaos.get("rules", []) + chaos_rules(prefix), "seed": args.seed}
        if not args.no_chaos:
            patch.update(CHAOS_PROFILE)
        admin.put("/__admin/chaos", json=patch).raise_for_status()

        config = AgentConfig.from_env(
            erp_base_url=base_url,
            ledger_path=str(STATE_DIR / "agent_ledger.db"),
            **_browser_options(args),
            api_timeout_s=2.0,
            confirm_timeout_s=6.0,
            backoff_cap_s=4.0,
        )
        replay = IdempotencyLedger(config.ledger_path).get(f"{prefix}-R01") is not None
        chaos_desc = "關閉（只保留決定性規則）" if args.no_chaos else (
            f"開啟：彈窗 {CHAOS_PROFILE['modal_rate']:.0%}、延遲 {CHAOS_PROFILE['delay_rate']:.0%}"
            f"（{CHAOS_PROFILE['delay_min_s']:.0f}~{CHAOS_PROFILE['delay_max_s']:.0f} 秒）、假卡死 {CHAOS_PROFILE['freeze_rate']:.0%}")
        print(f"批次 {prefix}：{len(batch)} 筆訂單{'（重播：本地帳本已有這批）' if replay else ''}")
        print(f"Chaos Mode：{chaos_desc}，seed={args.seed}")
        print("處理中…")

        with HybridSyncAgent(config) as agent:
            report = agent.run([c.order for c in batch], on_result=_progress)
        print(render_summary(report))

        mismatches = [
            (case, res) for case, res in zip(batch, report.results) if not _matches(res, _expected(case, replay))
        ]
        stats = admin.get("/__admin/stats").json()
        dups = {k: v for k, v in stats["duplicate_external_ids"].items() if k.startswith(f"{prefix}-")}
        print()
        print(f"與預期結果相符：{len(batch) - len(mismatches)}/{len(batch)}")
        for case, res in mismatches:
            print(f"  不符：{res.order_id}（{case.kind}）→ {res.status.value} {res.route_used.value} {res.error_code}")
        print(f"ERP 內本批重複訂單：{len(dups)} {dups if dups else ''}")
        if not replay:
            print(f"重播同一批（應全數 skipped_idempotent）：python cli.py demo --batch-id {prefix}")
        return 0 if not mismatches and not dups else 1
    finally:
        try:
            admin.put("/__admin/chaos", json=previous_chaos)
        except httpx.HTTPError:
            pass
        admin.close()
        if started and not args.keep_erp:
            started.stop()
            print("已關閉 Mock ERP。")


def _browser_options(args: argparse.Namespace) -> dict:
    """--headed / --slow-mo / --record-video / --browser-channel -> AgentConfig overrides (env values stay unless a flag is given)."""
    opts: dict = {}
    if args.headed:
        opts["headless"] = False
    if args.slow_mo is not None:
        opts["slow_mo_ms"] = args.slow_mo
    if args.record_video:
        opts["record_video_dir"] = args.record_video
    if args.browser_channel:
        opts["browser_channel"] = args.browser_channel
    return opts


def cmd_sync(args: argparse.Namespace) -> int:
    orders = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if not isinstance(orders, list):
        print("錯誤：檔案內容必須是訂單的 JSON 陣列", file=sys.stderr)
        return 2
    config = AgentConfig.from_env(**({"erp_base_url": args.erp_url} if args.erp_url else {}), **_browser_options(args))
    if not is_mock_erp(config.erp_base_url):
        print(f"錯誤：{config.erp_base_url} 沒有回應，請先執行 python cli.py serve", file=sys.stderr)
        return 2
    with HybridSyncAgent(config) as agent:
        report = agent.run(orders, on_result=_progress)
    print(render_summary(report))
    s = report.summary()
    return 0 if s["failed"] == 0 and s["circuit_open"] == 0 else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import os

    from mock_erp.__main__ import main as serve_main

    if args.chaos:
        os.environ["ERP_CHAOS"] = "1"
    serve_main(["--port", str(args.port)] + (["--db", args.db] if args.db else []))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    _utf8_stdout()
    parser = argparse.ArgumentParser(prog="cli.py", description="Hybrid Legacy Agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    demo = sub.add_parser("demo", help="run the mixed chaos batch and print the summary table")
    demo.add_argument("--port", type=int, default=8000, help="mock ERP port (default 8000)")
    demo.add_argument("--erp-url", help="attach to this ERP instead of starting one")
    demo.add_argument("--batch-id", help="order id prefix; reuse one to replay a batch")
    demo.add_argument("--seed", type=int, default=20261218, help="chaos RNG seed")
    demo.add_argument("--no-chaos", action="store_true", help="disable random modal/delay/freeze")
    demo.add_argument("--headed", action="store_true", help="show the browser window")
    demo.add_argument("--slow-mo", type=float, metavar="MS", help="pause MS milliseconds after every browser action")
    demo.add_argument("--record-video", metavar="DIR", help="record the browser session as .webm files into DIR")
    demo.add_argument("--browser-channel", metavar="NAME",
                      help="use an installed browser instead of the bundled Chromium: chrome or msedge")
    demo.add_argument("--keep-erp", action="store_true", help="leave the ERP running afterwards")
    demo.set_defaults(func=cmd_demo)

    sync = sub.add_parser("sync", help="sync orders from a JSON file")
    sync.add_argument("file")
    sync.add_argument("--erp-url")
    sync.add_argument("--headed", action="store_true", help="show the browser window")
    sync.add_argument("--slow-mo", type=float, metavar="MS", help="pause MS milliseconds after every browser action")
    sync.add_argument("--record-video", metavar="DIR", help="record the browser session as .webm files into DIR")
    sync.add_argument("--browser-channel", metavar="NAME",
                      help="use an installed browser instead of the bundled Chromium: chrome or msedge")
    sync.set_defaults(func=cmd_sync)

    serve = sub.add_parser("serve", help="run the mock ERP in the foreground")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--db")
    serve.add_argument("--chaos", action="store_true", help="ERP_CHAOS=1 (default random chaos rates)")
    serve.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
