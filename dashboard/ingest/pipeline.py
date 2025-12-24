# -*- coding: utf-8 -*-
from __future__ import annotations

import concurrent.futures
import json
import math
import logging
import multiprocessing as mp
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

try:
    import orjson  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    orjson = None

try:
    import ijson  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    ijson = None

from ..data_parse import IndexStore, RankFile
from ..stats import STAT_COLUMNS, STAT_SPECS, canonical_stat_name, stat_column
from .config import IngestSettings
from .manifest import PartitionManifest
from .partition import PartitionRange, build_partitions, build_slug_partition_id

Row = Tuple[int, int, str, str, str, float, int | None]
logger = logging.getLogger(__name__)

_DOWNSAMPLE_BASE_SPAN = 1
_DOWNSAMPLE_FACTOR = 4
_DOWNSAMPLE_MAX_LEVELS = 6


@dataclass(slots=True, frozen=True)
class ParseJob:
    step: int
    rank: int
    slug: str
    path: str
    size: int
    micro_step: int | None


@dataclass(slots=True)
class ParseResult:
    partition_id: str
    slug: str
    batches: List[List[Row]]
    rows: int
    error: str | None = None


@dataclass(slots=True)
class PartitionIngestStats:
    partition_id: str
    files_total: int = 0
    files_processed: int = 0
    rows_written: int = 0
    errors: List[str] = field(default_factory=list)
    duration_s: float = 0.0
    started_at: float = field(default_factory=time.perf_counter)

    def finalize(self):
        self.duration_s = max(0.0, time.perf_counter() - self.started_at)


@dataclass(slots=True)
class PartitionIngestResult:
    snapshot_version: int
    partitions: Dict[str, PartitionIngestStats]
    changed_partitions: List[str]
    files_processed: int
    rows_written: int


