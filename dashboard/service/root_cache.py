# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import shutil
import threading
import time
from dataclasses import dataclass
from hashlib import sha1
from pathlib import Path
from typing import Dict, List, Optional

from ..ingest.config import IngestSettings


@dataclass(slots=True)
class FileSnapshot:
    size: int
    mtime_ns: int

    @staticmethod
    def from_path(path: Path) -> "FileSnapshot | None":
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))
        return FileSnapshot(size=int(stat.st_size), mtime_ns=int(mtime_ns))

    def to_dict(self) -> Dict[str, int]:
        return {"size": self.size, "mtime_ns": self.mtime_ns}

    @staticmethod
    def from_dict(data: Dict[str, int]) -> "FileSnapshot":
        return FileSnapshot(size=int(data["size"]), mtime_ns=int(data["mtime_ns"]))

    def matches_path(self, path: Path) -> bool:
        current = FileSnapshot.from_path(path)
        if current is None:
            return False
        return current.size == self.size and current.mtime_ns == self.mtime_ns


@dataclass(slots=True)
class RootCacheEntry:
    key: str
    root_dir: str
    path_template: str
    files: List[str]
    manifest_name: str
    index_filename: str
    snapshot_version: int
    last_refreshed: float
    manifest: FileSnapshot | None
    index: FileSnapshot | None

    def to_dict(self) -> Dict[str, object]:
        return {
            "key": self.key,
            "root_dir": self.root_dir,
            "path_template": self.path_template,
            "files": list(self.files),
            "manifest_name": self.manifest_name,
            "index_filename": self.index_filename,
            "snapshot_version": self.snapshot_version,
            "last_refreshed": self.last_refreshed,
            "manifest": self.manifest.to_dict() if self.manifest else None,
            "index": self.index.to_dict() if self.index else None,
        }

    @staticmethod
    def from_dict(data: Dict[str, object]) -> "RootCacheEntry":
        manifest = data.get("manifest")
        index = data.get("index")
        return RootCacheEntry(
            key=str(data["key"]),
            root_dir=str(data["root_dir"]),
            path_template=str(data.get("path_template") or "{step}/{rank}/"),
            files=list(data.get("files") or []),
            manifest_name=str(data.get("manifest_name") or ".simon_dashboard_manifest.json"),
            index_filename=str(data.get("index_filename") or ".simon_dashboard_index.json"),
            snapshot_version=int(data.get("snapshot_version") or 0),
            last_refreshed=float(data.get("last_refreshed") or 0.0),
            manifest=FileSnapshot.from_dict(manifest) if isinstance(manifest, dict) else None,
            index=FileSnapshot.from_dict(index) if isinstance(index, dict) else None,
        )

    def manifest_path(self) -> Path:
        return Path(self.root_dir) / self.manifest_name

    def index_path(self) -> Path:
        return Path(self.root_dir) / self.index_filename

    def status(self) -> str:
        manifest_path = self.manifest_path()
        index_path = self.index_path()
        if self.manifest is None or self.index is None:
            return "missing"
        if not manifest_path.exists() or not index_path.exists():
            return "missing"
        if self.manifest.matches_path(manifest_path) and self.index.matches_path(index_path):
            return "fresh"
        return "stale"


class RootCacheStore:
    """
    Lightweight registry that keeps per-root snapshots of manifest + index metadata.
    """

    def __init__(self, base_dir: str | Path | None = None):
        default_dir = Path.home() / ".simon_dashboard_cache"
        self.base_dir = Path(base_dir).expanduser().resolve() if base_dir else default_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.base_dir / "root_cache.json"
        self._lock = threading.RLock()
        self._entries: Dict[str, RootCacheEntry] = self._load()

    # ------------------------------------------------------------------
    def _load(self) -> Dict[str, RootCacheEntry]:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            return {}
        entries: Dict[str, RootCacheEntry] = {}
        for item in data.get("entries", []):
            try:
                entry = RootCacheEntry.from_dict(item)
                entries[entry.key] = entry
            except Exception:
                continue
        return entries

    def _save(self):
        payload = {"entries": [entry.to_dict() for entry in self._entries.values()]}
        self.meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _make_key(self, settings: IngestSettings, index_path: Path) -> str:
        payload = "|".join(
            [
                Path(settings.root_dir).expanduser().resolve().as_posix(),
                settings.path_template,
                ",".join(sorted(str(f) for f in settings.files)),
                settings.manifest_name,
                index_path.name,
            ]
        )
        return sha1(payload.encode("utf-8")).hexdigest()

    def list_entries(self) -> List[Dict[str, object]]:
        with self._lock:
            items = []
            for entry in self._entries.values():
                items.append(
                    {
                        "key": entry.key,
                        "root_dir": entry.root_dir,
                        "path_template": entry.path_template,
                        "files": list(entry.files),
                        "snapshot_version": entry.snapshot_version,
                        "last_refreshed": entry.last_refreshed,
                        "status": entry.status(),
                    }
                )
            return items

    def record(
        self,
        settings: IngestSettings,
        index_path: Path,
        *,
        snapshot_version: int,
    ) -> RootCacheEntry:
        manifest_snapshot = FileSnapshot.from_path(settings.manifest_path)
        index_snapshot = FileSnapshot.from_path(index_path)
        key = self._make_key(settings, index_path)
        entry = RootCacheEntry(
            key=key,
            root_dir=settings.root_dir,
            path_template=settings.path_template,
            files=list(settings.files),
            manifest_name=settings.manifest_name,
            index_filename=index_path.name,
            snapshot_version=snapshot_version,
            last_refreshed=time.time(),
            manifest=manifest_snapshot,
            index=index_snapshot,
        )
        with self._lock:
            self._entries[key] = entry
            self._save()
        self._mirror_files(entry, settings.manifest_path, index_path)
        return entry

    def mark_used(self, settings: IngestSettings, index_path: Path):
        key = self._make_key(settings, index_path)
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return
            entry.last_refreshed = time.time()
            self._save()

    def lookup(self, settings: IngestSettings, index_path: Path) -> Optional[RootCacheEntry]:
        key = self._make_key(settings, index_path)
        with self._lock:
            return self._entries.get(key)

    def is_fresh(self, settings: IngestSettings, index_path: Path) -> bool:
        entry = self.lookup(settings, index_path)
        if not entry:
            return False
        return entry.status() == "fresh"

    def _mirror_files(self, entry: RootCacheEntry, manifest_path: Path, index_path: Path):
        target = self.base_dir / entry.key
        target.mkdir(parents=True, exist_ok=True)
        manifest_target = target / "manifest.json"
        index_target = target / "index.json"
        try:
            if manifest_path.exists():
                shutil.copy2(manifest_path, manifest_target)
        except OSError:
            pass
        try:
            if index_path.exists():
                shutil.copy2(index_path, index_target)
        except OSError:
            pass
