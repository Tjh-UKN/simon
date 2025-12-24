from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

try:
    from fastapi import Depends, FastAPI, HTTPException, Query, Response
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, ORJSONResponse
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("fastapi is required to use dashboard.service.routers") from exc

try:  # pragma: no cover - optional acceleration
    import orjson  # type: ignore
except Exception:  # pragma: no cover - optional acceleration
    orjson = None

from ..config import DashboardConfig, load_config, load_config_from_dict
from .api import DashboardService
from .root_cache import RootCacheStore


class ServiceContainer:
    def __init__(self, config: DashboardConfig, cache_store: RootCacheStore | None = None):
        self.config = config
        self.cache_store = cache_store
        self.service = DashboardService(config)

    def refresh(self) -> int:
        changed = self.service.refresh()
        self._record_snapshot()
        return len(changed)

    def update_config(self, patch: Dict[str, Any]) -> DashboardConfig:
        base = self.config
        data: Dict[str, Any] = {
            "root_dir": base.root_dir,
            "path_template": base.path_template,
            "files": list(base.files),
            "separator": base.separator,
            "default_slug": base.default_slug,
            "metadata": dict(base.metadata or {}),
        }
        data.update({k: v for k, v in (patch or {}).items() if v is not None})
        new_cfg = load_config_from_dict(data)
        new_service = DashboardService(new_cfg)
        index_path = Path(new_service.index.index.path)

        if self.cache_store and self.cache_store.is_fresh(new_service.ingest_settings, index_path):
            self.config = new_cfg
            self.service = new_service
            self.cache_store.mark_used(new_service.ingest_settings, index_path)
            return new_cfg

        self.config = new_cfg
        self.service = new_service
        self.service.refresh()
        self._record_snapshot()
        return new_cfg

    def _record_snapshot(self):
        if not self.cache_store:
            return
        settings = self.service.ingest_settings
        index_path = Path(self.service.index.index.path)
        manifest_state = self.service.ingest_state().get("manifest") or {}
        snapshot_version = int(manifest_state.get("snapshot_version") or 0)
        self.cache_store.record(settings, index_path, snapshot_version=snapshot_version)


