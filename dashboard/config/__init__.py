# -*- coding: utf-8 -*-
from __future__ import annotations

from .loader import load_config, load_config_from_dict
from .schema import DashboardConfig

__all__ = ["DashboardConfig", "load_config", "load_config_from_dict"]
