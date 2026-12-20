"""Run the mock ERP: ``python -m mock_erp --port 8000``."""

from __future__ import annotations

import argparse
import os

import uvicorn

from .app import create_app
from .config import ServerSettings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Mock legacy ERP (REST API v1 + 2014 web backoffice)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ERP_PORT", "8000")))
    parser.add_argument("--db", help="SQLite path (default: ERP_DB_PATH or .state/erp.db)")
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args(argv)

    settings = ServerSettings.from_env()
    if args.db:
        settings = settings.model_copy(update={"db_path": args.db})
    uvicorn.run(
        create_app(settings),
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        timeout_graceful_shutdown=2,
    )


if __name__ == "__main__":
    main()
