# -*- coding: utf-8 -*-
"""
Simon dashboard package.

This package exposes the high-performance visualization stack designed for
large-scale training metric exploration. The key submodules are:

- dashboard.config: configuration schemas and loading helpers
- dashboard.data_parse: directory scanners and incremental indexing
- dashboard.normalizer: data aggregation, hierarchy building, and numerical utilities
- dashboard.service: service façade and API routers
- dashboard.web: modern front-end assets
- dashboard.tasks: background workers (reindexing, cache warmup, etc.)
"""

from __future__ import annotations

from .service.api import DashboardService  # noqa: F401

__all__ = ["DashboardService"]
