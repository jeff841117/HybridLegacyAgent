"""Start/stop the mock ERP as a subprocess (used by cli.py and the test suite)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def is_mock_erp(base_url: str, timeout: float = 1.0) -> bool:
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/healthz", timeout=timeout)
        return resp.status_code == 200 and resp.json().get("service") == "mock-legacy-erp"
    except (httpx.HTTPError, ValueError):
        return False


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


class ErpProcess:
    def __init__(
        self,
        port: int,
        db_path: str | Path,
        *,
        env: Optional[dict[str, str]] = None,
        host: str = "127.0.0.1",
        log_path: Optional[str | Path] = None,
    ):
        self.port = port
        self.host = host
        self.db_path = str(db_path)
        self.env = env or {}
        self.log_path = Path(log_path) if log_path else None
        self.proc: Optional[subprocess.Popen] = None
        self._log_fh = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, timeout_s: float = 20.0) -> "ErpProcess":
        env = {**os.environ, **self.env, "PYTHONUNBUFFERED": "1"}
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_fh = self.log_path.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mock_erp", "--host", self.host, "--port", str(self.port), "--db", self.db_path],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=self._log_fh or subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"mock ERP exited early with code {self.proc.returncode} (log: {self.log_path})")
            if is_mock_erp(self.base_url, timeout=0.5):
                return self
            time.sleep(0.1)
        self.stop()
        raise RuntimeError(f"mock ERP did not become healthy on {self.base_url} within {timeout_s}s")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None

    def __enter__(self) -> "ErpProcess":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
