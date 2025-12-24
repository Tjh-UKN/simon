# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .scanner import DataSlice, TemplateScanner


@dataclass(frozen=True)
class RankFile:
    step: int
    rank: int
    slug: str
    path: str
    mtime: float
    size: int
    micro_step: int | None = None


class JsonIndex:
    """
    Lightweight persistent index stored under root_dir/.simon_dashboard_index.json
    """

    def __init__(self, root_dir: str, filename: str = ".simon_dashboard_index.json"):
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.path = self.root_dir / filename
        self._lock = threading.RLock()
        self._entries: Dict[Tuple[int, int, str], RankFile] = {}

    def load(self):
        with self._lock:
            try:
                blob = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                blob = {"entries": []}
            entries: Dict[Tuple[int, int, str], RankFile] = {}
            for item in blob.get("entries", []):
                try:
                    key = (int(item["step"]), int(item["rank"]), str(item["slug"]))
                    entries[key] = RankFile(
                        step=int(item["step"]),
                        rank=int(item["rank"]),
                        slug=str(item["slug"]),
                        path=str(item["path"]),
                        mtime=float(item["mtime"]),
                        size=int(item["size"]),
                        micro_step=int(item["micro_step"]) if item.get("micro_step") is not None else None,
                    )
                except Exception:
                    continue
            self._entries = entries

    def save(self):
        with self._lock:
            payload = {
                "entries": [
                    {
                        "step": step,
                        "rank": rank,
                        "slug": slug,
                        "path": rf.path,
                        "mtime": rf.mtime,
                        "size": rf.size,
                        "micro_step": rf.micro_step,
                    }
                    for (step, rank, slug), rf in sorted(self._entries.items())
                ]
            }
            self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def set(self, rf: RankFile):
        with self._lock:
            self._entries[(rf.step, rf.rank, rf.slug)] = rf

    def replace_all(self, entries: Dict[Tuple[int, int, str], RankFile]):
        with self._lock:
            self._entries = dict(entries)

    def get(self, step: int, rank: int, slug: str) -> Optional[RankFile]:
        with self._lock:
            return self._entries.get((step, rank, slug))

    def list_steps(self) -> List[int]:
        with self._lock:
            return sorted({step for (step, _rank, _slug) in self._entries.keys()})

    def list_ranks(self, step: int) -> List[int]:
        with self._lock:
            return sorted({rank for (st, rank, _slug) in self._entries.keys() if st == step})

    def list_slugs(self, step: int, rank: int) -> List[str]:
        with self._lock:
            return sorted({slug for (st, rk, slug) in self._entries.keys() if st == step and rk == rank})

    def snapshot(self) -> Dict[Tuple[int, int, str], RankFile]:
        with self._lock:
            return dict(self._entries)


class IndexStore:
    """
    Combines TemplateScanner with JsonIndex to provide durable indexing and incremental refresh.
    """

    def __init__(
        self,
        root_dir: str,
        *,
        path_template: str,
        files: Iterable[str] | None = None,
        index_name: str = ".simon_dashboard_index.json",
    ):
        self.scanner = TemplateScanner(root_dir, path_template=path_template, files=list(files or []))
        self.index = JsonIndex(root_dir, filename=index_name)
        self._lock = threading.RLock()
        self.index.load()

    def refresh(self) -> List[Tuple[int, int, str]]:
        changed: List[Tuple[int, int, str]] = []
        with self._lock:
            existing = self.index.snapshot()
            new_entries: Dict[Tuple[int, int, str], RankFile] = {}
            for slice_info in self.scanner.iter_slices():
                rf = self._slice_to_rank_file(slice_info)
                key = (rf.step, rf.rank, rf.slug)
                new_entries[key] = rf
                prev = existing.get(key)
                if prev is None or prev.mtime != rf.mtime or prev.size != rf.size or prev.path != rf.path:
                    changed.append(key)
            removed = set(existing.keys()) - set(new_entries.keys())
            if removed:
                changed.extend(list(removed))
            self.index.replace_all(new_entries)
            self.index.save()
        return changed

    def iter_rank_files(self) -> Iterator[RankFile]:
        with self._lock:
            yield from self.index.snapshot().values()

    def list_steps(self) -> List[int]:
        return self.index.list_steps()

    def list_ranks(self, step: int) -> List[int]:
        return self.index.list_ranks(step)

    def list_slugs(self, step: int, rank: int) -> List[str]:
        return self.index.list_slugs(step, rank)

    def get(self, step: int, rank: int, slug: str) -> RankFile | None:
        return self.index.get(step, rank, slug)

    @staticmethod
    def _slice_to_rank_file(data: DataSlice) -> RankFile:
        return RankFile(
            step=data.step,
            rank=data.rank,
            slug=data.slug,
            path=data.path,
            mtime=data.mtime,
            size=data.size,
            micro_step=data.micro_step,
        )