def create_app(config_path: str | None = None) -> FastAPI:
    cfg = load_config(config_path)
    app = FastAPI(
        title="Simon Dashboard",
        version="2.0.0",
        default_response_class=ORJSONResponse,
    )
    cache_store = RootCacheStore()
    container = ServiceContainer(cfg, cache_store=cache_store)
    app.state.dashboard_container = container
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def get_service() -> DashboardService:
        return container.service

    @app.get("/api/config")
    def read_config() -> Dict[str, Any]:
        cur = container.config
        return {
            "root_dir": cur.root_dir,
            "path_template": cur.path_template,
            "files": cur.files,
            "default_slug": cur.default_slug,
        }

    @app.get("/api/root-cache")
    def read_root_cache() -> Dict[str, Any]:
        entries = cache_store.list_entries() if cache_store else []
        return {"entries": entries}

    @app.post("/api/config/update")
    def update_config(patch: Dict[str, Any]) -> Dict[str, Any]:
        try:
            new_cfg = container.update_config(patch)
        except Exception as exc:  # pragma: no cover
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "config": {
                "root_dir": new_cfg.root_dir,
                "path_template": new_cfg.path_template,
                "files": new_cfg.files,
                "default_slug": new_cfg.default_slug,
            },
        }

    @app.post("/api/reindex")
    def trigger_reindex() -> Dict[str, Any]:
        changed = container.refresh()
        return {"changed": changed}

    @app.get("/api/ingest/state")
    def ingest_state(service: DashboardService = Depends(get_service)) -> Dict[str, Any]:
        return service.ingest_state()

    @app.get("/api/ready")
    def ready(service: DashboardService = Depends(get_service)) -> Dict[str, Any]:
        return service.ingest_state().get("manifest", {})

    @app.get("/api/overview")
    def overview(service: DashboardService = Depends(get_service)) -> Dict[str, Any]:
        steps = service.list_steps()
        ranks_map = {step: service.list_ranks(step) for step in steps}
        stats = service.available_stats()
        modules = service.collect_modules()
        sources = service.collect_slugs()
        return {
            "root_dir": container.config.root_dir,
            "steps": steps,
            "ranks": ranks_map,
            "stats": stats,
            "modules": modules,
            "sources": sources,
        }

    @app.get("/api/steps")
    def list_steps(service: DashboardService = Depends(get_service)) -> List[int]:
        return service.list_steps()

    @app.get("/api/stats")
    def list_stats(service: DashboardService = Depends(get_service)) -> List[str]:
        return service.available_stats()

    @app.get("/api/trend", response_model=None, response_class=ORJSONResponse)
    def trend(
        stat: str = Query(..., description="Statistic key to plot"),
        min_step: int | None = Query(
            None,
            ge=0,
            description="Minimum step (inclusive) to include in the trend.",
        ),
        max_step: int | None = Query(
            None,
            ge=0,
            description="Maximum step (inclusive) to include in the trend.",
        ),
        viewport_min_step: int | None = Query(
            None,
            ge=0,
            description="Optional viewport minimum (in steps) for adaptive sampling.",
        ),
        viewport_max_step: int | None = Query(
            None,
            ge=0,
            description="Optional viewport maximum (in steps) for adaptive sampling.",
        ),
        pixel_width: int | None = Query(
            None,
            ge=0,
            description="Current pixel width of the chart viewport.",
        ),
        points_limit: int | None = Query(
            None,
            ge=1,
            description="Explicit per-series point budget override.",
        ),
        slug: str | None = Query(
            None,
            description="Optional slug to select a specific JSON data source.",
        ),
        hierarchy_path: str | None = Query(
            None,
            description="Hierarchy path for filtering modules. Only modules under this path will be included.",
        ),
        hierarchy_scope: str | None = Query(
            None,
            description="Hierarchy filtering scope: 'descendants' (default) or 'children'.",
        ),
        ranks: List[int] | None = Query(
            None,
            alias="ranks",
            description="Optional list of ranks to include. When omitted all ranks are considered.",
        ),
        node_query: str | None = Query(
            None,
            alias="node_query",
            description="Space-separated keywords to match against full module names before sampling.",
        ),
        offset: int = Query(
            0,
            ge=0,
            description="Starting index for paginated responses.",
        ),
        limit: int | None = Query(
            None,
            ge=1,
            description="Maximum number of series to return per request.",
        ),
        full: bool = Query(
            False,
            description="Return full data without sampling (may be heavy).",
        ),
        service: DashboardService = Depends(get_service),
    ) -> Dict[str, Any]:
        if min_step is not None and max_step is not None and min_step > max_step:
            raise HTTPException(status_code=400, detail="min_step cannot be greater than max_step")
        series, meta = service.module_trend(
            stat,
            min_step=min_step,
            max_step=max_step,
            viewport_min_step=viewport_min_step,
            viewport_max_step=viewport_max_step,
            pixel_width=pixel_width,
            points_limit=points_limit,
            slug=slug,
            hierarchy_path=hierarchy_path,
            hierarchy_scope=hierarchy_scope,
            ranks=ranks,
            module_query=node_query,
            sample=not full,
            limit=limit,
            offset=offset,
        )
        meta = dict(meta)
        if not series:
            meta.setdefault("empty_reason", "no-data")
        payload = {
            "stat": stat,
            "series": [
                {
                    "module": item.module,
                    "rank": item.rank,
                    "slug": item.slug,
                    "points": item.points,
                }
                for item in series
            ],
            "meta": meta,
        }
        if orjson:
            return Response(orjson.dumps(payload), media_type="application/json")
        return payload

    @app.get("/api/heatmap", response_model=None, response_class=ORJSONResponse)
    def heatmap(
        step: int = Query(..., description="Step to inspect"),
        stat: str = Query(..., description="Statistic key to visualise"),
        slug: str | None = Query(
            None,
            description="Optional slug to select a specific JSON data source.",
        ),
        hierarchy_path: str | None = Query(
            None,
            description="Hierarchy path for filtering modules. Only modules under this path will be included.",
        ),
        hierarchy_scope: str | None = Query(
            None,
            description="Hierarchy filtering scope: 'descendants' (default) or 'children'.",
        ),
        ranks: List[int] | None = Query(
            None,
            alias="ranks",
            description="Optional list of ranks to include. When omitted all ranks are considered.",
        ),
        node_query: str | None = Query(
            None,
            alias="node_query",
            description="Space-separated keywords to match against full module names before sampling.",
        ),
        offset: int = Query(
            0,
            ge=0,
            description="Starting index for paginated responses.",
        ),
        limit: int | None = Query(
            None,
            ge=1,
            description="Maximum number of modules to return per request.",
        ),
        full: bool = Query(
            False,
            description="Return full data without sampling (may be heavy).",
        ),
        service: DashboardService = Depends(get_service),
    ) -> Dict[str, Any]:
        ranks, rows, meta = service.heatmap(
            step,
            stat,
            slug=slug,
            hierarchy_path=hierarchy_path,
            hierarchy_scope=hierarchy_scope,
            ranks=ranks,
            module_query=node_query,
            sample=not full,
            limit=limit,
            offset=offset,
        )
        meta = dict(meta)
        if not rows:
            meta.setdefault("empty_reason", "no-data")
        payload = {
            "step": step,
            "stat": stat,
            "ranks": ranks,
            "rows": [
                {
                    "module": row.module,
                    "values": row.values,
                }
                for row in rows
            ],
            "meta": meta,
        }
        if orjson:
            return Response(orjson.dumps(payload), media_type="application/json")
        return payload

    @app.get("/api/hierarchy/children")
    def hierarchy_children(
        step: int = Query(..., description="Step to inspect"),
        parent_path: str | None = Query(
            None,
            description="Parent path in the hierarchy. If not provided, returns root nodes.",
        ),
        slug: str | None = Query(
            None,
            description="Optional slug to select a specific JSON data source.",
        ),
        ranks: List[int] | None = Query(
            None,
            alias="ranks",
            description="Optional list of ranks to include. When omitted all ranks are considered.",
        ),
        service: DashboardService = Depends(get_service),
    ) -> Dict[str, Any]:
        """
        Get child nodes for a given parent path in the hierarchy.
        """
        try:
            nodes = service.get_hierarchy_children(step, parent_path, slug, ranks)
            return {
                "step": step,
                "parent_path": parent_path,
                "slug": slug,
                "ranks": ranks or [],
                "children": [
                    {
                        "name": node.name,
                        "path": node.path,
                        "depth": node.depth,
                        "has_children": node.has_children,
                        "is_leaf": node.is_leaf,
                        "leaf_count": node.leaf_count,
                    }
                    for node in nodes
                ],
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Error building hierarchy: {exc}") from exc

    @app.get("/api/hierarchy/tree")
    def hierarchy_tree(
        step: int = Query(..., description="Step to inspect"),
        slug: str | None = Query(
            None,
            description="Optional slug to select a specific JSON data source.",
        ),
        ranks: List[int] | None = Query(
            None,
            alias="ranks",
            description="Optional list of ranks to include. When omitted all ranks are considered.",
        ),
        service: DashboardService = Depends(get_service),
    ) -> Dict[str, Any]:
        """
        Build a complete hierarchy tree for the given step.
        """
        try:
            tree = service.build_hierarchy_tree(step, slug, ranks)
            return tree
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Error building hierarchy tree: {exc}") from exc

    static_dir = (cfg.metadata or {}).get("static_dir")
    if not static_dir:
        static_dir = os.path.join(os.path.dirname(__file__), "..", "web")
    static_dir = os.path.abspath(os.path.expanduser(static_dir))

    @app.get("/")
    def root():
        index_html = os.path.join(static_dir, "index.html")
        if not os.path.exists(index_html):
            raise HTTPException(status_code=404, detail="index.html not found in static directory")
        return FileResponse(index_html)

    @app.get("/{path:path}")
    def static_files(path: str):
        target = os.path.join(static_dir, path)
        if not os.path.exists(target):
            raise HTTPException(status_code=404, detail="static asset not found")
        return FileResponse(target)

    return app

