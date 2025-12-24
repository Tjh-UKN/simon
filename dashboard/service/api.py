"""Simplified dashboard service that focuses on the core workflows.

The service scans a root directory for JSON files laid out as
{step}/{rank}/{slug}.json (the template is configurable) and exposes
utilities to:

- list available steps and ranks
- compute cross-step trends for every module/statistic pair
- build same-step heatmaps

All advanced features from the previous iteration (hierarchy browsing,
regex filtering, smoothing, sampling, etc.) have been intentionally
removed to keep the behaviour minimal and transparent.
"""

from __future__ import annotations

import heapq
import logging
import math
import os
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Set, TypeVar

try:
    import duckdb  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    duckdb = None

from ..config import DashboardConfig
from ..data_parse.index import IndexStore
from ..ingest import IngestSettings, PartitionIngestResult, PartitionedIngestPipeline
from ..ingest.partition import PartitionRecord
from ..normalizer.hierarchy import HierarchyBuilder, HierNode, HierarchyIndex
from ..stats import STAT_COLUMNS, STAT_NAMES, STAT_SPECS, stat_column

_AUTO_SLUG_SENTINEL = "<auto>"
_DEFAULT_SCOPE = "descendants"
_VALID_SCOPE = {"descendants", "children"}
_DEFAULT_TREND_MAX_POINTS = 1200
_DEFAULT_TREND_MAX_MODULES = 100
_DEFAULT_TREND_STEP_LIMIT = 1000
_TREND_VIEWPORT_OVERDRAW = 1.6
_DOWNSAMPLE_BASE_SPAN = 1
_DOWNSAMPLE_FACTOR = 4
_DOWNSAMPLE_MAX_LEVELS = 6

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrendSeries:
    module: str
    rank: int
    slug: str
    points: List[Tuple[int, Optional[float], Optional[str]]]


@dataclass(frozen=True)
class HeatmapRow:
    module: str
    values: List[Optional[float]]


@dataclass
class CachedModules:
    snapshot_version: int
    data: Dict[str, Dict[str, float]]


class _SeriesAccumulator:
    __slots__ = ("points", "events", "min_value", "max_value", "_limit")

    def __init__(self, limit: int) -> None:
        self.points: List[Tuple[int, float]] = []
        self.events: List[Tuple[int, str]] = []
        self.min_value = float("inf")
        self.max_value = float("-inf")
        self._limit = max(0, int(limit))

    def add(self, step: int, value: float) -> None:
        self.points.append((step, value))
        if value < self.min_value:
            self.min_value = value
        if value > self.max_value:
            self.max_value = value
        self._maybe_trim()

    def _maybe_trim(self) -> None:
        if self._limit <= 0:
            return
        # Trim aggressively once the buffer exceeds twice the limit to keep memory bounded
        if len(self.points) > self._limit * 2:
            self.points = _downsample_points(self.points, self._limit)

    def score(self) -> float:
        if not self.points:
            return 0.0
        return self.max_value - self.min_value

    def add_event(self, step: int, flag: str) -> None:
        if self.events and self.events[-1][0] == step:
            self.events[-1] = (step, flag)
        else:
            self.events.append((step, flag))


def _downsample_points(points: Sequence[Tuple[int, float]], limit: int) -> List[Tuple[int, float]]:
    raw_len = len(points)
    if limit <= 0 or raw_len <= limit:
        sampled = list(points)
    else:
        # Largest-Triangle-Three-Buckets downsampling retains visual trends.
        limit = max(3, limit)
        bucket_size = (raw_len - 2) / float(limit - 2)
        sampled: List[Tuple[int, float]] = [points[0]]
        a = 0
        for i in range(1, limit - 1):
            start = int(math.floor((i - 1) * bucket_size) + 1)
            end = int(math.floor(i * bucket_size) + 1)
            end = min(end, raw_len - 1)
            if start >= end:
                start = max(1, min(start, raw_len - 2))
                end = start + 1
            segment = points[start:end]
            if not segment:
                continue
            avg_x = sum(pt[0] for pt in segment) / len(segment)
            avg_y = sum(pt[1] for pt in segment) / len(segment)
            range_start = int(math.floor((i - 1) * bucket_size) + 1)
            range_end = int(math.floor(i * bucket_size) + 1)
            range_end = min(range_end, raw_len - 1)
            max_area = -1.0
            chosen_index = range_start
            ax, ay = points[a]
            for idx in range(range_start, range_end):
                px, py = points[idx]
                area = abs((ax - avg_x) * (py - ay) - (ax - px) * (avg_y - ay))
                if area > max_area:
                    max_area = area
                    chosen_index = idx
            sampled.append(points[chosen_index])
            a = chosen_index
        sampled.append(points[-1])
    if raw_len >= 1 and not sampled:
        return [points[0]]
    if raw_len >= 2 and len(sampled) < 2:
        return [points[0], points[-1]]
    if raw_len == 1 and len(sampled) == 1:
        sampled = [sampled[0], sampled[0]]
    return sampled


def _stat_row_sort_key(row: Tuple[Any, ...]) -> Tuple[Any, Any, Any, Any]:
    return (row[3], row[0], row[1], row[2])


def _merge_sorted_batches(batches: Sequence[Sequence[Tuple[Any, ...]]]) -> List[Tuple[Any, ...]]:
    non_empty = [batch if isinstance(batch, list) else list(batch) for batch in batches if batch]
    if not non_empty:
        return []
    if len(non_empty) == 1:
        batch = non_empty[0]
        return batch if isinstance(batch, list) else list(batch)
    return list(heapq.merge(*non_empty, key=_stat_row_sort_key))


def _select_downsample_level(step_span: int, max_points: int) -> int:
    base_span = _DOWNSAMPLE_BASE_SPAN
    factor = _DOWNSAMPLE_FACTOR
    max_levels = _DOWNSAMPLE_MAX_LEVELS
    level = 0
    while level < max_levels - 1:
        span = base_span * (factor ** level)
        approx_points = step_span / float(span)
        if approx_points <= max_points or max_points <= 0:
            break
        level += 1
    return level


_STAT_NAME_TO_IDX: Dict[str, int] = {spec.name: idx for idx, spec in enumerate(STAT_SPECS)}


def _open_readonly_connection(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path).expanduser().resolve()
    uri = f"file:{path.as_posix()}?mode=ro&cache=shared&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only=ON;")
    conn.execute("PRAGMA cache_size=-100000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA mmap_size=268435456;")
    return conn


def _execute_partition_queries(task: Tuple[str, List[Tuple[str, Tuple[Any, ...]]]]) -> List[Tuple[Any, ...]]:
    path_str, queries = task
    if not queries:
        return []
    conn = _open_readonly_connection(path_str)
    try:
        batches: List[Sequence[Tuple[Any, ...]]] = []
        for sql, params in queries:
            cursor = conn.execute(sql, params)
            batches.append(cursor.fetchall())
        return _merge_sorted_batches(batches)
    finally:
        conn.close()


def _classify_metric_value(value: Any) -> Tuple[Optional[float], Optional[str]]:
    if value is None:
        return None, None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None, None
    if math.isnan(numeric):
        return None, "nan"
    if math.isinf(numeric):
        return None, "inf" if numeric > 0 else "-inf"
    return numeric, None


def _merge_points_with_events(
    points: Sequence[Tuple[int, float]],
    events: Sequence[Tuple[int, str]],
) -> List[Tuple[int, Optional[float], Optional[str]]]:
    if not events:
        return [(int(step), float(value)) for step, value in points]
    event_map = {int(step): flag for step, flag in events}
    merged: List[Tuple[int, Optional[float], Optional[str]]] = []
    point_steps = set()
    for step, value in points:
        step_int = int(step)
        point_steps.add(step_int)
        flag = event_map.get(step_int)
        if flag is None:
            merged.append((step_int, float(value)))
        else:
            merged.append((step_int, float(value), flag))
    for step, flag in event_map.items():
        if step not in point_steps:
            merged.append((step, None, flag))
    merged.sort(key=lambda item: item[0])
    return merged


def _stream_series(
    rows: Iterable[Tuple[int, int, str, str, float]],
    *,
    limit: int,
    allowed_modules_per_step: Optional[Dict[int, Set[str]]] = None,
    keywords: Optional[Sequence[str]] = None,
) -> Iterator[Tuple[str, Dict[Tuple[int, str], _SeriesAccumulator]]]:
    current_module: Optional[str] = None
    builders: Dict[Tuple[int, str], _SeriesAccumulator] = {}
    keyword_cache: Dict[str, bool] = {}

    def _keyword_match(name: str) -> bool:
        if not keywords:
            return True
        cached = keyword_cache.get(name)
        if cached is not None:
            return cached
        lowered = name.lower()
        result = all(token in lowered for token in keywords)
        keyword_cache[name] = result
        return result

    for step, rank, slug, module, raw_value in rows:
        if allowed_modules_per_step is not None:
            allowed_modules = allowed_modules_per_step.get(step)
            if allowed_modules is not None:
                if not allowed_modules or module not in allowed_modules:
                    continue
        if not _keyword_match(module):
            continue
        if module != current_module:
            if current_module is not None and builders:
                yield current_module, builders
            current_module = module
            builders = {}
        cleaned, flag = _classify_metric_value(raw_value)
        if cleaned is None and flag is None:
            continue
        key = (rank, slug)
        builder = builders.get(key)
        if builder is None:
            builder = _SeriesAccumulator(limit)
            builders[key] = builder
        if flag:
            builder.add_event(int(step), flag)
        if cleaned is not None:
            builder.add(int(step), cleaned)
    if current_module is not None and builders:
        yield current_module, builders