class PartitionWriter(mp.Process):
    """
    Dedicated SQLite writer for a single partition. Consumes row batches from a queue.
    """

    def __init__(
        self,
        partition: PartitionRange,
        settings: IngestSettings,
        queue_: "mp.queues.Queue[List[Row] | None]",
        stats: PartitionIngestStats,
        result_conn: mp.connection.Connection,
    ):
        super().__init__(daemon=True)
        self.partition = partition
        self.settings = settings
        self.queue = queue_
        self.stats = stats
        self._result_conn = result_conn

    def run(self):
        path = self.partition.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA cache_size=-20000;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA mmap_size=134217728;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS d_module(
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS d_stat(
                name TEXT PRIMARY KEY,
                idx INTEGER NOT NULL
            ) WITHOUT ROWID;
            """
        )
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS module_fts
                USING fts5(name, tokenize='trigram');
                """
            )
        except sqlite3.OperationalError:  # pragma: no cover - optional tokenizer
            logger.warning("trigram tokenizer unavailable; falling back to default FTS tokenizer")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS module_fts
                USING fts5(name);
                """
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metrics(
                module_id INTEGER NOT NULL,
                step INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                v_max REAL,
                v_min REAL,
                v_norm REAL,
                v_mean REAL,
                v_std REAL,
                PRIMARY KEY(module_id, step, rank)
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metrics_step_rank_mod
            ON metrics(step, rank, module_id);
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metrics_rank_step_mod
            ON metrics(rank, step, module_id);
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS module_set_step(
                step INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                module_id INTEGER NOT NULL,
                PRIMARY KEY(step, rank, module_id)
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS series_index(
                series_id INTEGER PRIMARY KEY,
                module_id INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                stat_idx INTEGER NOT NULL,
                UNIQUE(module_id, rank, stat_idx)
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_series_index_rank_stat
            ON series_index(rank, stat_idx);
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metrics_trend(
                series_id INTEGER NOT NULL,
                level INTEGER NOT NULL,
                bucket INTEGER NOT NULL,
                step_min INTEGER NOT NULL,
                step_max INTEGER NOT NULL,
                v_min REAL NOT NULL,
                v_max REAL NOT NULL,
                v_avg REAL NOT NULL,
                count INTEGER NOT NULL,
                PRIMARY KEY(series_id, level, bucket)
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metrics_trend_level_bucket
            ON metrics_trend(level, bucket, series_id);
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metrics_events(
                module_id INTEGER NOT NULL,
                step INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                stat_idx INTEGER NOT NULL,
                flag TEXT NOT NULL,
                PRIMARY KEY(module_id, step, rank, stat_idx)
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metrics_events_stat_step
            ON metrics_events(stat_idx, step, rank, module_id);
            """
        )
        for idx, spec in enumerate(STAT_SPECS):
            conn.execute(
                """
                INSERT INTO d_stat(name, idx) VALUES(?, ?)
                ON CONFLICT(name) DO UPDATE SET idx=excluded.idx
                """,
                (spec.name, idx),
            )
        rows_written = 0
        error_msg: str | None = None
        aggregated: Dict[Tuple[int, int, str, str], Tuple[int, int, float]] = {}
        seq_counter = 0
        module_ids: Dict[str, int] = {}
        next_module_id = 1
        series_ids: Dict[Tuple[int, int, int], int] = {}
        series_rows: List[Tuple[int, int, int, int]] = []
        next_series_id = 1
        unknown_stats: set[str] = set()

        def _ensure_series_id(module_id: int, rank_value: int, stat_idx: int) -> int:
            nonlocal next_series_id
            key = (module_id, rank_value, stat_idx)
            existing = series_ids.get(key)
            if existing is not None:
                return existing
            series_id = next_series_id
            next_series_id += 1
            series_ids[key] = series_id
            series_rows.append((series_id, module_id, rank_value, stat_idx))
            return series_id

        # Precompute stat index mapping for trend aggregation
        stat_idx_by_name: Dict[str, int] = {spec.name: idx for idx, spec in enumerate(STAT_SPECS)}
        # Multi-resolution trend buckets:
        # key: (series_id, level, bucket)
        # value: (count, step_min, step_max, v_min, v_max, v_sum)
        trend_buckets: Dict[Tuple[int, int, int], Tuple[int, int, int, float, float, float]] = {}
        event_rows: List[Tuple[int, int, int, int, str]] = []
        # Configuration for levels matches service-side downsampling strategy
        base_span = _DOWNSAMPLE_BASE_SPAN
        downsample_factor = _DOWNSAMPLE_FACTOR
        max_levels = _DOWNSAMPLE_MAX_LEVELS
        try:
            while True:
                batch = self.queue.get()
                if batch is None:
                    break
                if not batch:
                    continue
                for row in batch:
                    seq_counter += 1
                    step, rank, slug, module, stat, value, micro = row
                    canonical = canonical_stat_name(stat)
                    column = stat_column(stat)
                    if not canonical or not column:
                        unknown_stats.add(str(stat))
                        continue
                    stat_idx = stat_idx_by_name.get(canonical)
                    if stat_idx is None:
                        unknown_stats.add(str(stat))
                        continue
                    rank_int = int(rank)
                    module_name = str(module)
                    module_id = module_ids.get(module_name)
                    if module_id is None:
                        module_id = next_module_id
                        next_module_id += 1
                        module_ids[module_name] = module_id
                        conn.execute("INSERT INTO d_module(id, name) VALUES(?, ?)", (module_id, module_name))
                        conn.execute("INSERT INTO module_fts(rowid, name) VALUES(?, ?)", (module_id, module_name))
                    series_id = _ensure_series_id(module_id, rank_int, stat_idx)
                    key = (int(step), rank_int, module_name, canonical)
                    order = micro if micro is not None else -1
                    prev = aggregated.get(key)
                    if prev is None or order > prev[0] or (order == prev[0] and seq_counter > prev[1]):
                        numeric = float(value)
                        if not math.isfinite(numeric):
                            if math.isnan(numeric):
                                flag = "nan"
                            else:
                                flag = "inf" if numeric > 0 else "-inf"
                            event_rows.append((module_id, int(step), rank_int, stat_idx, flag))
                            continue
                        aggregated[key] = (order, seq_counter, numeric)
                        # Feed into multi-resolution trend buckets
                        step_int = int(step)
                        for level in range(max_levels):
                            span = base_span * (downsample_factor ** level)
                            if span <= 0:
                                continue
                            bucket = step_int // span
                            tkey = (series_id, level, bucket)
                            existing = trend_buckets.get(tkey)
                            if existing is None:
                                # count, step_min, step_max, v_min, v_max, v_sum
                                trend_buckets[tkey] = (
                                    1,
                                    step_int,
                                    step_int,
                                    numeric,
                                    numeric,
                                    numeric,
                                )
                            else:
                                count, step_min, step_max, v_min, v_max, v_sum = existing
                                if step_int < step_min:
                                    step_min = step_int
                                if step_int > step_max:
                                    step_max = step_int
                                if numeric < v_min:
                                    v_min = numeric
                                if numeric > v_max:
                                    v_max = numeric
                                trend_buckets[tkey] = (
                                    count + 1,
                                    step_min,
                                    step_max,
                                    v_min,
                                    v_max,
                                    v_sum + numeric,
                                )
            if aggregated:
                module_rows: Dict[Tuple[int, int, str], Dict[str, float]] = {}
                for (step, rank, module_name, canonical), (_order, _seq, value) in aggregated.items():
                    module_rows.setdefault((step, rank, module_name), {})[canonical] = value
                metrics_payload: List[
                    Tuple[int, int, int, float | None, float | None, float | None, float | None, float | None]
                ] = []
                module_set_rows: List[Tuple[int, int, int]] = []
                for (step, rank, module_name), stats in module_rows.items():
                    module_id = module_ids[module_name]
                    column_values: Dict[str, float | None] = {spec.column: None for spec in STAT_SPECS}
                    for canonical, stat_value in stats.items():
                        column_name = stat_column(canonical)
                        if not column_name:
                            continue
                        column_values[column_name] = float(stat_value)
                    metrics_payload.append(
                        (
                            module_id,
                            int(step),
                            int(rank),
                            *[column_values[col] for col in STAT_COLUMNS],
                        )
                    )
                    module_set_rows.append((int(step), int(rank), module_id))
                conn.executemany(
                    """
                    INSERT INTO metrics(module_id, step, rank, v_max, v_min, v_norm, v_mean, v_std)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    metrics_payload,
                )
                conn.executemany(
                    """
                    INSERT INTO module_set_step(step, rank, module_id)
                    VALUES (?, ?, ?)
                    """,
                    module_set_rows,
                )
                if series_rows:
                    conn.executemany(
                        """
                        INSERT INTO series_index(series_id, module_id, rank, stat_idx)
                        VALUES (?, ?, ?, ?)
                        """,
                        series_rows,
                    )
                if trend_buckets:
                    trend_rows: List[
                        Tuple[
                            int,
                            int,
                            int,
                            int,
                            int,
                            float,
                            float,
                            float,
                            int,
                        ]
                    ] = []
                    for (
                        series_id,
                        level,
                        bucket,
                    ), (
                        count,
                        step_min,
                        step_max,
                        v_min,
                        v_max,
                        v_sum,
                    ) in trend_buckets.items():
                        if count <= 0:
                            continue
                        v_avg = v_sum / float(count)
                        trend_rows.append(
                            (
                                series_id,
                                level,
                                bucket,
                                step_min,
                                step_max,
                                v_min,
                                v_max,
                                v_avg,
                                count,
                            )
                        )
                    conn.executemany(
                        """
                        INSERT INTO metrics_trend(
                            series_id,
                            level,
                            bucket,
                            step_min,
                            step_max,
                            v_min,
                            v_max,
                            v_avg,
                            count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        trend_rows,
                    )
                rows_written = len(metrics_payload)
            if event_rows:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO metrics_events(
                        module_id,
                        step,
                        rank,
                        stat_idx,
                        flag
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    event_rows,
                )
            conn.commit()
            if unknown_stats:
                logger.warning(
                    "Partition %s skipped unsupported stats: %s",
                    self.partition.partition_id,
                    ", ".join(sorted(unknown_stats)),
                )
        except Exception as exc:  # pragma: no cover - defensive
            error_msg = str(exc)
        finally:
            conn.close()
            try:
                self.queue.close()
            except Exception:
                pass
            try:
                self.queue.join_thread()
            except Exception:
                pass
            try:
                self._result_conn.send((rows_written, error_msg))
            finally:
                self._result_conn.close()


class PartitionedIngestPipeline:
    """
    End-to-end ingest coordinator that implements the high-throughput plan:

    - partitions the dataset by step ranges
    - performs incremental diffing using IndexStore metadata
    - parses files with a ProcessPool and dispatches batches to partition writers
    - persists manifest entries so that the API/frontend can render progressively
    """

    def __init__(self, index: IndexStore, settings: IngestSettings):
        self.index = index
        self.settings = settings
        self.manifest = PartitionManifest(
            settings.root_dir,
            manifest_name=settings.manifest_name,
            partition_size=settings.partition_size,
        )

    # ------------------------------------------------------------------
    def refresh(
        self,
        *,
        force_full: bool = False,
        changed: Sequence[Tuple[int, int, str]] | None = None,
    ) -> PartitionIngestResult:
        changed = list(changed) if changed is not None else self.index.refresh()
        rank_files = list(self.index.iter_rank_files())
        steps_by_slug: Dict[Optional[str], set[int]] = {}
        step_bytes_by_slug: Dict[Optional[str], Dict[int, int]] = {}
        for rf in rank_files:
            slug_key = self._slug_key(rf.slug)
            steps_by_slug.setdefault(slug_key, set()).add(int(rf.step))
            step_map = step_bytes_by_slug.setdefault(slug_key, {})
            step = int(rf.step)
            step_map[step] = step_map.get(step, 0) + max(0, int(rf.size))
        avg_step_bytes = self._estimate_avg_step_bytes(step_bytes_by_slug)
        partitions: List[PartitionRange] = []
        slug_partition_map: Dict[Optional[str], List[PartitionRange]] = {}
        for slug, slug_steps in steps_by_slug.items():
            if not slug_steps:
                continue
            slug_root = self._slug_db_root(slug)
            span = self._compute_partition_span(avg_step_bytes.get(slug, 0.0))
            slug_partition_list = build_partitions(
                sorted(slug_steps),
                partition_size=span,
                db_root=slug_root,
            )
            slug_partition_map[slug] = slug_partition_list
            for part in slug_partition_list:
                part.slug = slug
                part.partition_id = build_slug_partition_id(slug, part.min_step, part.max_step)
                partitions.append(part)
        self.manifest.sync(partitions)
        if not partitions:
            return PartitionIngestResult(
                snapshot_version=self.manifest.snapshot_version,
                partitions={},
                changed_partitions=[],
                files_processed=0,
                rows_written=0,
            )

        partition_lookup = {p.partition_id: p for p in partitions}
        records = self.manifest.as_dict()
        dirty_ids: set[str] = set()
        if force_full or not records:
            dirty_ids.update(partition_lookup.keys())
        changed_pairs = {(int(step), self._slug_key(slug)) for step, _rank, slug in changed}
        for step, slug in changed_pairs:
            pid = self._partition_id_for_step(step, slug, slug_partition_map)
            if pid and pid in partition_lookup:
                dirty_ids.add(pid)
        if not dirty_ids:
            for pid, record in records.items():
                if record.status != "ready":
                    dirty_ids.add(pid)
        if not dirty_ids:
            return PartitionIngestResult(
                snapshot_version=self.manifest.snapshot_version,
                partitions={},
                changed_partitions=[],
                files_processed=0,
                rows_written=0,
            )

        files_by_partition = self._group_rank_files(partition_lookup, slug_partition_map, rank_files)
        snapshot_version = self.manifest.bump_snapshot()
        dirty_partitions = [partition_lookup[pid] for pid in sorted(dirty_ids) if pid in partition_lookup]
        stats: Dict[str, PartitionIngestStats] = {}
        total_rows = 0
        total_files = 0

        with concurrent.futures.ProcessPoolExecutor(max_workers=self.settings.parse_workers) as pool:
            for wave in self._iter_partition_waves(dirty_partitions):
                wave_stats = self._process_wave(
                    pool,
                    wave,
                    files_by_partition,
                    partition_lookup,
                    snapshot_version,
                )
                for pid, part_stats in wave_stats.items():
                    stats[pid] = part_stats
                    total_rows += part_stats.rows_written
                    total_files += part_stats.files_processed

        return PartitionIngestResult(
            snapshot_version=snapshot_version,
            partitions=stats,
            changed_partitions=[p.partition_id for p in dirty_partitions],
            files_processed=total_files,
            rows_written=total_rows,
        )

    # ------------------------------------------------------------------
    def _group_rank_files(
        self,
        partitions: Dict[str, PartitionRange],
        slug_partitions: Dict[Optional[str], List[PartitionRange]],
        rank_files: Sequence[RankFile],
    ) -> Dict[str, List[RankFile]]:
        grouped: Dict[str, List[RankFile]] = {pid: [] for pid in partitions.keys()}
        for rf in rank_files:
            partition = self._partition_for_step(rf.step, rf.slug, slug_partitions)
            if partition is None:
                continue
            grouped[partition.partition_id].append(rf)
        return grouped

    def _partition_id_for_step(
        self,
        step: int,
        slug: str | None,
        slug_partitions: Dict[Optional[str], List[PartitionRange]],
    ) -> str | None:
        partition = self._partition_for_step(step, slug, slug_partitions)
        return partition.partition_id if partition else None

    def _partition_for_step(
        self,
        step: int,
        slug: str | None,
        slug_partitions: Dict[Optional[str], List[PartitionRange]],
    ) -> PartitionRange | None:
        slug_key = self._slug_key(slug)
        partitions = slug_partitions.get(slug_key)
        if not partitions:
            return None
        low = 0
        high = len(partitions) - 1
        while low <= high:
            mid = (low + high) // 2
            candidate = partitions[mid]
            if step < candidate.min_step:
                high = mid - 1
            elif step > candidate.max_step:
                low = mid + 1
            else:
                return candidate
        return None

    def _compute_partition_span(self, avg_step_bytes: float | None) -> int:
        limit = max(1, int(self.settings.partition_step_limit))
        target = int(self.settings.partition_target_bytes)
        if avg_step_bytes and avg_step_bytes > 0 and target > 0:
            approx = max(1, int(target / avg_step_bytes))
            return max(1, min(limit, approx))
        fallback = max(1, int(self.settings.partition_size))
        return min(limit, fallback)

    def _estimate_avg_step_bytes(
        self,
        sizes: Dict[Optional[str], Dict[int, int]],
    ) -> Dict[Optional[str], float]:
        averages: Dict[Optional[str], float] = {}
        for slug, per_step in sizes.items():
            if not per_step:
                continue
            averages[slug] = float(sum(per_step.values())) / float(len(per_step))
        return averages

    @staticmethod
    def _slug_key(slug: Optional[str]) -> Optional[str]:
        return slug if slug else None

    def _slug_db_root(self, slug: Optional[str]) -> Path:
        slug_text = slug if slug else "default"
        safe = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in slug_text)
        if not safe:
            safe = "slug"
        return Path(self.settings.db_root) / safe

    def _iter_partition_waves(self, partitions: Sequence[PartitionRange]) -> Iterator[List[PartitionRange]]:
        limit = max(1, self.settings.writer_workers)
        for idx in range(0, len(partitions), limit):
            yield list(partitions[idx : idx + limit])

    def _process_wave(
        self,
        pool: concurrent.futures.ProcessPoolExecutor,
        partitions: Sequence[PartitionRange],
        files_by_partition: Dict[str, List[RankFile]],
        partition_lookup: Dict[str, PartitionRange],
        snapshot_version: int,
    ) -> Dict[str, PartitionIngestStats]:
        stats: Dict[str, PartitionIngestStats] = {}
        queues: Dict[str, mp.queues.Queue[List[Row] | None]] = {}
        writers: Dict[str, PartitionWriter] = {}
        result_conns: Dict[str, mp.connection.Connection] = {}
        ctx = mp.get_context("spawn")
        for partition in partitions:
            files = files_by_partition.get(partition.partition_id, [])
            stat = PartitionIngestStats(partition_id=partition.partition_id, files_total=len(files))
            stats[partition.partition_id] = stat
            queues[partition.partition_id] = ctx.Queue(maxsize=self.settings.io_queue_size)
            parent_conn, child_conn = ctx.Pipe(duplex=False)
            writers[partition.partition_id] = PartitionWriter(
                partition=partition,
                settings=self.settings,
                queue_=queues[partition.partition_id],
                stats=stat,
                result_conn=child_conn,
            )
            result_conns[partition.partition_id] = parent_conn
            self.manifest.mark_pending(partition.partition_id, files_total=len(files))
        for writer in writers.values():
            writer.start()

        self._dispatch_parsers(
            pool=pool,
            partitions=partitions,
            files_by_partition=files_by_partition,
            queues=queues,
            stats=stats,
        )

        for pid, q in queues.items():
            q.put(None)  # signal completion

        for pid, writer in writers.items():
            writer.join()
            rows_written, error_msg = result_conns[pid].recv()
            stats[pid].rows_written = rows_written
            if error_msg:
                stats[pid].errors.append(error_msg)
            stats[pid].finalize()
            result_conns[pid].close()
            if error_msg:
                self.manifest.mark_failed(pid, error_msg)
            else:
                self.manifest.mark_ready(
                    pid,
                    rows_written=stats[pid].rows_written,
                    files_processed=stats[pid].files_processed,
                )
        for q in queues.values():
            try:
                q.close()
                q.join_thread()
            except Exception:
                pass
        return stats

    def _dispatch_parsers(
        self,
        pool: concurrent.futures.ProcessPoolExecutor,
        partitions: Sequence[PartitionRange],
        files_by_partition: Dict[str, List[RankFile]],
        queues: Dict[str, mp.queues.Queue[List[Row] | None]],
        stats: Dict[str, PartitionIngestStats],
    ):
        jobs: List[Tuple[str, RankFile]] = []
        for partition in partitions:
            for rf in files_by_partition.get(partition.partition_id, []):
                jobs.append((partition.partition_id, rf))
        if not jobs:
            return

        inflight_limit = max(1, self.settings.inflight_parse)
        futures: Dict[concurrent.futures.Future[ParseResult], Tuple[str, ParseJob]] = {}
        iterator = iter(jobs)

        def submit_next():
            try:
                partition_id, rf = next(iterator)
            except StopIteration:
                return False
            job = ParseJob(
                step=rf.step,
                rank=rf.rank,
                slug=rf.slug,
                path=rf.path,
                size=rf.size,
                micro_step=rf.micro_step,
            )
            future = pool.submit(
                _parse_monitor_file,
                partition_id,
                job,
                self.settings.writer_batch_size,
                self.settings.streaming_threshold,
                self.settings.chunk_size,
            )
            futures[future] = (partition_id, job)
            return True

        while len(futures) < inflight_limit and submit_next():
            pass

        while futures:
            done, _pending = concurrent.futures.wait(
                futures.keys(),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                partition_id, job = futures.pop(future)
                result = future.result()
                stat = stats[partition_id]
                if result.error:
                    stat.errors.append(result.error)
                    logger.warning("Parse failed for %s: %s", job.path, result.error)
                else:
                    for batch in result.batches:
                        if batch:
                            queues[partition_id].put(batch)
                    if result.rows == 0:
                        logger.warning(
                            "Parsed 0 rows from %s (step=%s rank=%s slug=%s)",
                            job.path,
                            job.step,
                            job.rank,
                            job.slug,
                        )
                stat.files_processed += 1
            while len(futures) < inflight_limit and submit_next():
                pass


def _parse_monitor_file(
    partition_id: str,
    job: ParseJob,
    batch_size: int,
    streaming_threshold: int,
    chunk_size: int,
) -> ParseResult:
    try:
        modules = _load_modules(job, streaming_threshold, chunk_size)
        batches = _modules_to_batches(job, modules, batch_size)
        rows = sum(len(batch) for batch in batches)
        return ParseResult(partition_id=partition_id, slug=job.slug, batches=batches, rows=rows)
    except Exception as exc:  # pragma: no cover - defensive
        return ParseResult(partition_id=partition_id, slug=job.slug, batches=[], rows=0, error=str(exc))


def _load_modules(job: ParseJob, streaming_threshold: int, chunk_size: int):
    if streaming_threshold and ijson and job.size >= streaming_threshold:
        streamed = _stream_modules(job.path)
        if streamed:
            return streamed
    payload = _read_json(job.path, chunk_size)
    return _fallback_modules(payload)


def _read_json(path: str, chunk_size: int):
    def _parse_constant(value: str) -> float:
        if value == "NaN":
            return float("nan")
        if value == "Infinity":
            return float("inf")
        if value == "-Infinity":
            return float("-inf")
        raise ValueError(f"unsupported JSON constant: {value}")

    if orjson:
        with open(path, "rb") as handle:
            data = handle.read()
            if not data:
                return {}
            try:
                return orjson.loads(data)
            except Exception:
                try:
                    return json.loads(data.decode("utf-8"), parse_constant=_parse_constant)
                except Exception as exc:
                    logger.warning("Failed to parse JSON constants in %s: %s", path, exc)
                    raise
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle, parse_constant=_parse_constant)


