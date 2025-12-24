# -*- coding: utf-8 -*-
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


@dataclass(frozen=True)
class DashboardConfig:
    """
    Top-level dashboard configuration.

    Attributes
    ----------
    root_dir:
        Absolute or relative directory containing the training outputs.
    path_template:
        Directory layout template, e.g. "{step}/{rank}/" or "{rank}/{step}/{micro_step}/".
    files:
        List of JSON filenames to consider at the leaf level. Empty -> include all *.json except prefixed with '_'.
    separator:
        Separator used when splitting module names into hierarchy tokens.
    default_slug:
        Preferred JSON slug (filename without extension). When absent the service auto-selects.
    metadata:
        Extra opaque metadata consumer components can use (e.g., UI preferences).
    """

    root_dir: str
    path_template: str = "{step}/{rank}/"
    files: List[str] = field(default_factory=list)
    separator: str = "."
    default_slug: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def default(base_dir: Optional[Path] = None) -> "DashboardConfig":
        base = Path(base_dir) if base_dir else Path.cwd()
        root = (base / "outputs").expanduser().resolve()
        return DashboardConfig(
            root_dir=str(root),
            path_template="{step}/{rank}/",
            files=[],
            separator=".",
            default_slug=None,
            metadata={},
        )

    @staticmethod
    def from_mapping(data: Dict[str, Any], *, base_dir: Optional[Path] = None) -> "DashboardConfig":
        def _abs_path(value: Optional[str]) -> str:
            if not value:
                return ""
            if base_dir and not Path(value).is_absolute():
                return str((base_dir / value).resolve())
            return str(Path(value).expanduser().resolve())

        root = data.get("root_dir")
        if root:
            root_dir = _abs_path(root)
        else:
            root_dir = DashboardConfig.default(base_dir).root_dir
        template = str(data.get("path_template") or "{step}/{rank}/")
        files = list(data.get("files") or [])
        separator = str(data.get("separator") or ".") or "."
        default_slug = data.get("default_slug") or None
        meta = dict(data.get("metadata") or {})

        return DashboardConfig(
            root_dir=root_dir,
            path_template=template,
            files=files,
            separator=separator,
            default_slug=default_slug,
            metadata=meta,
        )

    @staticmethod
    def load(path: str | Path) -> "DashboardConfig":
        target = Path(path).expanduser().resolve()
        text = target.read_text(encoding="utf-8")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid dashboard config JSON: {exc}") from exc
        return DashboardConfig.from_mapping(data, base_dir=target.parent)


def normalize_candidate_paths(
    root_dir: str,
    path_template: str,
    files: Sequence[str],
    *,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Return normalized arguments for the data parser, ensuring that directories are absolute.
    """

    base = base_dir or Path.cwd()
    root = Path(root_dir)
    if not root.is_absolute():
        root = (base / root).resolve()
    return {
        "root_dir": str(root),
        "path_template": path_template,
        "files": list(files),
    }