class PartitionedMetricView:
    """
    Lightweight read-side facade over the partitioned SQLite shards.
    """

    _MAX_TARGETS_PER_QUERY = 20000

    def __init__(self, settings: IngestSettings, pipeline: PartitionedIngestPipeline):
        self.settings = settings
        self._pipeline = pipeline
        # Cache read-only connections per-partition to avoid per-query connect/close overhead
        self._conns: Dict[Path, sqlite3.Connection] = {}
        self._conn_lock = threading.Lock()
        self._record_interval_cache: Dict[Optional[str], List[Any]] = {}
        self._record_interval_cache_token: Tuple[int, Tuple[str, ...]] | None = None

    def has_ready_partitions(self) -> bool:
        return any(record.status == "ready" for record in self._records().values())

    def snapshot_version(self) -> int:
        return self._pipeline.manifest.current_snapshot_version()

    def ready_state(self) -> Dict[str, Any]:
        records = self._records()
        return {
            "snapshot_version": self.snapshot_version(),
            "partition_size": self.settings.partition_size,
            "partition_target_bytes": self.settings.partition_target_bytes,
            "partition_step_limit": self.settings.partition_step_limit,
            "partitions": [record.to_dict() for record in records.values()],
        }

    def load_modules(self, step: int, rank: int, slug: str) -> Dict[str, Dict[str, float]]:
        record = self._record_for_step(step, slug)
        if record is None or record.status != "ready":
            raise FileNotFoundError(f"partition for step {step} not ready")
        column_sql = ", ".join(f"m.{column}" for column in STAT_COLUMNS)
        rows = self._fetch(
            record,
            f"""
            SELECT d.name, {column_sql}
            FROM metrics AS m
            JOIN d_module AS d ON d.id = m.module_id
            WHERE m.step = ? AND m.rank = ?
            ORDER BY d.name
            """,
            (step, rank),
        )
        modules: Dict[str, Dict[str, float]] = {}
        for row in rows:
            module = str(row[0])
            stats: Dict[str, float] = {}
            for stat_name, value in zip(STAT_NAMES, row[1:]):
                if value is None:
                    continue
                stats[stat_name] = float(value)
            modules[module] = stats
        return modules

    def distinct_stats(self) -> List[str]:
        ordered: List[str] = []
        for record in self._records().values():
            if record.status != "ready":
                continue
            rows = self._fetch(
                record,
                "SELECT name FROM d_stat ORDER BY idx, name",
                (),
            )
            if rows:
                ordered = [str(name) for (name,) in rows]
                break
        if not ordered:
            ordered = list(STAT_NAMES)
        return ordered

    def distinct_modules(self) -> List[str]:
        values: set[str] = set()
        for record in self._records().values():
            if record.status != "ready":
                continue
            rows = self._fetch(record, "SELECT name FROM d_module", ())
            for (name,) in rows:
                values.add(str(name))
        return sorted(values)

    # ---------------------- internals ----------------------
    def _records(self) -> Dict[str, Any]:
        return self._pipeline.manifest.as_dict()

    def _record_for_step(self, step: int, slug: Optional[str]):
        slug_key = slug if slug else None
        by_slug = self._records_by_slug()
        entries = by_slug.get(slug_key)
        if not entries:
            return None
        low = 0
        high = len(entries) - 1
        while low <= high:
            mid = (low + high) // 2
            record = entries[mid]
            if step < record.min_step:
                high = mid - 1
            elif step > record.max_step:
                low = mid + 1
            else:
                return record
        return None

    def _records_by_slug(self) -> Dict[Optional[str], List[Any]]:
        records = self._records()
        token = (
            self._pipeline.manifest.current_snapshot_version(),
            tuple(sorted(records.keys())),
        )
        if self._record_interval_cache_token != token:
            mapping: Dict[Optional[str], List[Any]] = {}
            for record in records.values():
                slug_key = record.slug if record.slug else None
                mapping.setdefault(slug_key, []).append(record)
            for entries in mapping.values():
                entries.sort(key=lambda item: item.min_step)
            self._record_interval_cache = mapping
            self._record_interval_cache_token = token
        return self._record_interval_cache

    def _get_conn(self, record) -> sqlite3.Connection:
        path = Path(record.db_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"partition db missing: {path}")
        with self._conn_lock:
            conn = self._conns.get(path)
            if conn is not None:
                return conn
            uri = f"file:{path.as_posix()}?mode=ro&cache=shared&immutable=1"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.execute("PRAGMA query_only=ON;")
            conn.execute("PRAGMA cache_size=-100000;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA mmap_size=268435456;")
            self._conns[path] = conn
            return conn

    def _fetch(self, record, sql: str, params: Tuple[Any, ...]) -> List[Tuple[Any, ...]]:
        conn = self._get_conn(record)
        cursor = conn.execute(sql, params)
        return cursor.fetchall()

    def close_all(self) -> None:
        with self._conn_lock:
            for conn in self._conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()

    def reset_connections(self) -> None:
        self.close_all()

    def _chunk_targets(
        self,
        combos: Sequence[Tuple[int, int, str]],
    ) -> Iterable[List[Tuple[int, int, str]]]:
        size = self._MAX_TARGETS_PER_QUERY
        return (list(combos[idx : idx + size]) for idx in range(0, len(combos), size))

    def load_modules_for_step(
        self,
        step: int,
        rank_slug_pairs: Sequence[Tuple[int, str]],
    ) -> Dict[int, Dict[str, Dict[str, float]]]:
        if not rank_slug_pairs:
            return {}
        grouped: Dict[Optional[str], List[int]] = {}
        for rank, slug in rank_slug_pairs:
            grouped.setdefault(slug, []).append(int(rank))
        result: Dict[int, Dict[str, Dict[str, float]]] = {}
        for slug, ranks in grouped.items():
            if not ranks:
                continue
            record = self._record_for_step(step, slug)
            if record is None or record.status != "ready":
                raise FileNotFoundError(f"partition for step {step} slug={slug} not ready")
            placeholders = ",".join(["?"] * len(ranks))
            params: List[Any] = [step, *ranks]
            sql = (
                f"SELECT m.rank, d.name, {', '.join(f'm.{col}' for col in STAT_COLUMNS)} "
                f"FROM metrics AS m "
                f"JOIN d_module AS d ON d.id = m.module_id "
                f"WHERE m.step = ? AND m.rank IN ({placeholders}) "
                f"ORDER BY d.name"
            )
            rows = self._fetch(record, sql, tuple(params))
            for row in rows:
                row_rank = int(row[0])
                module = str(row[1])
                span = row[2:]
                entry = result.setdefault(row_rank, {}).setdefault(module, {})
                for stat_name, value in zip(STAT_NAMES, span):
                    if value is None:
                        continue
                    entry[stat_name] = float(value)
        return result

    def load_module_names_for_step(
        self,
        step: int,
        rank_slug_pairs: Sequence[Tuple[int, str]],
    ) -> Dict[Tuple[int, str], Set[str]]:
        if not rank_slug_pairs:
            return {}
        grouped: Dict[Optional[str], List[int]] = {}
        for rank, slug in rank_slug_pairs:
            grouped.setdefault(slug, []).append(int(rank))
        result: Dict[Tuple[int, str], Set[str]] = {}
        for slug, ranks in grouped.items():
            if not ranks:
                continue
            record = self._record_for_step(step, slug)
            if record is None or record.status != "ready":
                raise FileNotFoundError(f"partition for step {step} slug={slug} not ready")
            slug_pairs = [(rank, slug) for rank in ranks]
            for chunk in self._chunk_targets(slug_pairs):
                if not chunk:
                    continue
                ranks_chunk = [int(rank) for rank, _slug in chunk]
                placeholders = ",".join(["?"] * len(ranks_chunk))
                params: List[Any] = [step, *ranks_chunk]
                sql = (
                    f"""
                    SELECT DISTINCT ms.rank, d.name
                    FROM module_set_step AS ms
                    JOIN d_module AS d ON d.id = ms.module_id
                    WHERE ms.step = ? AND ms.rank IN ({placeholders})
                    ORDER BY d.name
                    """
                )
                rows = self._fetch(record, sql, tuple(params))
                for rank, module in rows:
                    slug_key = slug if slug is not None else _AUTO_SLUG_SENTINEL
                    key = (int(rank), slug_key)
                    result.setdefault(key, set()).add(str(module))
        return result

    def load_stat_for_targets(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
    ) -> Iterable[Tuple[int, int, str, str, float]]:
        if not stat_key or not targets:
            return iter(())
        column = stat_column(stat_key)
        if not column:
            return iter(())
        grouped: Dict[str, List[Tuple[int, int, str]]] = {}
        ready_records: Dict[str, Any] = {}
        for step, rank, slug in targets:
            record = self._record_for_step(int(step), slug)
            if record is None or record.status != "ready":
                continue
            grouped.setdefault(record.partition_id, []).append((int(step), int(rank), slug))
            ready_records[record.partition_id] = record

        if not grouped:
            return iter(())

        partition_jobs: Dict[str, List[Tuple[str, Tuple[Any, ...]]]] = {}
        record_by_path: Dict[str, Any] = {}
        for partition_id, combos in grouped.items():
            record = ready_records[partition_id]
            record_path = Path(record.db_path).expanduser().resolve()
            path_key = str(record_path)
            record_by_path[path_key] = record
            jobs = partition_jobs.setdefault(path_key, [])
            rank_ranges: Dict[int, Tuple[int, int]] = {}
            for step, rank, _slug in combos:
                step_int = int(step)
                rank_int = int(rank)
                existing = rank_ranges.get(rank_int)
                if existing is None:
                    rank_ranges[rank_int] = (step_int, step_int)
                else:
                    lo, hi = existing
                    if step_int < lo:
                        lo = step_int
                    if step_int > hi:
                        hi = step_int
                    rank_ranges[rank_int] = (lo, hi)
            if not rank_ranges:
                continue
            slug_value = str(combos[0][2]) if combos else str(record.slug or "")
            for rank, (min_step, max_step) in rank_ranges.items():
                sql = f"""
                SELECT m.step, m.rank, ? AS slug, d.name, m.{column}
                FROM metrics AS m
                JOIN d_module AS d ON d.id = m.module_id
                WHERE m.rank = ? AND m.step BETWEEN ? AND ?
                  AND m.{column} IS NOT NULL
                ORDER BY d.name, m.step, m.rank
                """
                params: Tuple[Any, ...] = (slug_value, int(rank), int(min_step), int(max_step))
                jobs.append((sql, params))

        if not partition_jobs:
            return iter(())

        partition_results: List[List[Tuple[Any, ...]]] = []
        cpu_count = os.cpu_count() or 1
        run_in_parallel = len(partition_jobs) > 1 and cpu_count > 1
        if run_in_parallel:
            tasks = [(path, queries) for path, queries in partition_jobs.items()]
            max_workers = min(cpu_count, len(tasks))
            with ProcessPoolExecutor(max_workers=max_workers) as executor:
                partition_results = list(executor.map(_execute_partition_queries, tasks))
        else:
            for path, queries in partition_jobs.items():
                record = record_by_path[path]
                batches = [self._fetch(record, sql, params) for sql, params in queries]
                partition_results.append(_merge_sorted_batches(batches))

        iterables: List[Iterator[Tuple[int, int, str, str, float]]] = []
        for rows in partition_results:
            if not rows:
                continue
            normalized = tuple(
                (int(step), int(rank), str(slug), str(module), float(value))
                for step, rank, slug, module, value in rows
            )
            if not normalized:
                continue
            iterables.append(iter(normalized))
        if not iterables:
            return iter(())
        return heapq.merge(*iterables, key=_stat_row_sort_key)

    def load_trend_for_targets(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
        max_points: int,
        *,
        step_min: Optional[int] = None,
        step_max: Optional[int] = None,
    ) -> Iterable[Tuple[int, int, str, str, float]]:
        """
        Multi-resolution variant of load_stat_for_targets that reads from the
        pre-aggregated metrics_trend table when available.

        It only depends on step/rank distribution and does not apply any
        module-level filters; higher-level code is expected to perform
        hierarchy or keyword filtering on the returned module names.
        """
        if not stat_key or not targets or max_points <= 0:
            return self.load_stat_for_targets(stat_key, targets)
        stat_idx = _STAT_NAME_TO_IDX.get(stat_key)
        if stat_idx is None:
            return self.load_stat_for_targets(stat_key, targets)

        grouped: Dict[str, List[Tuple[int, int, str]]] = {}
        ready_records: Dict[str, Any] = {}
        for step, rank, slug in targets:
            record = self._record_for_step(int(step), slug)
            if record is None or record.status != "ready":
                continue
            grouped.setdefault(record.partition_id, []).append((int(step), int(rank), slug))
            ready_records[record.partition_id] = record

        if not grouped:
            return iter(())

        # Compute global step span to pick a level that roughly respects max_points.
        all_steps: List[int] = [int(step) for step, _rank, _slug in targets]
        constrained_min: Optional[int] = int(step_min) if step_min is not None else None
        constrained_max: Optional[int] = int(step_max) if step_max is not None else None
        global_min_step: Optional[int] = min(all_steps) if all_steps else constrained_min
        global_max_step: Optional[int] = max(all_steps) if all_steps else constrained_max
        if constrained_min is not None:
            global_min_step = constrained_min if global_min_step is None else max(global_min_step, constrained_min)
        if constrained_max is not None:
            global_max_step = constrained_max if global_max_step is None else min(global_max_step, constrained_max)
        if global_min_step is None or global_max_step is None:
            return iter(())
        if global_min_step == global_max_step:
            global_max_step = global_min_step + 1
        step_span = max(1, global_max_step - global_min_step)

        level = _select_downsample_level(step_span, max_points)

        partition_jobs: Dict[str, List[Tuple[str, Tuple[Any, ...]]]] = {}
        for partition_id, combos in grouped.items():
            record = ready_records[partition_id]
            record_path = Path(record.db_path).expanduser().resolve()
            path_key = str(record_path)
            jobs = partition_jobs.setdefault(path_key, [])

            ranks_set: Set[int] = set()
            for step, rank, _slug in combos:
                ranks_set.add(int(rank))
            if not ranks_set:
                continue

            ranks = sorted(ranks_set)
            placeholders = ",".join(["?"] * len(ranks))

            # Use per-partition step range to limit buckets.
            part_steps = [int(step) for step, _rank, _slug in combos]
            if not part_steps:
                continue
            part_min_step = min(part_steps)
            part_max_step = max(part_steps)
            if constrained_min is not None:
                part_min_step = max(part_min_step, constrained_min)
            if constrained_max is not None:
                part_max_step = min(part_max_step, constrained_max)
            if part_min_step > part_max_step:
                continue

            bucket_span = _DOWNSAMPLE_BASE_SPAN * (_DOWNSAMPLE_FACTOR ** level)
            if bucket_span <= 0:
                bucket_span = 1
            bucket_min = part_min_step // bucket_span
            bucket_max = part_max_step // bucket_span

            slug_value = str(combos[0][2]) if combos else str(record.slug or "")
            params: List[Any] = [bucket_span, slug_value]
            params.extend(ranks)
            params.extend(
                [
                    int(stat_idx),
                    int(level),
                    int(bucket_min),
                    int(bucket_max),
                ]
            )
            sql = f"""
            SELECT (t.bucket * ?) AS step,
                   si.rank,
                   ? AS slug,
                   d.name,
                   t.v_avg
            FROM metrics_trend AS t
            JOIN series_index AS si ON si.series_id = t.series_id
            JOIN d_module AS d ON d.id = si.module_id
            WHERE si.rank IN ({placeholders})
              AND si.stat_idx = ?
              AND t.level = ?
              AND t.bucket BETWEEN ? AND ?
            ORDER BY d.name, step, si.rank
            """
            jobs.append((sql, tuple(params)))

        if not partition_jobs:
            return self.load_stat_for_targets(stat_key, targets)

        # Run queries, potentially in parallel, using the same worker as the raw path.
        partition_results: List[List[Tuple[Any, ...]]] = []
        cpu_count = os.cpu_count() or 1
        run_in_parallel = len(partition_jobs) > 1 and cpu_count > 1
        if run_in_parallel:
            tasks = [(path, queries) for path, queries in partition_jobs.items()]
            max_workers = min(cpu_count, len(tasks))
            with ProcessPoolExecutor(max_workers=max_workers) as executor:
                partition_results = list(executor.map(_execute_partition_queries, tasks))
        else:
            for path, queries in partition_jobs.items():
                # Reuse the generic helper for consistency.
                partition_results.append(_execute_partition_queries((path, queries)))

        iterables: List[Iterator[Tuple[int, int, str, str, float]]] = []
        for rows in partition_results:
            if not rows:
                continue
            normalized = tuple(
                (int(step), int(rank), str(slug), str(module), float(value))
                for step, rank, slug, module, value in rows
            )
            if not normalized:
                continue
            iterables.append(iter(normalized))
        if not iterables:
            return iter(())
        return heapq.merge(*iterables, key=_stat_row_sort_key)

    def load_event_rows_for_targets(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
        *,
        step_min: Optional[int] = None,
        step_max: Optional[int] = None,
    ) -> Iterable[Tuple[int, int, str, str, float]]:
        if not stat_key or not targets:
            return iter(())
        stat_idx = _STAT_NAME_TO_IDX.get(stat_key)
        if stat_idx is None:
            return iter(())

        grouped: Dict[str, List[Tuple[int, int, str]]] = {}
        ready_records: Dict[str, Any] = {}
        for step, rank, slug in targets:
            record = self._record_for_step(int(step), slug)
            if record is None or record.status != "ready":
                continue
            grouped.setdefault(record.partition_id, []).append((int(step), int(rank), slug))
            ready_records[record.partition_id] = record

        if not grouped:
            return iter(())

        partition_jobs: Dict[str, List[Tuple[str, Tuple[Any, ...]]]] = {}
        for partition_id, combos in grouped.items():
            record = ready_records[partition_id]
            record_path = Path(record.db_path).expanduser().resolve()
            path_key = str(record_path)
            jobs = partition_jobs.setdefault(path_key, [])

            rank_ranges: Dict[int, Tuple[int, int]] = {}
            for step, rank, _slug in combos:
                step_int = int(step)
                rank_int = int(rank)
                existing = rank_ranges.get(rank_int)
                if existing is None:
                    rank_ranges[rank_int] = (step_int, step_int)
                else:
                    lo, hi = existing
                    if step_int < lo:
                        lo = step_int
                    if step_int > hi:
                        hi = step_int
                    rank_ranges[rank_int] = (lo, hi)
            if not rank_ranges:
                continue
            slug_value = str(combos[0][2]) if combos else str(record.slug or "")
            for rank, (min_step, max_step) in rank_ranges.items():
                if step_min is not None:
                    min_step = max(min_step, step_min)
                if step_max is not None:
                    max_step = min(max_step, step_max)
                if min_step > max_step:
                    continue
                sql = f"""
                SELECT m.step, m.rank, ? AS slug, d.name, m.flag
                FROM metrics_events AS m
                JOIN d_module AS d ON d.id = m.module_id
                WHERE m.rank = ? AND m.step BETWEEN ? AND ?
                  AND m.stat_idx = ?
                ORDER BY d.name, m.step, m.rank
                """
                params: Tuple[Any, ...] = (slug_value, int(rank), int(min_step), int(max_step), int(stat_idx))
                jobs.append((sql, params))

        if not partition_jobs:
            return iter(())

        partition_results: List[List[Tuple[Any, ...]]] = []
        cpu_count = os.cpu_count() or 1
        run_in_parallel = len(partition_jobs) > 1 and cpu_count > 1
        if run_in_parallel:
            tasks = [(path, queries) for path, queries in partition_jobs.items()]
            max_workers = min(cpu_count, len(tasks))
            with ProcessPoolExecutor(max_workers=max_workers) as executor:
                partition_results = list(executor.map(_execute_partition_queries, tasks))
        else:
            for path, queries in partition_jobs.items():
                partition_results.append(_execute_partition_queries((path, queries)))

        def _flag_value(flag: str) -> float:
            if flag == "nan":
                return float("nan")
            if flag == "-inf":
                return float("-inf")
            return float("inf")

        iterables: List[Iterator[Tuple[int, int, str, str, float]]] = []
        for rows in partition_results:
            if not rows:
                continue
            normalized = tuple(
                (int(step), int(rank), str(slug), str(module), _flag_value(str(flag)))
                for step, rank, slug, module, flag in rows
            )
            if not normalized:
                continue
            iterables.append(iter(normalized))
        if not iterables:
            return iter(())
        return heapq.merge(*iterables, key=_stat_row_sort_key)