def _detect_json_root(path: str) -> str | None:
    with open(path, "rb") as fp:
        while True:
            c = fp.read(1)
            if not c:
                return None
            if c in b" \t\r\n":
                continue
            return c.decode("utf-8", errors="ignore")


def _stream_modules(path: str) -> Dict[str, Dict[str, float]] | None:
    if not ijson:
        return None
    root = _detect_json_root(path)
    if root == "{":
        return _stream_dict_modules(path)
    if root == "[":
        return _stream_array_modules(path)
    return None


def _stream_dict_modules(path: str) -> Dict[str, Dict[str, float]] | None:
    if not ijson:
        return None
    modules: Dict[str, Dict[str, float]] = {}
    try:
        with open(path, "rb") as fp:
            for module, features in ijson.kvitems(fp, ""):
                numeric = _filter_numeric(features)
                if numeric:
                    modules[str(module)] = numeric
    except Exception:
        return None
    return modules


def _stream_array_modules(path: str) -> Dict[str, Dict[str, float]] | None:
    if not ijson:
        return None
    modules: Dict[str, Dict[str, float]] = {}
    try:
        with open(path, "rb") as fp:
            for entry in ijson.items(fp, "item"):
                if not isinstance(entry, dict):
                    continue
                module = entry.get("module") or entry.get("name")
                if not module:
                    continue
                numeric = _filter_numeric(entry)
                if numeric:
                    modules[str(module)] = numeric
    except Exception:
        return None
    return modules


