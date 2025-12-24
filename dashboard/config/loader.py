# -*- coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from .schema import DashboardConfig


def load_config(path: str | Path | None = None) -> DashboardConfig:
    """
    Load a dashboard configuration from JSON file.

    When no path is provided, a default configuration pointing to
    ./outputs is returned.
    """

    if path is None:
        return DashboardConfig.default()
    return DashboardConfig.load(path)


def load_config_from_dict(data: Dict[str, Any], *, base_dir: str | Path | None = None) -> DashboardConfig:
    """
    Construct a DashboardConfig from an in-memory dictionary.
    """

    base = Path(base_dir) if base_dir else None
    return DashboardConfig.from_mapping(data, base_dir=base)
