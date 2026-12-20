"""Run records the README quotes (artifacts/e2e_*.json). They are committed, so they must not
carry machine-specific absolute paths (drive letters, home or temp folders, user names)."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|,;()]*")
_POSIX_ROOTS = tuple(
    {PROJECT_ROOT.as_posix(), Path(tempfile.gettempdir()).resolve().as_posix(), Path.home().as_posix(), "/tmp"}
)


def _portable(token: str) -> str:
    """Inside the project -> project-relative POSIX path; anywhere else -> last two parts only."""
    pure = PureWindowsPath(token) if _WINDOWS_PATH.fullmatch(token) else PurePosixPath(token)
    root = PureWindowsPath(str(PROJECT_ROOT)) if isinstance(pure, PureWindowsPath) else PurePosixPath(PROJECT_ROOT.as_posix())
    try:
        return pure.relative_to(root).as_posix()
    except ValueError:
        return "<outside-project>/" + "/".join(pure.parts[-2:])


def _clean_text(text: str) -> str:
    text = _WINDOWS_PATH.sub(lambda m: _portable(m.group(0)), text)
    for root in sorted(_POSIX_ROOTS, key=len, reverse=True):
        text = re.sub(re.escape(root) + r"(/[^\s\"'<>|,;()]*)?", lambda m: _portable(m.group(0)), text)
    return text


def portable(value: Any) -> Any:
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, dict):
        return {k: portable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [portable(v) for v in value]
    return value


def write_record(name: str, data: dict, *, indent: int = 2) -> Path:
    text = json.dumps(portable(data), ensure_ascii=False, indent=indent)
    leaked = _WINDOWS_PATH.search(text) or next((r for r in _POSIX_ROOTS if r in text), None)
    if leaked:  # never commit a record that still points into this machine
        raise AssertionError(f"absolute path left in {name}: {leaked}")
    path = PROJECT_ROOT / "artifacts" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    return path