def _fallback_modules(payload: object) -> Dict[str, Dict[str, float]]:
    modules: Dict[str, Dict[str, float]] = {}
    if isinstance(payload, dict):
        if "data" in payload and isinstance(payload.get("data"), dict):
            modules = _extract_dump_modules(payload["data"])
            if modules:
                return modules
        for module, features in payload.items():
            numeric = _filter_numeric(features)
            if numeric:
                modules[str(module)] = numeric
        return modules
    if isinstance(payload, list):
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            module = entry.get("module") or entry.get("name")
            if not module:
                continue
            numeric = _filter_numeric(entry)
            if numeric:
                modules[str(module)] = numeric
    return modules


def _filter_numeric(features: object) -> Dict[str, float]:
    if not isinstance(features, dict):
        return {}
    out: Dict[str, float] = {}
    for key, value in features.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            out[str(key)] = float(value)
    return out


def _extract_dump_modules(payload: Dict[str, object]) -> Dict[str, Dict[str, float]]:
    modules: Dict[str, Dict[str, float]] = {}
    for module_name, entry in payload.items():
        if not isinstance(entry, dict):
            continue
        _walk_dump_node(str(module_name), "", entry, modules)
    return modules


def _walk_dump_node(
    module_name: str,
    prefix: str,
    node: object,
    out: Dict[str, Dict[str, float]],
):
    if isinstance(node, dict):
        stats = _extract_stats_from_entry(node)
        if stats:
            module_key = f"{module_name}.{prefix}" if prefix else module_name
            out[module_key] = stats
        for key, child in node.items():
            if isinstance(child, (dict, list)):
                next_prefix = f"{prefix}.{key}" if prefix else str(key)
                _walk_dump_node(module_name, next_prefix, child, out)
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            next_prefix = f"{prefix}.{idx}" if prefix else str(idx)
            _walk_dump_node(module_name, next_prefix, item, out)


