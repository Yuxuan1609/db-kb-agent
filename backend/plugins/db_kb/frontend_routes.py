"""Read-only HTTP adapters for the shared Catalog projection and graph view.

The workspace lock covers both snapshot identity and serialization. Business
semantics, pagination, and continuation fingerprints remain owned by the same
read implementations used by Agent tools.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import JSONResponse

from core.tools.contracts import ToolArgumentError
from .asset_projection import StaleCatalogError, asset_fingerprint
from .asset_tools import describe_candidates, invoke_read
from .logical_assets import AmbiguousIdentity

router = APIRouter(prefix="/api/plugins/db_kb/view", tags=["db_kb_view"])


def with_catalog_fingerprint(workspace, payload):
    """Call while holding the workspace lock; empty workspaces have no snapshot."""
    return {**payload, "catalog_fingerprint": (
        asset_fingerprint(workspace.assets) if workspace.assets is not None else None
    )}


def _snapshot(operation: Callable[[Any], dict]):
    # Resolve through the plugin so all HTTP routes share its workspace binding.
    from . import get_kb_workspace
    workspace = get_kb_workspace()
    with workspace._lock:
        try:
            assets = workspace._require_assets()
            return JSONResponse(operation(assets))
        except StaleCatalogError as exc:
            raise HTTPException(409, {"error_code": "stale_catalog", "error": str(exc)}) from exc
        except AmbiguousIdentity as exc:
            raise HTTPException(400, {"error_code": "ambiguous_identity", "error": str(exc),
                                     "candidates": describe_candidates(assets, exc.candidates)}) from exc
        except ToolArgumentError as exc:
            raise HTTPException(400, exc.payload) from exc
        except KeyError as exc:
            raise HTTPException(404, {"error_code": "not_found", "error": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(409, {"error_code": "catalog_unavailable", "error": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(400, {"error_code": "invalid_request", "error": str(exc)}) from exc


def _read(kind, **args):
    payload = {key: value for key, value in args.items() if value is not None}
    return _snapshot(lambda assets: invoke_read(f"db_kb_get_{kind}", assets, payload))


@router.get("/catalog")
def catalog(top_n: int = Query(5, ge=0, le=20), include_meta: bool = True,
            expected_catalog_fingerprint: str | None = None):
    return _read("catalog", top_n=top_n, include_meta=include_meta,
                 expected_catalog_fingerprint=expected_catalog_fingerprint)


@router.get("/catalogs")
def catalogs():
    """List selectable manifests without loading every Catalog into memory."""
    from . import get_kb_workspace
    from .frontend_catalogs import list_frontend_catalogs
    return list_frontend_catalogs(get_kb_workspace())


@router.get("/domain/{domain_id}")
def domain(domain_id: str, role_filter: str = "all", section: str = "all",
           offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
           expected_catalog_fingerprint: str | None = None):
    return _read("domain", domain_id=domain_id, role_filter=role_filter, section=section,
                 offset=offset, limit=limit, expected_catalog_fingerprint=expected_catalog_fingerprint)


@router.get("/node/{target}")
def node(target: str, local_id: str | None = None, field_id: str | None = None,
         include_evidence_locators: bool = False, section: str = "all",
         offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
         expected_catalog_fingerprint: str | None = None):
    return _read("node", target=target, local_id=local_id, field_id=field_id,
                 include_evidence_locators=include_evidence_locators, section=section,
                 offset=offset, limit=limit, expected_catalog_fingerprint=expected_catalog_fingerprint)


@router.get("/edge/{edge_id}")
def edge(edge_id: str, include_evidence_locators: bool = False, section: str = "all",
         offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
         expected_catalog_fingerprint: str | None = None):
    return _read("edge", edge_id=edge_id, include_evidence_locators=include_evidence_locators,
                 section=section, offset=offset, limit=limit,
                 expected_catalog_fingerprint=expected_catalog_fingerprint)


@router.get("/text/{text_id}")
def text(text_id: str, include_raw_preview: bool = False, section: str = "all",
         offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
         body_offset: int = Query(0, ge=0), body_limit: int = Query(8000, ge=1, le=50000),
         expected_catalog_fingerprint: str | None = None):
    return _read("text", text_id=text_id, include_raw_preview=include_raw_preview, section=section,
                 offset=offset, limit=limit, body_offset=body_offset, body_limit=body_limit,
                 expected_catalog_fingerprint=expected_catalog_fingerprint)


@router.get("/graph")
def graph(domain: str | None = None,
          focus_node_ids: list[str] | None = Query(None),
          pinned_node_ids: list[str] | None = Query(None),
          expected_catalog_fingerprint: str | None = None):
    from .graph_view import build_graph_view
    return _snapshot(lambda assets: build_graph_view(
        assets, domain=domain, focus_node_ids=focus_node_ids, pinned_node_ids=pinned_node_ids,
        expected_catalog_fingerprint=expected_catalog_fingerprint))


def _checked_fingerprint(assets, expected: str | None) -> str:
    fp = asset_fingerprint(assets)
    if expected is not None and expected != fp:
        raise StaleCatalogError("Catalog changed; refresh the view")
    return fp


@router.post("/search")
def search(arguments: dict = Body(...)):
    """Expose the complete existing v2 search contract, including continuations."""
    def read(assets):
        _checked_fingerprint(assets, arguments.get("expected_catalog_fingerprint"))
        return invoke_read("db_kb_search", assets, arguments)
    return _snapshot(read)


@router.get("/sources/{source_version_id}/impacts")
def source_impacts(source_version_id: str, expected_catalog_fingerprint: str | None = None):
    """Inspect nodes/edges/claims citing a given source version."""
    def read(assets):
        fp = _checked_fingerprint(assets, expected_catalog_fingerprint)
        return {**assets.source_impacts(source_version_id), "catalog_fingerprint": fp}
    return _snapshot(read)


@router.get("/waterfall")
def waterfall(
    mode: str = "downstream_cone",
    seed_path: str | None = None,
    domain: str | None = None,
    max_hops: int = Query(2, ge=1, le=10),
    top_k: int = Query(5, ge=1, le=100),
    expected_catalog_fingerprint: str | None = None,
):
    """Run deterministic downstream-cone or headwater-bottleneck checks against the active snapshot."""
    from .reactive_graph import run_waterfall_check
    if mode not in {"downstream_cone", "headwater_bottlenecks"}:
        raise HTTPException(400, {"error_code": "invalid_request", "error": f"Unsupported waterfall mode: {mode}"})
    seed_paths = [s.strip() for s in seed_path.split(",") if s.strip()] if seed_path else None

    def read(assets):
        fp = _checked_fingerprint(assets, expected_catalog_fingerprint)
        return {
            **run_waterfall_check(
                assets,
                mode=mode,
                seed_paths=seed_paths,
                domain=domain,
                max_hops=max_hops,
                top_k=top_k,
            ),
            "catalog_fingerprint": fp,
        }
    return _snapshot(read)
