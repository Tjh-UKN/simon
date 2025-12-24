# -*- coding: utf-8 -*-
from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Dict, Iterable, List, Sequence, Tuple

from .partition import PartitionRange, PartitionRecord, build_slug_partition_id, utc_now_ts


class PartitionManifest:
    """
    Durable manifest persisted next to the dataset. Keeps track of partition readiness.
    """

    def __init__(self, root: str | Path, *, manifest_name: str, partition_size: int):
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / manifest_name
        self.partition_size = partition_size
        self.snapshot_version = 0
        self._records: Dict[str, PartitionRecord] = {}
        self._lock = threading.RLock()
        self.load()

    # ----------------------------- storage -----------------------------
    def load(self):
        with self._lock:
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                payload = {}
            except Exception:
                payload = {}
            self.snapshot_version = int(payload.get("snapshot_version", 0))
            recs = payload.get("partitions", [])
            records: Dict[str, PartitionRecord] = {}
            for item in recs:
                try:
                    record = PartitionRecord.from_dict(item)
                    records[record.partition_id] = record
                except Exception:
                    continue
            self._records = records

    def save(self):
        with self._lock:
            data = {
                "snapshot_version": self.snapshot_version,
                "partition_size": self.partition_size,
                "updated_at": utc_now_ts(),
                "partitions": [record.to_dict() for record in self._records.values()],
            }
            self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ----------------------------- API -----------------------------
    def sync(self, partitions: Sequence[PartitionRange]):
        """
        Ensure manifest contains entries for the supplied partitions and
        drop stale ones that are no longer referenced.
        """
        with self._lock:
            existing = dict(self._records)
            fresh: Dict[str, PartitionRecord] = {}
            for partition in partitions:
                record = existing.get(partition.partition_id)
                if record is None:
                    record = PartitionRecord(
                        partition_id=partition.partition_id,
                        min_step=partition.min_step,
                        max_step=partition.max_step,
                        db_path=str(partition.db_path),
                        slug=partition.slug,
                        status="pending",
                    )
                else:
                    record.min_step = partition.min_step
                    record.max_step = partition.max_step
                    record.db_path = str(partition.db_path)
                    record.slug = partition.slug
                fresh[record.partition_id] = record
            self._records = fresh
            self.save()

    def mark_pending(self, partition_id: str, *, files_total: int):
        with self._lock:
            record = self._records[partition_id]
            record.mark_pending(snapshot_version=self.snapshot_version, files_total=files_total)
            self.save()

    def mark_ready(self, partition_id: str, *, rows_written: int, files_processed: int):
        with self._lock:
            record = self._records[partition_id]
            record.mark_ready(rows_written=rows_written, files_processed=files_processed)
            self.save()

    def mark_failed(self, partition_id: str, error: str):
        with self._lock:
            record = self._records[partition_id]
            record.mark_failed(error)
            self.save()

    def as_dict(self) -> Dict[str, PartitionRecord]:
        with self._lock:
            return dict(self._records)

    def current_snapshot_version(self) -> int:
        with self._lock:
            return self.snapshot_version

    def dirty_partitions(
        self,
        partitions: Sequence[PartitionRange],
        *,
        changed_steps: Iterable[int | Sequence[object]],
        force_full: bool = False,
    ) -> List[PartitionRange]:
        with self._lock:
            has_records = bool(self._records)
        if force_full or not has_records:
            return list(partitions)
        normalized: List[Tuple[int, str | None]] = []
        for item in changed_steps:
            if isinstance(item, (list, tuple)) and item:
                step = int(item[0])
                slug = str(item[1]) if len(item) > 1 and item[1] is not None else None
            else:
                step = int(item)
                slug = None
            normalized.append((step, slug))
        if not normalized:
            return []
        dirty_ids = set()
        for step, slug in normalized:
            bucket = (step // self.partition_size) * self.partition_size
            partition_id = build_slug_partition_id(
                slug,
                bucket,
                bucket + self.partition_size - 1,
            )
            dirty_ids.add(partition_id)
        dirty: List[PartitionRange] = []
        for partition in partitions:
            if partition.partition_id in dirty_ids:
                dirty.append(partition)
        return dirty

    def bump_snapshot(self) -> int:
        with self._lock:
            self.snapshot_version += 1
            self.save()
            return self.snapshot_version
