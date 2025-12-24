# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Sequence, Tuple

__all__ = [
    "StatSpec",
    "STAT_SPECS",
    "STAT_NAMES",
    "STAT_COLUMNS",
    "canonical_stat_name",
    "stat_column",
    "stat_specs",
]


@dataclass(frozen=True)
class StatSpec:
    """
    Canonical statistic definition used by ingestion and API layers.
    """

    name: str
    column: str
    aliases: Tuple[str, ...] = ()


STAT_SPECS: Tuple[StatSpec, ...] = (
    StatSpec(name="max", column="v_max", aliases=("vmax", "v-max", "v.max", "v_max")),
    StatSpec(name="min", column="v_min", aliases=("vmin", "v-min", "v.min", "v_min")),
    StatSpec(name="norm", column="v_norm", aliases=("vnorm", "v-norm", "v.norm", "v_norm")),
    StatSpec(name="mean", column="v_mean", aliases=("vmean", "v-mean", "v.mean", "v_mean")),
    StatSpec(name="std", column="v_std", aliases=("vstd", "v-std", "v.std", "v_std", "stddev", "stdev")),
)

STAT_NAMES: Tuple[str, ...] = tuple(spec.name for spec in STAT_SPECS)
STAT_COLUMNS: Tuple[str, ...] = tuple(spec.column for spec in STAT_SPECS)


def stat_specs() -> Sequence[StatSpec]:
    return STAT_SPECS


def _normalize_alias(value: str) -> str:
    normalized = value.strip().lower()
    for ch in (".", "-", " "):
        normalized = normalized.replace(ch, "_")
    return normalized


_ALIAS_TO_SPEC: Dict[str, StatSpec] = {}
for spec in STAT_SPECS:
    aliases = set(spec.aliases)
    aliases.add(spec.name)
    aliases.add(spec.column)
    for alias in aliases:
        _ALIAS_TO_SPEC[_normalize_alias(alias)] = spec


def _resolve_spec(key: str | None) -> StatSpec | None:
    if not key:
        return None
    return _ALIAS_TO_SPEC.get(_normalize_alias(str(key)))


def canonical_stat_name(key: str | None) -> str | None:
    spec = _resolve_spec(key)
    return spec.name if spec else None


def stat_column(key: str | None) -> str | None:
    spec = _resolve_spec(key)
    return spec.column if spec else None
