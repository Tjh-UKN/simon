# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import logging
from pathlib import Path

try:
    import uvicorn
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("uvicorn is required to run the dashboard server") from exc

from fastapi.responses import ORJSONResponse

from .service.routers import create_app
from .tasks import start_reindex_worker

logger = logging.getLogger("simon.dashboard.server")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Simon dashboard server")
    parser.add_argument(
        "config",
        nargs="?",
        default=None,
        help="Path to dashboard configuration JSON (optional; defaults to ./outputs)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload (development)")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--reindex-interval", type=float, default=15.0, help="Seconds between background reindex runs")
    parser.add_argument("--workers", type=int, default=1, help="Number of uvicorn workers to spawn")
    return parser.parse_args()


def main():
    args = parse_args()
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    if cfg_path and not cfg_path.exists():
        raise SystemExit(f"config file not found: {cfg_path}")

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO))

    app = create_app(str(cfg_path) if cfg_path else None)
    app.default_response_class = ORJSONResponse
    multiple_workers = max(1, args.workers)
    if multiple_workers > 1 and args.reload:
        logger.warning("Multiple workers are ignored when --reload is enabled.")

    # Start reindex worker after app startup
    @app.on_event("startup")
    async def _startup():
        if multiple_workers > 1:
            logger.info("Skipping background reindex worker in multi-worker mode.")
            return
        container = getattr(app.state, "dashboard_container", None)
        if not container:
            return
        container.refresh()
        loop = start_reindex_worker(container.service, interval_s=args.reindex_interval)
        app.state.reindex_loop = loop

    @app.on_event("shutdown")
    async def _shutdown():
        if multiple_workers > 1:
            return
        loop = getattr(app.state, "reindex_loop", None)
        if loop:
            loop.stop()

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
        workers=None if args.reload else multiple_workers,
    )


if __name__ == "__main__":
    main()
