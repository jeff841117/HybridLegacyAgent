"""Structured JSON logging and failure-artifact naming."""

from __future__ import annotations

import json
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TextIO


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class JsonLogger:
    """One JSON object per line, written to ``{logs_dir}/{run_id}.jsonl`` (and optionally stderr).

    Events are also kept in memory so the caller (CLI, tests) can inspect them without
    re-parsing the file.
    """

    def __init__(self, run_id: str, logs_dir: str | Path, *, echo: Optional[TextIO] = None):
        self.run_id = run_id
        self.path = Path(logs_dir) / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._echo = echo
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self._fh = self.path.open("a", encoding="utf-8")

    def event(self, event: str, level: str = "INFO", **fields: Any) -> dict[str, Any]:
        record = {"ts": utc_now_iso(), "level": level, "event": event, "run_id": self.run_id, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self.events.append(record)
            self._fh.write(line + "\n")
            self._fh.flush()
            if self._echo is not None:
                print(line, file=self._echo, flush=True)
        return record

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")


def safe_name(value: str, limit: int = 64) -> str:
    return _UNSAFE.sub("_", value)[:limit] or "unknown"


class ArtifactStore:
    """Builds ``{root}/{run_id}_{order_id}_{timestamp}.png|.html`` paths."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def base_path(self, run_id: str, order_id: str) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        return self.root / f"{safe_name(run_id)}_{safe_name(order_id)}_{stamp}"


def stderr_or_none(enabled: bool) -> Optional[TextIO]:
    return sys.stderr if enabled else None
