"""db_kb — Database Business & Technical Knowledge System Plugin.

Mounts:
1. Catalog read/mutate tools, basic helpers and legacy tools onto both `main`
   (L1) and `sub_registry` (`custom_subagent`) through `ALL_DB_KB_TOOLS`.
2. Dynamic in-memory KBWorkspace summary hook into L1 user context.
3. Dedicated `/api/plugins/db_kb/*` FastAPI routes for the DB-KB WebUI asset panel, topology studio,
   waterfall check, and deterministic lock mutation confirmation.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from yaml import YAMLError

from core.plugin_registry import PluginSpec, register_plugin
from plugins.db_kb.engine import get_kb_workspace
from plugins.db_kb.tools import ALL_DB_KB_TOOLS

router = APIRouter(prefix="/api/plugins/db_kb", tags=["db_kb"])


class SyncRequest(BaseModel):
    catalog_id: str | None = None
    catalog_root: str | None = None
    kb_root: str | None = None


@router.get("/status")
def get_db_kb_status():
    """Return in-memory workspace status for the active v0.2 Catalog."""
    ws = get_kb_workspace()
    from .frontend_routes import with_catalog_fingerprint
    with ws._lock:
        return with_catalog_fingerprint(ws, ws.status_summary())


@router.get("/catalogs")
def list_db_kb_catalogs():
    """List all discovered v0.2 Catalogs and the currently active Catalog."""
    ws = get_kb_workspace()
    from .frontend_routes import with_catalog_fingerprint
    with ws._lock:
        return with_catalog_fingerprint(ws, ws.list_catalogs())


@router.post("/sync")
def sync_db_kb(req: SyncRequest | None = None):
    """Switch or refresh in-memory Catalog / KBWorkspace from disk."""
    ws = get_kb_workspace()
    from .frontend_routes import with_catalog_fingerprint
    with ws._lock:
        # Discovery only validates manifests. A selected bundle can still fail
        # asset validation; keep the previously active HTTP context intact.
        previous = (ws._kb_root, ws.assets, ws.last_synced_at, set(ws._known_catalog_roots))
        try:
            if req:
                root_val = (req.catalog_root or req.kb_root or "").strip()
                cid_val = (req.catalog_id or "").strip()
                if root_val or cid_val:
                    result = ws.switch_catalog(catalog_id=cid_val or None,
                                               catalog_root=root_val or None)
                    return with_catalog_fingerprint(ws, result)
            return with_catalog_fingerprint(ws, ws.sync_from_disk())
        except Exception as exc:
            ws._kb_root, ws.assets, ws.last_synced_at, roots = previous
            ws._known_catalog_roots.clear()
            ws._known_catalog_roots.update(roots)
            if isinstance(exc, KeyError):
                raise HTTPException(404, str(exc)) from exc
            if isinstance(exc, (ValueError, OSError, YAMLError)):
                raise HTTPException(400, {
                    "error_code": "catalog_load_failed",
                    "error": f"Catalog could not be loaded; the previous workspace remains active. {exc}",
                }) from exc
            raise


@router.get("/locks/proposals")
def list_lock_proposals(status: str | None = "pending"):
    """List staged lock modification/unlock proposals awaiting deterministic user confirmation."""
    ws = get_kb_workspace()
    return ws.list_lock_proposals(status=status)


@router.get("/locks/{proposal_id}/diffs")
def get_lock_proposal_diffs(
    proposal_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    expected_diff_fingerprint: str | None = None,
):
    """Read a bounded page of a proposal's complete lock review, without applying it."""
    ws = get_kb_workspace()
    try:
        return ws.get_lock_proposal_diffs(
            proposal_id, offset=offset, limit=limit,
            expected_diff_fingerprint=expected_diff_fingerprint,
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/locks/{proposal_id}/confirm")
def confirm_lock_proposal(proposal_id: str):
    """Deterministically confirm and apply a staged lock modification/unlock proposal."""
    ws = get_kb_workspace()
    try:
        return ws.confirm_lock_proposal(proposal_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/locks/{proposal_id}/reject")
def reject_lock_proposal(proposal_id: str):
    """Deterministically reject a staged lock modification/unlock proposal."""
    ws = get_kb_workspace()
    try:
        return ws.reject_lock_proposal(proposal_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _asset_ws():
    ws = get_kb_workspace()
    try:
        ws._require_assets()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return ws


@router.get("/assets/overview")
def asset_overview():
    return _asset_ws()._require_assets().overview()


@router.get("/assets/search")
def asset_search(q: str = "", domain: str | None = None, kind: str | None = None):
    return _asset_ws().search_assets(q, domain=domain, kind=kind)


@router.get("/assets/nodes/{node_id}")
def asset_node(node_id: str):
    try:
        return _asset_ws().get_asset_node(node_id)
    except KeyError:
        raise HTTPException(404, f"Node '{node_id}' not found")


@router.get("/assets/texts/{text_id}")
def asset_text(text_id: str):
    try:
        return _asset_ws().get_asset_text(text_id)
    except KeyError:
        raise HTTPException(404, f"Text '{text_id}' not found")


@router.get("/assets/pipelines/{node_id}")
def asset_pipeline(node_id: str, offset: int = 0, limit: int = 100, local_id: str | None = None):
    try:
        return _asset_ws().get_asset_pipeline(node_id, offset=offset, limit=limit, local_id=local_id)
    except KeyError as exc:
        raise HTTPException(404, f"Pipeline record not found: {exc}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/assets/pipelines/{node_id}/trace")
def asset_pipeline_trace(node_id: str, source_node_id: str, target_node_id: str,
                         source_version_id: str | None = None, source_field: str | None = None,
                         target_field: str | None = None):
    try:
        return _asset_ws().trace_asset_pipeline(node_id, source_node_id, target_node_id,
                                                source_version_id=source_version_id,
                                                source_field=source_field, target_field=target_field)
    except KeyError as exc:
        raise HTTPException(404, f"Pipeline record not found: {exc}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get('/assets/trace')
def asset_trace(source_node_id: str, target_node_id: str, source_version_id: str | None = None,
                source_field: str | None = None, target_field: str | None = None):
    try:
        return _asset_ws().trace_asset_lineage(source_node_id, target_node_id, source_version_id=source_version_id,
                                              source_field=source_field, target_field=target_field)
    except KeyError as exc:
        raise HTTPException(404, f'Trace identity not found: {exc}')
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/assets/domains/{domain_id}")
def asset_domain(domain_id: str):
    try:
        return _asset_ws().get_asset_domain(domain_id)
    except KeyError:
        raise HTTPException(404, f"Domain '{domain_id}' not found")


@router.get("/assets/sources/{source_version_id}/impacts")
def asset_source_impacts(source_version_id: str):
    try:
        return _asset_ws().get_asset_source_impacts(source_version_id)
    except KeyError:
        raise HTTPException(404, f"Source version '{source_version_id}' not found")


@router.get("/assets/topology")
def asset_topology(domain: str | None = None):
    try:
        return _asset_ws().get_asset_topology(domain=domain)
    except KeyError:
        raise HTTPException(404, f"Domain '{domain}' not found")


@router.get("/assets/waterfall")
def asset_waterfall(
    mode: str = "downstream_cone",
    seed_path: str | None = None,
    domain: str | None = None,
    max_hops: int = 2,
    top_k: int = 5,
):
    seed_paths = [s.strip() for s in seed_path.split(",") if s.strip()] if seed_path else None
    return _asset_ws().waterfall_check(
        mode=mode,
        seed_paths=seed_paths,
        domain=domain,
        max_hops=max_hops,
        top_k=top_k,
    )


def _mount_tools(main_registry, sub_registry) -> list[str]:
    """Mount all db_kb tools onto both main_registry and sub_registry."""
    mounted: list[str] = []
    for name, schema, handler in ALL_DB_KB_TOOLS:
        for reg in (main_registry, sub_registry):
            if reg is not None:
                reg.register(
                    name,
                    schema,
                    handler,
                    toolset="db_kb",
                    override=True,
                )
        mounted.append(name)
    return mounted


def _prompt_hook(session_id: str = "") -> str:
    """Inject a compact in-memory KB status header into L1 context."""
    ws = get_kb_workspace()
    summary = ws.status_summary()
    if summary["asset_format"] == "0.2":
        return (
            "[数据库知识库内存引擎 (db_kb)]\n"
            f"- 当前 Catalog: {summary.get('catalog_id') or 'unknown'} | 知识库路径: {summary['kb_root']}\n"
            f"- 资产格式: 0.2 | 节点: {summary['node_count']} | 关系: {summary['edge_count']} | "
            f"文本: {summary['text_count']} | 来源版本: {summary['source_version_count']} | "
            f"锁定项: {summary.get('locked_count', 0)} | 待决项: {summary.get('open_uncertainty_count', 0)}\n"
            "- 读取与高阶定位规范: 从 db_kb_get_catalog 开始，优先用 3 个高阶工具定位再按需点查/精读：\n"
            "  1) 广域定位 `db_kb_search(query=..., domain_ids=..., asset_kinds=..., search_scopes=..., context_lines=...)`：支持正则OR('A|B')与空格多模式，按域返回资产与命中行坐标；\n"
            "  2) 局部拓扑与血缘 `db_kb_get_lineage_context(targets=[...], direction='both'|'between', to_target=..., include_pipeline_steps=...)`：支持1-5个种子及日期后缀物理表名，融合显式边、pipeline_boundary与同脚本co_script候选，业务实证看 pair_results/paths 的 exact_trace_status（同脚本共现/关联/日期泛化不是实证）；\n"
            "  3) 多脚本逻辑定位 `db_kb_inspect_script(scripts=[...]|target_node=..., construct_types=[...], write_target=..., read_source=..., target_field=..., source_field=...)`：按唯一 version_id 返回步骤大纲与语法逻辑块（含 focus_lines/statement_lines/related_locations，窗口仅编号 numbering_only 不等于已去重），禁止传旧 start_line/keyword；\n"
            "  4) 常规读取与源码复核：按 ID 调用 `db_kb_get_domain/get_node/get_edge/get_text`，按 `abs_path` 与行号调用 `read_file(path, offset, limit)` / `grep` 精读关键 SQL/Python 原文与同版本适用 DDL（行号从1开始，多版本分别核对，partial 时按 next_query 续查）。\n"
            "- 受控修订与核验: 使用 `db_kb_mutate_{node,edge,text,domain,catalog}` 执行事务性增量修改（留意回执中的 `impact_hint` 及下游锁冲突提示，按需调用 `db_kb_waterfall_check`）；"
            "列出可用知识库、切换或重载根目录使用 `db_kb_sync(list_catalogs=true)` 或 `db_kb_sync(kb_root=...)` / `catalog_id` / `catalog_root`"
        )
    return (
        "[数据库知识库内存引擎 (db_kb)]\n"
        f"- 知识库路径: {summary['kb_root']}（当前尚未加载 v0.2 知识资产 Catalog）\n"
        "- 读取方式: 先调用 `db_kb_sync(list_catalogs=true)` 查看可用 Catalog，"
        "或调用 `db_kb_sync(kb_root=...)` / `db_kb_sync(catalog_id=...)` 加载目标知识库"
    )


def _mount_web(app) -> None:
    from .frontend_routes import router as view_router
    app.include_router(router)
    app.include_router(view_router)


def setup_plugin() -> None:
    register_plugin(
        PluginSpec(
            name="db_kb",
            description="Database Business & Technical Knowledge System Plugin",
            mount_tools=_mount_tools,
            prompt_hook=_prompt_hook,
            mount_web=_mount_web,
        )
    )
