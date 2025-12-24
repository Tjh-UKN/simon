# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..data_parse import IndexStore, RankFile

try:
    import orjson  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    orjson = None

try:
    import ijson  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    ijson = None


@dataclass(frozen=True)
class RankPayload:
    step: int
    rank: int
    version: int
    path: str
    mtime: float
    size: int
    slug: str
    data: Any


@dataclass(frozen=True)
class ModulePayload:
    step: int
    rank: int
    module: str
    version: int
    slug: str
    features: Dict[str, Any]


class LRUCache:
    def __init__(self, capacity: int):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        from collections import OrderedDict

        self._cap = capacity
        self._lock = threading.RLock()
        self._od = OrderedDict()

    def get(self, key):
        with self._lock:
            if key not in self._od:
                return None
            self._od.move_to_end(key)
            return self._od[key]

    def put(self, key, value):
        with self._lock:
            self._od[key] = value
            self._od.move_to_end(key)
            while len(self._od) > self._cap:
                self._od.popitem(last=False)

    def pop(self, key):
        with self._lock:
            return self._od.pop(key, None)

    def snapshot(self):
        with self._lock:
            return dict(self._od)


class ModuleFeatureStore:
    """
    High-performance loader for monitor JSON shards with separate rank/module caches.
    """

    def __init__(
        self,
        root_dir: str,
        *,
        path_template: str = "{step}/{rank}/",
        files: Sequence[str] | None = None,
        default_slug: str | None = None,
        chunk_size: int = 512 * 1024,
        max_rank_cache: int = 32,
        max_module_cache: int = 256,
        streaming_threshold: int | None = 64 * 1024 * 1024,
    ):
        self.index = IndexStore(root_dir, path_template=path_template, files=list(files or []))
        self.chunk_size = max(32 * 1024, int(chunk_size))
        self._rank_cache: LRUCache = LRUCache(max_rank_cache)
        self._module_cache: LRUCache = LRUCache(max_module_cache)
        self._version = 0
        self._version_lock = threading.Lock()
        self._streaming_threshold = streaming_threshold
        self._default_slug = default_slug

    # --------------------- indexing ---------------------
    def refresh_index(self) -> List[Tuple[int, int, str]]:
        return self.index.refresh()

    def list_steps(self) -> List[int]:
        return self.index.list_steps()

    def list_ranks(self, step: int) -> List[int]:
        return self.index.list_ranks(step)

    def list_slugs(self, step: int, rank: int) -> List[str]:
        return self.index.list_slugs(step, rank)

    def iter_rank_files(self) -> Iterator[RankFile]:
        return self.index.iter_rank_files()

    # --------------------- data loading ---------------------
    async def load_rank(self, step: int, rank: int, slug: str | None = None) -> RankPayload:
        target_slug = slug or self._resolve_default_slug(step, rank)
        if target_slug is None:
            raise FileNotFoundError(f"no monitor json for step={step} rank={rank}")
        info = self.index.get(step, rank, target_slug)
        if info is None:
            raise FileNotFoundError(f"no monitor json for step={step} rank={rank} slug={target_slug}")
        key = (step, rank, target_slug)
        cached = self._rank_cache.get(key)
        if cached and cached.mtime == info.mtime and cached.size == info.size:
            return cached
        data = await asyncio.to_thread(self._read_json_chunks, info)
        payload = RankPayload(
            step=step,
            rank=rank,
            version=self._next_version(),
            path=info.path,
            mtime=info.mtime,
            size=info.size,
            slug=target_slug,
            data=data,
        )
        self._rank_cache.put(key, payload)
        self._invalidate_module_cache_for(step, rank, target_slug)
        return payload

    async def get_module(self, step: int, rank: int, module: str, slug: str | None = None) -> Optional[Dict[str, Any]]:
        target_slug = slug or self._resolve_default_slug(step, rank)
        if target_slug is None:
            return None
        key = (step, rank, target_slug, module)
        cached = self._module_cache.get(key)
        if cached:
            rp = await self.load_rank(step, rank, target_slug)
            if cached.version == rp.version:
                return cached.features
        rp = await self.load_rank(step, rank, target_slug)
        features = self._extract_module(rp.data, module)
        if features is None:
            return None
        payload = ModulePayload(
            step=step,
            rank=rank,
            module=module,
            version=rp.version,
            slug=target_slug,
            features=features,
        )
        self._module_cache.put(key, payload)
        return features

    async def get_modules(
        self,
        step: int,
        rank: int,
        *,
        slug: str | None = None,
        modules: Sequence[str] | None = None,
    ) -> Dict[str, Dict[str, Any]]:
        rp = await self.load_rank(step, rank, slug)
        mmap = self._normalize_payload(rp.data)
        if modules is None:
            return mmap
        return {name: mmap[name] for name in modules if name in mmap}

    # --------------------- helpers ---------------------
    def _next_version(self) -> int:
        with self._version_lock:
            self._version += 1
            return self._version

    def _invalidate_module_cache_for(self, step: int, rank: int, slug: str):
        snapshot = self._module_cache.snapshot()
        for key in list(snapshot.keys()):
            if len(key) != 4:
                continue
            c_step, c_rank, c_slug, _ = key
            if c_step == step and c_rank == rank and c_slug == slug:
                self._module_cache.pop(key)

    def _resolve_default_slug(self, step: int, rank: int) -> Optional[str]:
        if self._default_slug:
            return self._default_slug
        slugs = self.list_slugs(step, rank)
        return slugs[0] if slugs else None

    def _read_json_chunks(self, info: RankFile) -> Any:
        if self._streaming_threshold and ijson and info.size >= self._streaming_threshold:
            streamed = self._read_json_streaming(info.path)
            if streamed is not None:
                return streamed
        buffer = bytearray()
        with open(info.path, "rb") as fp:
            while True:
                chunk = fp.read(self.chunk_size)
                if not chunk:
                    break
                buffer.extend(chunk)
        if not buffer:
            return {}
        data_bytes = bytes(buffer)
        if orjson:
            try:
                return orjson.loads(data_bytes)
            except Exception:
                pass
        def _parse_constant(value: str) -> float:
            if value == "NaN":
                return float("nan")
            if value == "Infinity":
                return float("inf")
            if value == "-Infinity":
                return float("-inf")
            raise ValueError(f"unsupported JSON constant: {value}")
        return json.loads(data_bytes.decode("utf-8"), parse_constant=_parse_constant)

    @staticmethod
    def _read_json_streaming(path: str) -> Any | None:
        if not ijson:
            return None
        root = ModuleFeatureStore._detect_json_root(path)
        if root == "{":
            return ModuleFeatureStore._stream_object(path)
        if root == "[":
            return ModuleFeatureStore._stream_array(path)
        return None

    @staticmethod
    def _detect_json_root(path: str) -> str | None:
        with open(path, "rb") as fp:
            while True:
                c = fp.read(1)
                if not c:
                    return None
                if c in b" \t\r\n":
                    continue
                return c.decode("utf-8", errors="ignore")

    @staticmethod
    def _stream_object(path: str) -> Dict[str, Any] | None:
        if not ijson:
            return None
        try:
            with open(path, "rb") as fp:
                return {k: v for k, v in ijson.kvitems(fp, "")}
        except Exception:
            return None

    @staticmethod
    def _stream_array(path: str) -> List[Any] | None:
        if not ijson:
            return None
        try:
            with open(path, "rb") as fp:
                return [item for item in ijson.items(fp, "item")]
        except Exception:
            return None

    @staticmethod
    def _extract_module(payload: Any, module: str) -> Optional[Dict[str, Any]]:
        mmap = ModuleFeatureStore._normalize_payload(payload)
        return mmap.get(module)

    @staticmethod
    def _normalize_payload(payload: Any) -> Dict[str, Dict[str, Any]]:
        if isinstance(payload, dict):
            return {k: v for k, v in payload.items() if isinstance(v, dict)}
        out: Dict[str, Dict[str, Any]] = {}
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    key = item.get("module") or item.get("name")
                    if key:
                        out[str(key)] = {k: v for k, v in item.items() if k not in {"module", "name"}}
        return out
