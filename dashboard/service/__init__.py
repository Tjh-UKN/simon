# -*- coding: utf-8 -*-
from __future__ import annotations

from .api import DashboardService

try:
    from .routers import create_app
except Exception:  # pragma: no cover - optional dependency
    def create_app(*_args, **_kwargs):
        raise RuntimeError("fastapi is required to use create_app()")

__all__ = ["DashboardService", "create_app"]
