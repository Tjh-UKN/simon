# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
from typing import List, Tuple

from ..data_parse import ReindexLoop
from ..service.api import DashboardService

logger = logging.getLogger(__name__)


def start_reindex_worker(service: DashboardService, *, interval_s: float = 10.0) -> ReindexLoop:
    """
    Start a background reindex worker that refreshes the store at a fixed interval.
    """

    async def on_change(changed: List[Tuple[int, int, str]]):
        logger.info("dashboard index refreshed; %s rank files changed", len(changed))
        service.sync_after_external_refresh(changed)

    loop = ReindexLoop(service.index, interval_s=interval_s, on_change=on_change)
    loop.start()
    return loop
