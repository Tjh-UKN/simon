# -*- coding: utf-8 -*-
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Sequence


def utc_now_ts() -> float:
    return datetime.now(tz=timezone.utc).timestamp()


@dataclass(slots=True)
class PartitionRange:
    """
    Describes the logical range covered by a partition (inclusive bounds).
    """

    partition_id: str
    min_step: int
    max_step: int
    db_path: Path
    slug: str | None = None

    def contains(self, step: int) -> bool:
        return self.min_step <= step <= self.max_step


@dataclass(slots=True)
class PartitionRecord:
    """
    Manifest entry persisted to disk.
    """

    partition_id: str
    min_step: int
    max_step: int
    db_path: str
    slug: str | None = None
    status: str = "pending"
    files_total: int = 0
    files_processed: int = 0
    rows_written: int = 0
    snapshot_version: int = 0
    updated_at: float = field(default_factory=utc_now_ts)
    ready_at: float | None = None
    last_error: str | None = None

    def to_dict(self) -> dict:
        return {
            "partition_id": self.partition_id,
            "min_step": self.min_step,
            "max_step": self.max_step,
            "db_path": self.db_path,
            "slug": self.slug,
            "status": self.status,
            "files_total": self.files_total,
            "files_processed": self.files_processed,
            "rows_written": self.rows_written,
            "snapshot_version": self.snapshot_version,
            "updated_at": self.updated_at,
            "ready_at": self.ready_at,
            "last_error": self.last_error,
        }

    @staticmethod
    def from_dict(data: dict) -> "PartitionRecord":
        return PartitionRecord(
            partition_id=str(data["partition_id"]),
            min_step=int(data["min_step"]),
            max_step=int(data["max_step"]),
            db_path=str(data["db_path"]),
            slug=data.get("slug"),
            status=str(data.get("status") or "pending"),
            files_total=int(data.get("files_total", 0)),
            files_processed=int(data.get("files_processed", 0)),
            rows_written=int(data.get("rows_written", 0)),
            snapshot_version=int(data.get("snapshot_version", 0)),
            updated_at=float(data.get("updated_at", 0.0)),
            ready_at=(float(data.get("ready_at", 0.0)) if data.get("ready_at") else None),
            last_error=data.get("last_error"),
        )

    def mark_pending(self, *, snapshot_version: int, files_total: int):
        self.status = "pending"
        self.files_total = files_total
        self.files_processed = 0
        self.rows_written = 0
        self.snapshot_version = snapshot_version
        self.updated_at = utc_now_ts()
        self.ready_at = None
        self.last_error = None

    def mark_ready(self, *, rows_written: int, files_processed: int):
        self.status = "ready"
        self.files_processed = files_processed
        self.rows_written = rows_written
        self.updated_at = utc_now_ts()
        self.ready_at = self.updated_at
        self.last_error = None

    def mark_failed(self, error: str):
        self.status = "failed"
        self.last_error = error
        self.updated_at = utc_now_ts()


def build_partition_id(min_step: int, max_step: int) -> str:
    return f"{min_step:06d}-{max_step:06d}"


def build_slug_partition_id(slug: str | None, min_step: int, max_step: int) -> str:
    base = build_partition_id(min_step, max_step)
    if slug is not None:
        return f"{slug}:{base}"
    return base


def build_partitions(
    steps: Sequence[int],
    *,
    partition_size: int,
    db_root: Path,
) -> List[PartitionRange]:
    if not steps:
        return []
    sorted_steps = sorted(set(step for step in steps if step is not None))
    if not sorted_steps:
        return []
    start = (sorted_steps[0] // partition_size) * partition_size
    end = sorted_steps[-1]
    num_partitions = int(math.ceil((end - start + 1) / partition_size))
    partitions: List[PartitionRange] = []
    db_root.mkdir(parents=True, exist_ok=True)
    for idx in range(num_partitions):
        min_step = start + idx * partition_size
        max_step = min_step + partition_size - 1
        partition_id = build_partition_id(min_step, max_step)
        db_path = db_root / f"partition_{partition_id}.sqlite"
        partitions.append(
            PartitionRange(
                partition_id=partition_id,
                min_step=min_step,
                max_step=max_step,
                db_path=db_path,
            )
        )
    return partitions


def steps_by_partition(partitions: Sequence[PartitionRange]) -> dict[str, PartitionRange]:
    mapping: dict[str, PartitionRange] = {}
    for part in partitions:
        mapping[part.partition_id] = part
    return mapping


def locate_partition(partitions: Sequence[PartitionRange], step: int) -> PartitionRange | None:
    for partition in partitions:
        if partition.contains(step):
            return partition
    return None
