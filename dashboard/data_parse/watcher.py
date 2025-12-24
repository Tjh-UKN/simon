# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import threading
from typing import Awaitable, Callable, List, Optional, Tuple

from .index import IndexStore


class ReindexLoop:
    """
    Background task that periodically refreshes the index and notifies listeners.
    """

    def __init__(
        self,
        index: IndexStore,
        *,
        interval_s: float = 10.0,
        on_change: Callable[[List[Tuple[int, int, str]]], Awaitable[None]]
        | Callable[[List[Tuple[int, int, str]]], None]
        | None = None,
    ):
        self.index = index
        self.interval_s = float(interval_s)
        self._on_change = on_change
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return

        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run_loop(self):
        while not self._stop.is_set():
            changed = self.index.refresh()
            if changed and self._on_change:
                self._notify(changed)
            self._stop.wait(self.interval_s)

    def _notify(self, changed: List[Tuple[int, int, str]]):
        cb = self._on_change
        if cb is None:
            return

        try:
            result = cb(changed)
            if asyncio.iscoroutine(result):
                asyncio.run(result)  # fire-and-forget
        except Exception:
            # Ensure background loop never breaks due to callback issues
            return