TrendRow = Tuple[int, int, str, str, float]


class TrendRepository(ABC):
    """
    Logical interface that surfaces trend-ready point rows independent of the
    underlying storage technology.
    """

    @abstractmethod
    def fetch_trend_rows(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
        *,
        viewport_min: Optional[int],
        viewport_max: Optional[int],
        max_points: int,
        prefer_downsampled: bool,
    ) -> Iterable[TrendRow]:
        """
        Return raw (step, rank, slug, module, value) tuples for the requested
        stat/rank/step combinations, optionally leveraging pre-aggregated
        downsampled series data.
        """


class SQLiteTrendRepository(TrendRepository):
    """
    Default repository backed by the partitioned SQLite shards produced by the
    ingest pipeline.
    """

    def __init__(self, metric_view: PartitionedMetricView):
        self._metric_view = metric_view

    def fetch_trend_rows(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
        *,
        viewport_min: Optional[int],
        viewport_max: Optional[int],
        max_points: int,
        prefer_downsampled: bool,
    ) -> Iterable[TrendRow]:
        if not stat_key or not targets:
            return iter(())
        if prefer_downsampled and max_points > 0:
            try:
                base_rows = self._metric_view.load_trend_for_targets(
                    stat_key,
                    targets,
                    max_points=max_points,
                    step_min=viewport_min,
                    step_max=viewport_max,
                )
            except Exception:
                base_rows = self._metric_view.load_stat_for_targets(stat_key, targets)
        else:
            base_rows = self._metric_view.load_stat_for_targets(stat_key, targets)
        event_rows = self._metric_view.load_event_rows_for_targets(
            stat_key,
            targets,
            step_min=viewport_min,
            step_max=viewport_max,
        )
        return heapq.merge(base_rows, event_rows, key=_stat_row_sort_key)


