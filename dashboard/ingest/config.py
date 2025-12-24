# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Sequence


def _cpu_count(default: int = 4) -> int:
    try:
        value = os.cpu_count()
    except Exception:
        value = None
    if not value or value <= 0:
        return default
    return value


@dataclass(slots=True)
class IngestSettings:
    """
    Tunables for the partitioned ingest pipeline.
    """

    root_dir: str
    path_template: str = "{step}/{rank}/"
    files: Sequence[str] = field(default_factory=list)
    partition_size: int = 400
    partition_target_bytes: int = 0
    partition_step_limit: int = 10000
    parse_workers: int = 0
    inflight_parse: int = 0
    writer_workers: int = 0
    writer_batch_size: int = 4000
    writer_flush_rows: int = 20000
    io_queue_size: int = 8
    chunk_size: int = 512 * 1024
    streaming_threshold: int = 64 * 1024 * 1024
    manifest_name: str = ".simon_dashboard_manifest.json"
    db_dir_name: str = ".simon_dashboard"

    def __post_init__(self):
        self.partition_size = max(1, int(self.partition_size))
        self.partition_target_bytes = max(0, int(self.partition_target_bytes))
        try:
            step_limit = int(self.partition_step_limit)
        except (TypeError, ValueError):
            step_limit = self.partition_size
        self.partition_step_limit = max(self.partition_size, max(1, step_limit))
        cpu = _cpu_count()
        if self.parse_workers <= 0:
            self.parse_workers = max(1, cpu)
        if self.inflight_parse <= 0:
            self.inflight_parse = max(2, self.parse_workers * 2)
        if self.writer_workers <= 0:
            self.writer_workers = min(16, max(1, cpu))
        self.writer_batch_size = max(256, int(self.writer_batch_size))
        self.writer_flush_rows = max(self.writer_batch_size, int(self.writer_flush_rows))
        self.io_queue_size = max(2, int(self.io_queue_size))
        self.chunk_size = max(32 * 1024, int(self.chunk_size))
        self.streaming_threshold = max(0, int(self.streaming_threshold))
        self.root_dir = str(Path(self.root_dir).expanduser().resolve())
        if not isinstance(self.files, (list, tuple)):
            self.files = [str(self.files)]
        else:
            self.files = [str(item) for item in self.files]

    @property
    def db_root(self) -> Path:
        return Path(self.root_dir) / self.db_dir_name

    @property
    def manifest_path(self) -> Path:
        return Path(self.root_dir) / self.manifest_name