def _extract_stats_from_entry(entry: Dict[str, object]) -> Dict[str, float]:
    stats: Dict[str, float] = {}
    for key, value in entry.items():
        if isinstance(value, bool):
            continue
        if not isinstance(value, (int, float)):
            continue
        canonical = canonical_stat_name(str(key))
        if not canonical:
            continue
        stats[canonical] = float(value)
    return stats


def _modules_to_batches(job: ParseJob, modules: Dict[str, Dict[str, float]], batch_size: int) -> List[List[Row]]:
    batches: List[List[Row]] = []
    current: List[Row] = []
    non_finite = 0
    samples: List[str] = []
    for module, stats in modules.items():
        for stat, value in stats.items():
            if not math.isfinite(value):
                non_finite += 1
                if len(samples) < 5:
                    samples.append(f"{module}.{stat}={value}")
            current.append((job.step, job.rank, job.slug, module, stat, float(value), job.micro_step))
            if len(current) >= batch_size:
                batches.append(current)
                current = []
    if current:
        batches.append(current)
    if non_finite:
        logger.warning(
            "Non-finite values in %s (step=%s rank=%s slug=%s): %s occurrences; samples: %s",
            job.path,
            job.step,
            job.rank,
            job.slug,
            non_finite,
            ", ".join(samples),
        )
    return batches