class DuckDBManager:
    """
    Maintains the DuckDB-backed TSDB file and handles rebuilds from SQLite partitions.
    """

    def __init__(self, path: Path):
        if duckdb is None:
            raise RuntimeError("duckdb package is not installed; run `pip install duckdb`.")
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_synced_snapshot: int = -1
        self._supports_constraints: bool = True
        self._ensure_schema()

    def connect(self):
        return duckdb.connect(str(self.path))

    def _ensure_schema(self) -> None:
        con = self.connect()
        try:
            try:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS series(
                        series_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                        run TEXT NOT NULL,
                        module TEXT NOT NULL,
                        rank INTEGER NOT NULL,
                        stat TEXT NOT NULL,
                        UNIQUE(run, module, rank, stat)
                    );
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS series_points_ds(
                        series_id BIGINT NOT NULL,
                        level INTEGER NOT NULL,
                        bucket_span INTEGER NOT NULL,
                        bucket BIGINT NOT NULL,
                        step_min BIGINT NOT NULL,
                        step_max BIGINT NOT NULL,
                        v_min DOUBLE NOT NULL,
                        v_max DOUBLE NOT NULL,
                        v_avg DOUBLE NOT NULL,
                        count BIGINT NOT NULL,
                        PRIMARY KEY(series_id, level, bucket)
                    );
                    """
                )
            except Exception as exc:
                # Certain DuckDB builds disable primary key / identity constraints.
                logger.warning("DuckDB schema constraints unavailable; using compatibility DDL (%s)", exc)
                self._supports_constraints = False
                self._create_schema_compat(con)
            else:
                self._supports_constraints = True
            con.execute("CREATE INDEX IF NOT EXISTS idx_series_run_stat ON series(run, stat);")
            con.execute("CREATE INDEX IF NOT EXISTS idx_series_points_level ON series_points_ds(level, bucket);")
            if self._supports_constraints:
                try:
                    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_series_unique ON series(run, module, rank, stat);")
                except Exception as exc:  # pragma: no cover - optional
                    logger.warning("DuckDB unique index skipped: %s", exc)
            cols = {row[1] for row in con.execute("PRAGMA table_info('series_points_ds');").fetchall()}
            if "bucket_span" not in cols:
                con.execute("ALTER TABLE series_points_ds ADD COLUMN bucket_span INTEGER DEFAULT 1;")
                con.execute("UPDATE series_points_ds SET bucket_span=1 WHERE bucket_span IS NULL;")
        finally:
            con.close()

    def _create_schema_compat(self, con: Any) -> None:
        # Fallback DDL without primary key / identity constraints for older/limited builds.
        con.execute("CREATE SEQUENCE IF NOT EXISTS series_seq;")
        con.execute(
            """
            CREATE TABLE series(
                series_id BIGINT DEFAULT nextval('series_seq'),
                run TEXT NOT NULL,
                module TEXT NOT NULL,
                rank INTEGER NOT NULL,
                stat TEXT NOT NULL
            );
            """
        )
        con.execute(
            """
            CREATE TABLE series_points_ds(
                series_id BIGINT NOT NULL,
                level INTEGER NOT NULL,
                bucket_span INTEGER NOT NULL,
                bucket BIGINT NOT NULL,
                step_min BIGINT NOT NULL,
                step_max BIGINT NOT NULL,
                v_min DOUBLE NOT NULL,
                v_max DOUBLE NOT NULL,
                v_avg DOUBLE NOT NULL,
                count BIGINT NOT NULL
            );
            """
        )

    def invalidate(self) -> None:
        with self._lock:
            self._last_synced_snapshot = -1

    def rebuild_from_partitions(
        self,
        records: Iterable[PartitionRecord],
        *,
        snapshot_version: int,
    ) -> bool:
        with self._lock:
            if self._last_synced_snapshot == snapshot_version:
                return False
            self._rebuild(records)
            self._last_synced_snapshot = snapshot_version
            return True

    def _rebuild(self, records: Iterable[PartitionRecord]) -> None:
        con = self.connect()
        try:
            con.execute("BEGIN TRANSACTION;")
            con.execute("DELETE FROM series_points_ds;")
            con.execute("DELETE FROM series;")
            series_key_cache: Dict[Tuple[str, str, int, str], int] = {}
            for record in records:
                if record.status != "ready":
                    continue
                db_path = Path(record.db_path).expanduser()
                if not db_path.exists():
                    continue
                try:
                    self._import_partition(con, record, db_path, series_key_cache)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("DuckDB import skipped for %s (%s)", db_path, exc)
            con.execute("COMMIT;")
        finally:
            con.close()

    def _import_partition(
        self,
        con: Any,
        record: PartitionRecord,
        db_path: Path,
        series_key_cache: Dict[Tuple[str, str, int, str], int],
    ) -> None:
        sqlite_conn = sqlite3.connect(str(db_path))
        sqlite_conn.row_factory = sqlite3.Row
        try:
            modules = {
                int(row["id"]): str(row["name"])
                for row in sqlite_conn.execute("SELECT id, name FROM d_module")
            }
            stat_rows = sqlite_conn.execute("SELECT name, idx FROM d_stat").fetchall()
            stats_by_idx = {int(row["idx"]): str(row["name"]) for row in stat_rows}
            try:
                series_rows = sqlite_conn.execute(
                    "SELECT series_id, module_id, rank, stat_idx FROM series_index"
                ).fetchall()
            except sqlite3.OperationalError:
                return
            if not series_rows:
                return
            run_label = str(record.slug or "default")
            local_to_global: Dict[int, int] = {}
            for row in series_rows:
                module_name = modules.get(int(row["module_id"]))
                stat_name = stats_by_idx.get(int(row["stat_idx"]))
                if module_name is None or stat_name is None:
                    continue
                key = (run_label, module_name, int(row["rank"]), stat_name)
                global_id = series_key_cache.get(key)
                if global_id is None:
                    params = (run_label, module_name, int(row["rank"]), stat_name)
                    inserted = None
                    if self._supports_constraints:
                        try:
                            inserted = con.execute(
                                """
                                INSERT INTO series(run, module, rank, stat)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(run, module, rank, stat) DO NOTHING
                                RETURNING series_id
                                """,
                                params,
                            ).fetchone()
                        except Exception:
                            inserted = None
                    if inserted is None:
                        existing = con.execute(
                            "SELECT series_id FROM series WHERE run=? AND module=? AND rank=? AND stat=?",
                            params,
                        ).fetchone()
                        if existing:
                            inserted = (int(existing[0]),)
                        else:
                            inserted = con.execute(
                                """
                                INSERT INTO series(series_id, run, module, rank, stat)
                                VALUES (nextval('series_seq'), ?, ?, ?, ?)
                                RETURNING series_id
                                """,
                                params,
                            ).fetchone()
                    if inserted:
                        global_id = int(inserted[0])
                    else:
                        fetched = con.execute(
                            "SELECT series_id FROM series WHERE run=? AND module=? AND rank=? AND stat=?",
                            params,
                        ).fetchone()
                        if not fetched:
                            continue
                        global_id = int(fetched[0])
                    series_key_cache[key] = global_id
                local_to_global[int(row["series_id"])] = global_id
            trend_rows = sqlite_conn.execute(
                """
                SELECT series_id, level, bucket, step_min, step_max, v_min, v_max, v_avg, count
                FROM metrics_trend
                ORDER BY series_id, level, bucket
                """
            ).fetchall()
            payload: List[Tuple[int, int, int, int, int, int, float, float, float, int]] = []
            for row in trend_rows:
                global_id = local_to_global.get(int(row["series_id"]))
                if global_id is None:
                    continue
                bucket_span = _DOWNSAMPLE_BASE_SPAN * (_DOWNSAMPLE_FACTOR ** int(row["level"]))
                payload.append(
                    (
                        global_id,
                        int(row["level"]),
                        int(bucket_span),
                        int(row["bucket"]),
                        int(row["step_min"]),
                        int(row["step_max"]),
                        float(row["v_min"]),
                        float(row["v_max"]),
                        float(row["v_avg"]),
                        int(row["count"]),
                    )
                )
            if payload:
                payload.sort(key=lambda item: (item[0], item[1], item[3]))
                con.executemany(
                    """
                    INSERT INTO series_points_ds(
                        series_id,
                        level,
                        bucket_span,
                        bucket,
                        step_min,
                        step_max,
                        v_min,
                        v_max,
                        v_avg,
                        count
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
        finally:
            sqlite_conn.close()


class DuckDBTrendRepository(TrendRepository):
    """
    Trend repository backed by the DuckDB mini-TSDB.
    """

    def __init__(self, manager: DuckDBManager):
        self._manager = manager

    def fetch_trend_rows(
        self,
        stat_key: str,
        targets: Sequence[Tuple[int, int, str]],
        *,
        viewport_min: Optional[int],
        viewport_max: Optional[int],
        max_points: int,
        prefer_downsampled: bool,
    ) -> Iterable[TrendRow]:
        if not stat_key or not targets:
            return iter(())
        slug_set = {slug for _, _, slug in targets if slug}
        run_label = slug_set.pop() if slug_set else "default"
        ranks = sorted({int(rank) for _, rank, _ in targets})
        if not ranks:
            return iter(())
        if viewport_min is None or viewport_max is None:
            steps = [int(step) for step, _rank, _slug in targets]
            if steps:
                if viewport_min is None:
                    viewport_min = min(steps)
                if viewport_max is None:
                    viewport_max = max(steps)
        if viewport_min is None:
            viewport_min = 0
        if viewport_max is None:
            viewport_max = viewport_min
        step_span = max(1, viewport_max - viewport_min)
        level = 0 if not prefer_downsampled else _select_downsample_level(step_span, max(max_points, 1))
        bucket_span = max(1, _DOWNSAMPLE_BASE_SPAN * (_DOWNSAMPLE_FACTOR ** level))
        bucket_min = viewport_min // bucket_span
        bucket_max = max(bucket_min, viewport_max // bucket_span)
        con = self._manager.connect()
        try:
            rank_placeholders = ",".join(["?"] * len(ranks))
            series_rows = con.execute(
                f"""
                SELECT series_id, module, rank
                FROM series
                WHERE run = ? AND stat = ? AND rank IN ({rank_placeholders})
                ORDER BY module, rank
                """,
                [run_label, stat_key, *ranks],
            ).fetchall()
            if not series_rows:
                return iter(())
            id_to_meta = {int(row[0]): (str(row[1]), int(row[2])) for row in series_rows}
            series_ids = list(id_to_meta.keys())
            id_placeholders = ",".join(["?"] * len(series_ids))
            rows = con.execute(
                f"""
                SELECT series_id, bucket_span, bucket, step_min, step_max, v_avg
                FROM series_points_ds
                WHERE series_id IN ({id_placeholders})
                  AND level = ?
                  AND bucket BETWEEN ? AND ?
                ORDER BY series_id, bucket
                """,
                [*series_ids, int(level), int(bucket_min), int(bucket_max)],
            ).fetchall()
        finally:
            con.close()
        slug_value = run_label
        trend_rows: List[TrendRow] = []
        for series_id, bucket_span_row, step_bucket, step_min, _step_max, value in rows:
            meta = id_to_meta.get(int(series_id))
            if meta is None:
                continue
            module, rank = meta
            step_value = int(step_min)
            if bucket_span_row:
                try:
                    step_value = int(step_bucket) * int(bucket_span_row)
                except Exception:
                    step_value = int(step_min)
            trend_rows.append((step_value, int(rank), slug_value, module, float(value)))
        return iter(trend_rows)


T = TypeVar("T")


class DashboardService:
    """Single-purpose façade used by the simplified dashboard."""

    def __init__(self, config: DashboardConfig):
        self.config = config
        self._index = IndexStore(
            config.root_dir,
            path_template=config.path_template,
            files=config.files,
        )
        self._module_cache: Dict[Tuple[int, int, str], CachedModules] = {}
        self._stats_cache: Optional[List[str]] = None
        self._module_names_cache: Optional[List[str]] = None
        self._trend_cache: OrderedDict[
            Tuple[Any, ...],
            Tuple[Tuple[TrendSeries, ...], Dict[str, Any]],
        ] = OrderedDict()
        self._trend_cache_capacity = 16
        self._hierarchy_builder = HierarchyBuilder(separator=config.separator)
        self._hierarchy_cache: Dict[Tuple[int, str, Tuple[int, ...]], HierarchyIndex] = {}
        self._hierarchy_union_cache: Dict[Tuple[int, str], HierarchyIndex] = {}
        self._ingest_settings = self._build_ingest_settings(config)
        self._ingest_pipeline = PartitionedIngestPipeline(self._index, self._ingest_settings)
        self._metric_view = PartitionedMetricView(self._ingest_settings, self._ingest_pipeline)
        self._duckdb_manager = self._build_duckdb_manager(config)
        self._trend_repo: TrendRepository = self._init_trend_repository()
        self._last_ingest: Optional[PartitionIngestResult] = None
        ui_meta = dict(config.metadata.get("ui") or {})
        requested_points = self._positive_int(ui_meta.get("trend_max_points"), _DEFAULT_TREND_MAX_POINTS)
        self._max_trend_points = min(requested_points, _DEFAULT_TREND_MAX_POINTS)
        self._max_trend_modules = self._positive_int(ui_meta.get("trend_max_modules"), _DEFAULT_TREND_MAX_MODULES)
        self._trend_step_limit = self._step_limit(ui_meta.get("trend_step_limit"), _DEFAULT_TREND_STEP_LIMIT)

    # ------------------------------------------------------------------
    # indexing helpers

    def refresh(self, *, force_full: bool = False) -> List[Tuple[int, int, str]]:
        changed = self._index.refresh()
        self._last_ingest = self._ingest_pipeline.refresh(force_full=force_full, changed=changed)
        self._sync_duckdb_storage()
        self._reset_caches(changed)
        return changed

    def sync_after_external_refresh(self, changed: Sequence[Tuple[int, int, str]] | None = None):
        """Reset caches when the underlying index refreshes elsewhere."""
        if changed:
            self._last_ingest = self._ingest_pipeline.refresh(changed=changed)
        self._sync_duckdb_storage()
        self._reset_caches(changed)

    def list_steps(self) -> List[int]:
        return self._index.list_steps()

    def list_ranks(self, step: int) -> List[int]:
        return self._index.list_ranks(step)

    def list_slugs(self, step: int, rank: int) -> List[str]:
        return self._index.list_slugs(step, rank)

    # ------------------------------------------------------------------
    # public queries

    def available_stats(self) -> List[str]:
        if self._stats_cache is not None:
            return list(self._stats_cache)

        if self._metric_view.has_ready_partitions():
            stats = self._metric_view.distinct_stats()
            self._stats_cache = stats
            return list(stats)

        stats: set[str] = set()
        for step in self.list_steps():
            for rank in self.list_ranks(step):
                payload = self._load_modules(step, rank, slug=None)
                for features in payload.values():
                    stats.update(features.keys())
        ordered = sorted(stats)
        self._stats_cache = ordered
        return ordered

    def module_trend(
        self,
        stat_key: str,
        *,
        min_step: int | None = None,
        max_step: int | None = None,
        viewport_min_step: int | None = None,
        viewport_max_step: int | None = None,
        pixel_width: int | None = None,
        points_limit: int | None = None,
        slug: str | None = None,
        hierarchy_path: str | None = None,
        hierarchy_scope: str | None = None,
        ranks: Sequence[int] | None = None,
        module_query: str | None = None,
        sample: bool = True,
        limit: int | None = None,
        offset: int = 0,
    ) -> Tuple[List[TrendSeries], Dict[str, Any]]:
        if not stat_key:
            _, empty_meta = self._sample_three_segments(tuple(), enable=False)
            return (
                [],
                self._trend_meta(
                    empty_meta,
                    module_meta={"total_modules": 0, "returned_modules": 0},
                    points_limit=self._max_trend_points,
                ),
            )
        steps = self.list_steps()
        step_filter_min = min_step if min_step is not None else viewport_min_step
        step_filter_max = max_step if max_step is not None else viewport_max_step
        step_window_meta: Optional[Dict[str, Any]] = None
        explicit_step_range = step_filter_min is not None or step_filter_max is not None
        if explicit_step_range:
            steps = [
                step
                for step in steps
                if (step_filter_min is None or step >= step_filter_min)
                and (step_filter_max is None or step <= step_filter_max)
            ]
            if not steps:
                _, empty_meta = self._sample_three_segments(tuple(), enable=False)
                return (
                    [],
                    self._trend_meta(
                        empty_meta,
                        module_meta={"total_modules": 0, "returned_modules": 0},
                        points_limit=self._max_trend_points,
                    ),
                )
        else:
            step_limit = self._trend_step_limit
            total_steps = len(steps)
            if step_limit > 0 and total_steps > step_limit:
                steps = steps[-step_limit:]
                step_window_meta = {
                    "limit": step_limit,
                    "total_available": total_steps,
                    "returned_steps": len(steps),
                }

        viewport_min = viewport_min_step if viewport_min_step is not None else step_filter_min
        viewport_max = viewport_max_step if viewport_max_step is not None else step_filter_max
        if viewport_min is not None and viewport_max is not None and viewport_min > viewport_max:
            viewport_min, viewport_max = viewport_max, viewport_min
        if steps:
            steps_min = steps[0]
            steps_max = steps[-1]
            if viewport_min is None:
                viewport_min = steps_min
            else:
                viewport_min = max(steps_min, min(viewport_min, steps_max))
            if viewport_max is None:
                viewport_max = steps_max
            else:
                viewport_max = min(steps_max, max(viewport_max, steps_min))
            if viewport_min > viewport_max:
                viewport_min = steps_min
                viewport_max = steps_max
        else:
            viewport_min = None
            viewport_max = None

        points_budget = self._resolve_points_budget(
            pixel_width=pixel_width,
            requested_points=points_limit,
        )

        scope = self._normalize_scope(hierarchy_scope)
        normalized_path = self._canonical_path(hierarchy_path)
        rank_filter = self._normalize_ranks(ranks)
        keywords = self._normalize_keywords(module_query)

        allowed_modules_per_step: Optional[Dict[int, Set[str]]] = None
        if normalized_path is not None:
            allowed_modules_per_step = {}
            for step in steps:
                index = self._get_hierarchy_index(step, slug, rank_filter)
                allowed_modules_per_step[step] = index.modules_for(normalized_path, scope=scope)

        targets: List[Tuple[int, int, str]] = []
        for step in steps:
            ranks_for_step = self._filter_step_ranks(step, rank_filter)
            if not ranks_for_step:
                continue
            if allowed_modules_per_step is not None:
                allowed_modules = allowed_modules_per_step.get(step, set())
                if not allowed_modules:
                    continue
            for rank in ranks_for_step:
                selected_slug = self._select_slug(
                    step,
                    rank,
                    slug,
                    allow_fallback=slug is None,
                )
                if selected_slug is None:
                    continue
                targets.append((step, rank, selected_slug))

        cacheable = (
            not targets
            or (
                normalized_path is None
                and keywords is None
                and rank_filter is None
                and allowed_modules_per_step is None
                and limit in (None, 0)
                and offset == 0
                and sample
            )
        )
        cache_key: Optional[Tuple[Any, ...]] = None
        cached_result: Optional[Tuple[List[TrendSeries], Dict[str, Any]]] = None
        if cacheable:
            cache_key = self._make_trend_cache_key(
                stat_key=stat_key,
                slug=slug,
                steps_signature=(steps[0] if steps else None, steps[-1] if steps else None, len(steps)),
                viewport_min=viewport_min,
                viewport_max=viewport_max,
                pixel_width=pixel_width,
                points_budget=points_budget,
            )
            cached_result = self._trend_cache_get(cache_key)
            if cached_result:
                return cached_result

        stat_rows = self._trend_repo.fetch_trend_rows(
            stat_key,
            targets,
            viewport_min=viewport_min,
            viewport_max=viewport_max,
            max_points=points_budget,
            prefer_downsampled=allowed_modules_per_step is None,
        )
        series_values, module_meta = self._build_trend_series(
            stat_rows,
            allowed_modules_per_step=allowed_modules_per_step,
            keywords=keywords,
            point_limit=points_budget,
        )
        if not series_values and targets:
            logger.warning(
                "Trend empty after filtering for stat=%s slug=%s steps=%s-%s targets=%d",
                stat_key,
                slug,
                steps[0] if steps else None,
                steps[-1] if steps else None,
                len(targets),
            )
        viewport_meta = (
            {
                "min_step": viewport_min,
                "max_step": viewport_max,
                "pixel_width": pixel_width,
                "points_budget": points_budget,
            }
            if viewport_min is not None or viewport_max is not None
            else None
        )
        use_window = (limit is not None and limit > 0) or offset > 0
        sampling_enabled = sample and not use_window
        if use_window:
            windowed, window_meta = self._apply_window(series_values, offset=offset, limit=limit)
            sampling_meta = {
                "total_items": window_meta["total"],
                "returned_items": window_meta["returned"],
                "sampling_applied": False,
                "segment_size": window_meta["limit"],
                "segments": {
                    "head": [window_meta["offset"], window_meta["offset"] + window_meta["returned"]],
                    "middle": None,
                    "tail": None,
                },
            }
            meta = self._trend_meta(
                sampling_meta,
                module_meta=module_meta,
                step_window=step_window_meta,
                viewport=viewport_meta,
                points_limit=points_budget,
            )
            meta.update(
                {
                    "offset": window_meta["offset"],
                    "limit": window_meta["limit"],
                    "has_more": window_meta["has_more"],
                    "next_offset": window_meta["next_offset"],
                }
            )
            return windowed, meta
        sampled, sampling_meta = self._sample_three_segments(series_values, enable=sampling_enabled)
        meta = self._trend_meta(
            sampling_meta,
            module_meta=module_meta,
            step_window=step_window_meta,
            viewport=viewport_meta,
            points_limit=points_budget,
        )
        total_series = meta.get("total_series") or len(series_values)
        returned_series = meta.get("returned_series") or len(sampled)
        meta["has_more"] = returned_series < total_series
        meta["offset"] = 0
        meta["limit"] = sampling_meta.get("segment_size")
        if not sampling_enabled:
            meta["limit"] = returned_series
        meta["next_offset"] = returned_series if meta["has_more"] else None
        result = (sampled, meta)
        if cache_key and cached_result is None and sampled:
            self._trend_cache_put(cache_key, result)
        return result

    def heatmap(
        self,
        step: int,
        stat_key: str,
        *,
        slug: str | None = None,
        hierarchy_path: str | None = None,
        hierarchy_scope: str | None = None,
        ranks: Sequence[int] | None = None,
        module_query: str | None = None,
        sample: bool = True,
        limit: int | None = None,
        offset: int = 0,
    ) -> Tuple[List[int], List[HeatmapRow], Dict[str, Any]]:
        if not stat_key:
            _, empty_meta = self._sample_three_segments(tuple(), enable=False)
            return ([], [], self._heatmap_meta(empty_meta))
        rank_filter = self._normalize_ranks(ranks)
        ranks_for_step = self._filter_step_ranks(step, rank_filter)
        if not ranks_for_step:
            _, empty_meta = self._sample_three_segments(tuple(), enable=False)
            return ([], [], self._heatmap_meta(empty_meta))

        scope = self._normalize_scope(hierarchy_scope)
        normalized_path = self._canonical_path(hierarchy_path)
        keywords = self._normalize_keywords(module_query)

        allowed_modules: Optional[Set[str]] = None
        if normalized_path is not None:
            index = self._get_hierarchy_index(step, slug, rank_filter)
            allowed_modules = index.modules_for(normalized_path, scope=scope)
            if not allowed_modules:
                _, empty_meta = self._sample_three_segments(tuple(), enable=False)
                return (ranks_for_step, [], self._heatmap_meta(empty_meta))

        targets: List[Tuple[int, int, str]] = []
        for rank in ranks_for_step:
            selected_slug = self._select_slug(
                step,
                rank,
                slug,
                allow_fallback=slug is None,
            )
            if selected_slug is None:
                continue
            targets.append((step, rank, selected_slug))
        stat_rows = self._metric_view.load_stat_for_targets(stat_key, targets)
        rows: List[HeatmapRow] = []
        keyword_cache: Dict[str, bool] = {}
        current_module: Optional[str] = None
        current_values: Dict[int, float] = {}
        for row_step, row_rank, _slug, module, value in stat_rows:
            if row_step != step:
                continue
            if allowed_modules is not None and module not in allowed_modules:
                continue
            if keywords:
                matched = keyword_cache.get(module)
                if matched is None:
                    lowered = module.lower()
                    matched = all(token in lowered for token in keywords)
                    keyword_cache[module] = matched
                if not matched:
                    continue
            if current_module != module:
                if current_module is not None:
                    rows.append(
                        HeatmapRow(
                            module=current_module,
                            values=[current_values.get(rank) for rank in ranks_for_step],
                        )
                    )
                current_module = module
                current_values = {}
            current_values[row_rank] = float(value)
        if current_module is not None:
            rows.append(
                HeatmapRow(
                    module=current_module,
                    values=[current_values.get(rank) for rank in ranks_for_step],
                )
            )
        use_window = (limit is not None and limit > 0) or offset > 0
        sampling_enabled = sample and not use_window
        if use_window:
            windowed, window_meta = self._apply_window(rows, offset=offset, limit=limit)
            sampling_meta = {
                "total_items": window_meta["total"],
                "returned_items": window_meta["returned"],
                "sampling_applied": False,
                "segment_size": window_meta["limit"],
                "segments": {
                    "head": [window_meta["offset"], window_meta["offset"] + window_meta["returned"]],
                    "middle": None,
                    "tail": None,
                },
            }
            meta = self._heatmap_meta(sampling_meta)
            meta.update(
                {
                    "offset": window_meta["offset"],
                    "limit": window_meta["limit"],
                    "has_more": window_meta["has_more"],
                    "next_offset": window_meta["next_offset"],
                }
            )
            return (ranks_for_step, windowed, meta)
        sampled_rows, sampling_meta = self._sample_three_segments(rows, enable=sampling_enabled)
        meta = self._heatmap_meta(sampling_meta)
        total_rows = meta.get("total_rows") or len(rows)
        returned_rows = meta.get("returned_rows") or len(sampled_rows)
        meta["has_more"] = returned_rows < total_rows
        meta["offset"] = 0
        meta["limit"] = sampling_meta.get("segment_size")
        if not sampling_enabled:
            meta["limit"] = returned_rows
        meta["next_offset"] = returned_rows if meta["has_more"] else None
        return (ranks_for_step, sampled_rows, meta)

    def collect_modules(self) -> List[str]:
        if self._module_names_cache is not None:
            return list(self._module_names_cache)
        if self._metric_view.has_ready_partitions():
            modules = self._metric_view.distinct_modules()
            self._module_names_cache = modules
            return list(modules)
        names: set[str] = set()
        for step in self.list_steps():
            for rank in self.list_ranks(step):
                modules = self._load_modules(step, rank, slug=None)
                names.update(modules.keys())
        ordered = sorted(names)
        self._module_names_cache = ordered
        return ordered

    def collect_slugs(self) -> List[str]:
        slugs: set[str] = set()
        for step in self.list_steps():
            for rank in self.list_ranks(step):
                slugs.update(self.list_slugs(step, rank))
        return sorted(slugs)

    def ingest_state(self) -> Dict[str, Any]:
        manifest = self._metric_view.ready_state()
        last = self._last_ingest
        summary = None
        if last:
            summary = {
                "snapshot_version": last.snapshot_version,
                "changed_partitions": last.changed_partitions,
                "files_processed": last.files_processed,
                "rows_written": last.rows_written,
            }
        return {"manifest": manifest, "last_run": summary}

    # ------------------------------------------------------------------
    # hierarchy methods

    def get_hierarchy_children(
        self,
        step: int,
        parent_path: str | None = None,
        slug: str | None = None,
        ranks: Sequence[int] | None = None,
    ) -> List[HierNode]:
        rank_filter = self._normalize_ranks(ranks)
        index = self._get_hierarchy_index(step, slug, rank_filter)
        canonical_parent = self._canonical_path(parent_path)
        return index.children(canonical_parent)

    def get_hierarchy_root(
        self,
        step: int,
        slug: str | None = None,
        ranks: Sequence[int] | None = None,
    ) -> List[HierNode]:
        return self.get_hierarchy_children(step, None, slug, ranks)

    def build_hierarchy_tree(
        self,
        step: int,
        slug: str | None = None,
        ranks: Sequence[int] | None = None,
    ) -> Dict[str, Any]:
        rank_filter = self._normalize_ranks(ranks)
        index = self._get_hierarchy_index(step, slug, rank_filter)
        nodes = [
            {
                "name": node.name,
                "path": node.path,
                "depth": node.depth,
                "has_children": node.has_children,
                "is_leaf": node.is_leaf,
                "leaf_count": node.leaf_count,
            }
            for node in index.children(None)
        ]
        return {
            "step": step,
            "slug": slug,
            "nodes": nodes,
        }


    def _get_hierarchy_index(
        self,
        step: int,
        slug: str | None,
        rank_filter: Optional[Set[int]],
    ) -> HierarchyIndex:
        ranks_for_step = self._filter_step_ranks(step, rank_filter)
        if not ranks_for_step:
            return self._hierarchy_builder.build([])
        union_key = (step, slug if slug is not None else _AUTO_SLUG_SENTINEL)
        union_index = self._hierarchy_union_cache.get(union_key)
        if union_index is None:
            modules = self._gather_step_modules(step, slug, ranks_for_step)
            union_index = self._hierarchy_builder.build(modules)
            self._hierarchy_union_cache[union_key] = union_index
        rank_key = tuple(ranks_for_step)
        cache_key = self._hierarchy_cache_key(step, slug, rank_key)
        cached = self._hierarchy_cache.get(cache_key)
        if cached is not None:
            return cached
        self._hierarchy_cache[cache_key] = union_index
        return union_index

    def _gather_step_modules(self, step: int, slug: str | None, ranks: Sequence[int]) -> Set[str]:
        modules: Set[str] = set()
        if not ranks:
            return modules
        rank_slug_pairs: List[Tuple[int, str]] = []
        for rank in ranks:
            selected_slug = self._select_slug(step, rank, slug, allow_fallback=slug is None)
            if selected_slug is None:
                continue
            rank_slug_pairs.append((rank, selected_slug))
        if not rank_slug_pairs:
            return modules
        try:
            by_rank = self._metric_view.load_module_names_for_step(step, rank_slug_pairs)
        except FileNotFoundError:
            return modules
        for names in by_rank.values():
            modules.update(names)
        return modules

    @staticmethod
    def _hierarchy_cache_key(
        step: int,
        slug: str | None,
        ranks: Tuple[int, ...],
    ) -> Tuple[int, str, Tuple[int, ...]]:
        slug_key = slug if slug is not None else _AUTO_SLUG_SENTINEL
        return (step, slug_key, ranks)

    @staticmethod
    def _canonical_path(path: Optional[str]) -> Optional[str]:
        if path is None:
            return None
        normalized = path.strip()
        return normalized or None

    @staticmethod
    def _normalize_scope(scope: Optional[str]) -> str:
        if not scope:
            return _DEFAULT_SCOPE
        lowered = scope.lower().strip()
        if lowered not in _VALID_SCOPE:
            return _DEFAULT_SCOPE
        return lowered

    @staticmethod
    def _normalize_ranks(ranks: Sequence[int] | None) -> Optional[Set[int]]:
        if not ranks:
            return None
        normalized: Set[int] = set()
        for value in ranks:
            try:
                normalized.add(int(value))
            except (TypeError, ValueError):
                continue
        return normalized or None

    @staticmethod
    def _normalize_keywords(query: Optional[str]) -> Optional[List[str]]:
        if not query:
            return None
        tokens = [token.strip().lower() for token in query.split() if token.strip()]
        return tokens or None

    def _filter_step_ranks(self, step: int, rank_filter: Optional[Set[int]]) -> List[int]:
        available = self.list_ranks(step)
        if rank_filter is None:
            return available
        filtered = [rank for rank in available if rank in rank_filter]
        return filtered

    # ------------------------------------------------------------------
    # internal helpers

    def _reset_caches(self, changed: Sequence[Tuple[int, int, str]] | None):
        if changed:
            for key in changed:
                self._module_cache.pop(key, None)
        else:
            self._module_cache.clear()
        self._stats_cache = None
        self._module_names_cache = None
        self._trend_cache.clear()
        self._hierarchy_cache.clear()
        self._hierarchy_union_cache.clear()
        # Underlying partitions may have changed; drop cached SQLite handles
        self._metric_view.close_all()
        if self._duckdb_manager:
            self._duckdb_manager.invalidate()

    def _build_ingest_settings(self, config: DashboardConfig) -> IngestSettings:
        ingest_meta = dict(config.metadata.get("ingest") or {})
        return IngestSettings(
            root_dir=config.root_dir,
            path_template=config.path_template,
            files=config.files,
            # Larger default partitions reduce per-partition overhead at read time
            partition_size=self._meta_int(ingest_meta, "partition_size", 1000),
            partition_target_bytes=self._meta_int(ingest_meta, "partition_target_bytes", 128 * 1024 * 1024),
            partition_step_limit=self._meta_int(ingest_meta, "partition_step_limit", 10000),
            parse_workers=self._meta_int(ingest_meta, "parse_workers", 0),
            inflight_parse=self._meta_int(ingest_meta, "inflight_parse", 0),
            writer_workers=self._meta_int(ingest_meta, "writer_workers", 0),
            writer_batch_size=self._meta_int(ingest_meta, "writer_batch_size", 4000),
            writer_flush_rows=self._meta_int(ingest_meta, "writer_flush_rows", 20000),
            io_queue_size=self._meta_int(ingest_meta, "io_queue_size", 8),
            chunk_size=self._meta_int(ingest_meta, "chunk_size", 512 * 1024),
            streaming_threshold=self._meta_int(ingest_meta, "streaming_threshold", 64 * 1024 * 1024),
            manifest_name=str(ingest_meta.get("manifest_name") or ".simon_dashboard_manifest.json"),
            db_dir_name=str(ingest_meta.get("db_dir_name") or ".simon_dashboard"),
        )

    def _build_duckdb_manager(self, config: DashboardConfig) -> Optional[DuckDBManager]:
        duckdb_meta = dict(config.metadata.get("duckdb") or {})
        enabled_flag = duckdb_meta.get("enabled")
        enabled = True if enabled_flag is None else bool(enabled_flag)
        if not enabled:
            return None
        path_value = duckdb_meta.get("path")
        if path_value:
            resolved = Path(path_value)
        else:
            filename = duckdb_meta.get("file") or "trend.duckdb"
            resolved = Path(filename)
        if not resolved.is_absolute():
            resolved = Path(config.root_dir).expanduser().resolve() / resolved
        try:
            return DuckDBManager(resolved)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Failed to initialize DuckDB at %s: %s", resolved, exc)
            return None

    def _init_trend_repository(self) -> TrendRepository:
        if self._duckdb_manager:
            return DuckDBTrendRepository(self._duckdb_manager)
        logger.info("DuckDB not available; falling back to SQLite trend repository")
        return SQLiteTrendRepository(self._metric_view)

    def _sync_duckdb_storage(self) -> None:
        if not self._duckdb_manager:
            return
        records = self._ingest_pipeline.manifest.as_dict().values()
        if not records:
            return
        snapshot_version = self._ingest_pipeline.manifest.current_snapshot_version()
        self._duckdb_manager.rebuild_from_partitions(records, snapshot_version=snapshot_version)

    @staticmethod
    def _meta_int(meta: Dict[str, Any], key: str, default: int) -> int:
        try:
            return int(meta.get(key, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _positive_int(value: Any, default: int) -> int:
        try:
            number = int(value)
            return number if number > 0 else default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _step_limit(value: Any, default: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        if number <= 0:
            return 0
        return number

    def _resolve_points_budget(
        self,
        *,
        pixel_width: Optional[int],
        requested_points: Optional[int],
    ) -> int:
        limit = self._max_trend_points
        resolved: Optional[int] = None
        if requested_points is not None:
            try:
                requested = int(requested_points)
            except (TypeError, ValueError):
                requested = 0
            if requested > 0:
                resolved = requested
        if resolved is None and pixel_width is not None:
            try:
                width = int(pixel_width)
            except (TypeError, ValueError):
                width = 0
            if width > 0:
                resolved = int(math.ceil(width * _TREND_VIEWPORT_OVERDRAW))
        if resolved is None:
            resolved = limit
        return max(8, min(limit, resolved))

    def _select_slug(
        self,
        step: int,
        rank: int,
        slug: Optional[str],
        *,
        allow_fallback: bool = True,
    ) -> Optional[str]:
        candidates = self.list_slugs(step, rank)
        if slug:
            if slug in candidates:
                return slug
            if not allow_fallback:
                return None
        if not candidates:
            if allow_fallback:
                raise FileNotFoundError(f"No JSON files found for step={step} rank={rank}")
            return None
        preferred = self.config.default_slug
        if preferred and preferred in candidates:
            return preferred
        return candidates[0]

    def _load_modules(
        self,
        step: int,
        rank: int,
        *,
        slug: Optional[str],
        allow_fallback: bool = True,
    ) -> Dict[str, Dict[str, float]]:
        slug_name = self._select_slug(step, rank, slug, allow_fallback=allow_fallback)
        if slug_name is None:
            return {}

        cache_key = (step, rank, slug_name)
        snapshot = self._metric_view.snapshot_version()
        cached = self._module_cache.get(cache_key)
        if cached and cached.snapshot_version == snapshot:
            return cached.data
        try:
            modules = self._metric_view.load_modules(step, rank, slug_name)
        except FileNotFoundError:
            return {}
        self._module_cache[cache_key] = CachedModules(snapshot, modules)
        return modules

    @property
    def index(self) -> IndexStore:
        return self._index

    @property
    def ingest_settings(self) -> IngestSettings:
        return self._ingest_settings

    # ------------------------------------------------------------------
    def _sample_three_segments(self, items: Sequence[T], *, enable: bool) -> Tuple[List[T], Dict[str, Any]]:
        total = len(items)
        segment = 100
        meta: Dict[str, Any] = {
            "total_items": total,
            "returned_items": total,
            "sampling_applied": False,
            "segment_size": segment,
            "segments": {
                "head": [0, min(total, segment)],
                "middle": None,
                "tail": None,
            },
        }
        if not enable or total <= segment * 3:
            return (list(items), meta)

        head_start, head_end = 0, segment
        tail_end = total
        tail_start = max(head_end, total - segment)
        middle_start = (total // 2) - (segment // 2)
        middle_start = max(head_end, middle_start)
        middle_start = min(middle_start, max(head_end, tail_start - segment))
        middle_end = min(tail_start, middle_start + segment)
        indices = list(range(head_start, head_end))
        indices.extend(range(middle_start, middle_end))
        indices.extend(range(tail_start, tail_end))
        sampled = [items[idx] for idx in indices]
        meta["sampling_applied"] = True
        meta["returned_items"] = len(sampled)
        meta["segments"] = {
            "head": [head_start, head_end],
            "middle": [middle_start, middle_end],
            "tail": [tail_start, tail_end],
        }
        return sampled, meta

    def _apply_window(self, items: Sequence[T], *, offset: int, limit: Optional[int]) -> Tuple[List[T], Dict[str, Any]]:
        total = len(items)
        safe_offset = max(0, offset)
        window: List[T] = []
        if limit is None or limit <= 0:
            window_limit = max(0, total - safe_offset)
        else:
            window_limit = int(limit)
        if total <= 0 or safe_offset >= total:
            start = min(safe_offset, total)
            end = start
        else:
            start = min(safe_offset, total)
            end = min(start + window_limit, total)
            window = list(items[start:end])
        if total == 0:
            start = 0
            end = 0
        has_more = end < total
        meta = {
            "offset": start,
            "limit": window_limit,
            "returned": len(window),
            "total": total,
            "has_more": has_more,
            "next_offset": end if has_more else None,
        }
        return window, meta

    def _build_trend_series(
        self,
        stat_rows: Iterable[Tuple[int, int, str, str, float]],
        *,
        allowed_modules_per_step: Optional[Dict[int, Set[str]]] = None,
        keywords: Optional[Sequence[str]] = None,
        point_limit: int,
    ) -> Tuple[List[TrendSeries], Dict[str, int]]:
        module_heap: List[Tuple[float, int, List[TrendSeries]]] = []
        module_counter = 0
        total_modules = 0
        total_events = 0
        event_only_series = 0
        series_point_limit = max(2, int(point_limit)) if point_limit > 0 else self._max_trend_points

        for module, builders in _stream_series(
            stat_rows,
            limit=series_point_limit,
            allowed_modules_per_step=allowed_modules_per_step,
            keywords=keywords,
        ):
            module_series: List[TrendSeries] = []
            module_score = 0.0
            for (rank, slug), builder in builders.items():
                if not builder.points and not builder.events:
                    continue
                if builder.points:
                    downsampled = _downsample_points(builder.points, series_point_limit)
                else:
                    downsampled = []
                module_series.append(
                    TrendSeries(
                        module=module,
                        rank=rank,
                        slug=slug,
                        points=_merge_points_with_events(downsampled, builder.events),
                    )
                )
                total_events += len(builder.events)
                if not builder.points and builder.events:
                    event_only_series += 1
                module_score += builder.score()
            if not module_series:
                continue
            total_modules += 1
            heapq.heappush(module_heap, (module_score, -module_counter, module_series))
            if len(module_heap) > self._max_trend_modules:
                heapq.heappop(module_heap)
            module_counter += 1

        selected_modules = sorted(module_heap, key=lambda item: (-item[0], -item[1]))
        series_values: List[TrendSeries] = []
        for _, _, module_series in selected_modules:
            series_values.extend(module_series)
        module_meta = {
            "total_modules": total_modules,
            "returned_modules": len(selected_modules),
            "non_finite_events": total_events,
            "event_only_series": event_only_series,
        }
        return series_values, module_meta

    def _trend_meta(
        self,
        sampling_meta: Dict[str, Any],
        *,
        module_meta: Optional[Dict[str, int]] = None,
        step_window: Optional[Dict[str, Any]] = None,
        viewport: Optional[Dict[str, Any]] = None,
        points_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "total_series": sampling_meta["total_items"],
            "returned_series": sampling_meta["returned_items"],
            "sampling_applied": sampling_meta["sampling_applied"],
            "segment_size": sampling_meta["segment_size"],
            "segments": sampling_meta["segments"],
            "points_per_series_limit": points_limit or self._max_trend_points,
        }
        if module_meta:
            meta["total_modules"] = module_meta.get("total_modules")
            meta["returned_modules"] = module_meta.get("returned_modules")
            meta["module_limit"] = self._max_trend_modules
        if step_window:
            meta["step_window"] = step_window
        if viewport:
            meta["viewport"] = viewport
        return meta

    def _make_trend_cache_key(
        self,
        *,
        stat_key: str,
        slug: Optional[str],
        steps_signature: Tuple[Optional[int], Optional[int], int],
        viewport_min: Optional[int],
        viewport_max: Optional[int],
        pixel_width: Optional[int],
        points_budget: int,
    ) -> Tuple[Any, ...]:
        return (
            self._metric_view.snapshot_version(),
            stat_key,
            slug,
            steps_signature,
            viewport_min,
            viewport_max,
            pixel_width,
            int(points_budget),
        )

    def _trend_cache_get(
        self,
        cache_key: Optional[Tuple[Any, ...]],
    ) -> Optional[Tuple[List[TrendSeries], Dict[str, Any]]]:
        if cache_key is None:
            return None
        entry = self._trend_cache.get(cache_key)
        if not entry:
            return None
        series_tuple, meta = entry
        cloned_meta = dict(meta)
        return (list(series_tuple), cloned_meta)

    def _trend_cache_put(
        self,
        cache_key: Tuple[Any, ...],
        result: Tuple[List[TrendSeries], Dict[str, Any]],
    ) -> None:
        if not cache_key:
            return
        series, meta = result
        self._trend_cache[cache_key] = (tuple(series), dict(meta))
        self._trend_cache.move_to_end(cache_key)
        while len(self._trend_cache) > self._trend_cache_capacity:
            self._trend_cache.popitem(last=False)

    @staticmethod
    def _heatmap_meta(sampling_meta: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "total_rows": sampling_meta["total_items"],
            "returned_rows": sampling_meta["returned_items"],
            "sampling_applied": sampling_meta["sampling_applied"],
            "segment_size": sampling_meta["segment_size"],
            "segments": sampling_meta["segments"],
        }
