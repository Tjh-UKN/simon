# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class DataSlice:
    """
    Represents a discovered JSON shard on disk.
    """

    step: int
    rank: int
    slug: str
    path: str
    mtime: float
    size: int
    micro_step: Optional[int] = None


class TemplateScanner:
    """
    Walk directories according to a template like "{step}/{rank}/" or
    "{rank}/{step}/{micro_step}/".

    Named segments:
        - step
        - rank
        - micro_step (optional, not currently indexed but returned in DataSlice)
        - static text (treated as literal subdirectory name)
    """

    STEP_PATTERN = re.compile(r"(\d+)$")
    RANK_PATTERN = re.compile(r"(\d+)$")
    MICRO_PATTERN = re.compile(r"(\d+)$")

    def __init__(self, root_dir: str, *, path_template: str, files: Sequence[str] | None = None):
        self.root_dir = os.path.abspath(root_dir)
        self.levels = self._parse_levels(path_template)
        self.files = list(files or [])

    @staticmethod
    def _parse_levels(tpl: str) -> List[str]:
        parts = [p.strip() for p in tpl.strip("/").split("/") if p.strip()]
        out: List[str] = []
        for p in parts:
            if p.startswith("{") and p.endswith("}"):
                name = p[1:-1].strip()
                out.append(name)
            else:
                out.append(p)
        return out

    def iter_slices(self) -> Iterator[DataSlice]:
        for leaf_path, meta in self._iter_leaves():
            step = meta.get("step")
            rank = meta.get("rank")
            micro = meta.get("micro_step")
            if step is None or rank is None:
                continue
            for slug, path, st in self._iter_json_files(leaf_path):
                yield DataSlice(
                    step=step,
                    rank=rank,
                    slug=slug,
                    path=path,
                    mtime=st.st_mtime,
                    size=st.st_size,
                    micro_step=micro,
                )

    def _iter_leaves(self) -> Iterable[Tuple[str, Dict[str, int]]]:
        def _iter_dirs(path: str):
            try:
                with os.scandir(path) as it:
                    for e in it:
                        if e.is_dir():
                            yield e
            except FileNotFoundError:
                return

        def _parse_num(name: str, pattern: re.Pattern[str]) -> Optional[int]:
            m = pattern.search(name)
            if not m:
                return None
            try:
                return int(m.group(1))
            except ValueError:
                return None

        def walk(path: str, idx: int, acc: Dict[str, int]):
            if idx >= len(self.levels):
                yield (path, dict(acc))
                return
            level = self.levels[idx]
            if level in {"step", "rank", "micro_step"}:
                pattern = (
                    self.STEP_PATTERN
                    if level == "step"
                    else (self.RANK_PATTERN if level == "rank" else self.MICRO_PATTERN)
                )
                for entry in sorted(_iter_dirs(path), key=lambda e: e.name):
                    value = _parse_num(entry.name, pattern)
                    if value is None:
                        continue
                    next_acc = dict(acc)
                    next_acc[level] = value
                    yield from walk(entry.path, idx + 1, next_acc)
            else:
                for entry in sorted(_iter_dirs(path), key=lambda e: e.name):
                    if entry.name != level:
                        continue
                    yield from walk(entry.path, idx + 1, dict(acc))

        yield from walk(self.root_dir, 0, {})

    def _iter_json_files(self, dir_path: str) -> Iterable[Tuple[str, str, os.stat_result]]:
        whitelist = set(self.files or [])
        try:
            with os.scandir(dir_path) as it:
                for e in it:
                    if not e.is_file():
                        continue
                    if not e.name.endswith(".json"):
                        continue
                    if e.name.startswith("_"):
                        continue
                    if whitelist and e.name not in whitelist:
                        continue
                    slug = os.path.splitext(e.name)[0]
                    st = os.stat(e.path)
                    yield slug, e.path, st
        except FileNotFoundError:
            return
