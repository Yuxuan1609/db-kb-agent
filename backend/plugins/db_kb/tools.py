"""Standardized tool wrappers for `plugins/db_kb`, mounted to both `main` and `sub_registry`."""
from __future__ import annotations

import json
from typing import Any, Callable

from core.tools.contracts import ToolArgumentError, validate_arguments
from plugins.db_kb.engine import get_kb_workspace
from plugins.db_kb.probes import (
    extract_sql_outline,
    probe_source_directory,
    read_source_document,
)


def _json_out(payload: Any) -> str:
    """Legacy pretty serializer preserved for delivery_audit compatibility."""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _compact_json_out(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _run_tool(schema: dict, fn: Callable[[dict[str, Any]], Any], args: Any = None) -> str:
    payload = {} if args is None else args
    try:
        validate_arguments(schema, payload)
        result = fn(payload)
    except ToolArgumentError as exc:
        result = {"status": "error", **exc.payload}
    except (FileNotFoundError, KeyError) as exc:
        result = {"status": "error", "error_code": "not_found", "error": str(exc)}
    except RuntimeError as exc:
        result = {"status": "error", "error_code": "catalog_unavailable", "error": str(exc)}
    except OSError as exc:
        result = {"status": "error", "error_code": "io_error", "error": str(exc)}
    except ValueError as exc:
        result = {"status": "error", "error_code": "invalid_request", "error": str(exc)}
    return _compact_json_out(result)


# ── Tool 1: db_kb_probe_source ───────────────────────────────────────

SCHEMA_PROBE_SOURCE = {
    "type": "function",
    "function": {
        "name": "db_kb_probe_source",
        "description": (
            "扫描原始开发材料目录：自动识别文件类型、探测文本编码（UTF-8 / GB18030）、"
            "过滤临时锁文件（~$），并通过日期归一化指纹将“按周/按月复制改日期”的同族脚本"
            "聚类为「最新权威主本 (canonical) + 历史快照副本」，防止重复阅读浪费上下文。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "source_dir": {
                    "type": "string",
                    "minLength": 1,
                    "description": "待扫描的本地源材料目录路径",
                },
                "max_files": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "description": "最大扫描文件数（默认 500）",
                },
                "offset": {"type": "integer", "minimum": 0, "description": "从指定记录开始返回（默认 0）"},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 500, "description": "每页主本与重复族的最大条数（默认 100）"},
                "max_output_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 48000,
                    "description": "最大返回 JSON 字符数预算（默认 24000）",
                },
            },
            "required": ["source_dir"],
            "additionalProperties": False,
        },
    },
}


def _probe_source_impl(a: dict[str, Any]) -> dict[str, Any]:
    return probe_source_directory(
        a["source_dir"],
        max_files=a.get("max_files", 500),
        offset=a.get("offset", 0),
        page_size=a.get("page_size", 100),
        max_output_chars=a.get("max_output_chars", 24000),
    )


def handle_probe_source(args: dict | None = None, **kwargs) -> str:
    return _run_tool(SCHEMA_PROBE_SOURCE, _probe_source_impl, args)


# ── Tool 2: db_kb_sql_outline ────────────────────────────────────────

SCHEMA_SQL_OUTLINE = {
    "type": "function",
    "function": {
        "name": "db_kb_sql_outline",
        "description": (
            "提取 SQL 脚本（或伪装成 .txt 的 SQL）的语句级 DAG 骨架大纲与三级表角色清单："
            "返回每条语句的起止行号、操作类型（CREATE/INSERT/DELETE/SELECT）、归一化目标表、"
            "上游依赖表及紧邻注释，并将全脚本涉及的表自动分为 core_target_tables（核心产出表）、"
            "external_upstream_tables（外部上游底座表）与 ephemeral_tmp_tables（过程临时表 _tmp/_temp）。"
            "面对百 KB 级巨型 SQL 时，必须先调用本工具查看骨架，再按行号分段精读。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "SQL 或脚本文档的本地路径",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "从第几条 SQL 语句开始返回（默认 0）",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": "最多返回的 SQL 语句数（默认 120）",
                },
                "max_output_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 48000,
                    "description": "最大返回 JSON 字符数预算（默认 24000）",
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    },
}


def _sql_outline_impl(a: dict[str, Any]) -> dict[str, Any]:
    return extract_sql_outline(
        a["file_path"],
        offset=a.get("offset", 0),
        limit=a.get("limit", 120),
        max_output_chars=a.get("max_output_chars", 24000),
    )


def handle_sql_outline(args: dict | None = None, **kwargs) -> str:
    return _run_tool(SCHEMA_SQL_OUTLINE, _sql_outline_impl, args)


# ── Tool 3: db_kb_read_doc ───────────────────────────────────────────

SCHEMA_READ_DOC = {
    "type": "function",
    "function": {
        "name": "db_kb_read_doc",
        "description": (
            "多格式自适应安全读取器：支持自动识别 UTF-8 / GB18030 编码读取 .sql / .txt / .py（按行号切片），"
            "原生解析 .docx Word 文档（提取正文段落与内部表格为 Markdown），"
            "以及提取 .xlsx / .csv 的工作表名、表头与前 N 行数据样本（防止大文件撑爆上下文）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "目标文件路径（.sql / .txt / .py / .docx / .xlsx / .csv 等）",
                },
                "start_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "文本/SQL 起始行号（默认 1）",
                },
                "end_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "文本/SQL 结束行号（默认 250）",
                },
                "max_rows": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": ".xlsx / .csv 最大采样行数（默认 25）",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 200,
                    "maximum": 48000,
                    "description": "最大返回文本或 JSON 字符数预算（默认 24000）",
                },
                "max_sheets": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": ".xlsx 最大工作表数（默认 20）",
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    },
}


def _read_doc_impl(a: dict[str, Any]) -> dict[str, Any]:
    return read_source_document(
        a["file_path"],
        start_line=a.get("start_line", 1),
        end_line=a.get("end_line", 250),
        max_rows=a.get("max_rows", 25),
        max_chars=a.get("max_chars", 24000),
        max_sheets=a.get("max_sheets", 20),
    )


def handle_read_doc(args: dict | None = None, **kwargs) -> str:
    return _run_tool(SCHEMA_READ_DOC, _read_doc_impl, args)


# ── Tool 4: db_kb_sync ───────────────────────────────────────────────

SCHEMA_SYNC = {
    "type": "function",
    "function": {
        "name": "db_kb_sync",
        "description": (
            "将 v0.2 知识目录 (Catalog) 加载或切换到共享内存工作区（读取 catalog.yaml/kb.yaml、"
            "graph、texts、scripts、sources），或传 list_catalogs=true 列出所有可用 Catalog；"
            "传 catalog_id 或 catalog_root / kb_root 可切换当前激活的 Catalog，返回状态摘要。"
            "加载成功后从 db_kb_get_catalog 开始，用 db_kb_get_domain / db_kb_search 定位，"
            "再用 db_kb_get_node / db_kb_get_edge / db_kb_get_text 按需读取。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "list_catalogs": {
                    "type": "boolean",
                    "description": "可选：设为 true 时仅列出所有已发现的可选 Catalog 及当前激活状态，不切换工作区",
                },
                "catalog_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选：按 Catalog ID 切换知识库（可通过 db_kb_sync(list_catalogs=true) 查询可用列表）",
                },
                "catalog_root": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选：切换 Catalog 根目录路径",
                },
                "kb_root": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选：兼容参数，同 catalog_root",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}


def _sync_impl(a: dict[str, Any]) -> dict[str, Any]:
    ws = get_kb_workspace()
    if a.get("list_catalogs") is True:
        from plugins.db_kb.frontend_catalogs import list_frontend_catalogs
        return list_frontend_catalogs(ws)
    catalog_root = (a.get("catalog_root") or a.get("kb_root") or "").strip()
    catalog_id = (a.get("catalog_id") or "").strip()
    if catalog_root or catalog_id:
        return ws.switch_catalog(
            catalog_id=catalog_id or None,
            catalog_root=catalog_root or None,
        )
    return ws.sync_from_disk()


def handle_sync(args: dict | None = None, **kwargs) -> str:
    return _run_tool(SCHEMA_SYNC, _sync_impl, args)


# ── Tool 10: db_kb_waterfall_check ───────────────────────────────────

SCHEMA_WATERFALL_CHECK = {
    "type": "function",
    "function": {
        "name": "db_kb_waterfall_check",
        "description": (
            "独立的内存反应式图谱「确定性瀑布式 Downstream 核验与水源头诊断」只读工具（与标准写入解耦）：\n"
            "- mode='downstream_cone'：从指定 seed_paths（如刚修改的节点或 node#field.col）出发，"
            "执行横向 1-Hop 关联键校验与纵向血缘拓扑序瀑布推演，返回按 layer_index 排序的 waterfall_review_queue 与 consistency_issues；\n"
            "- mode='headwater_bottlenecks'：按「上游拓扑层级 + 下游瀑布污染锥大小 (waterfall_taint_cone_size)」"
            "找出当前最值得向用户提问或执行离线探查 SQL 的 Top-K 水源头未决瓶颈。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["downstream_cone", "headwater_bottlenecks"],
                    "description": "核验模式：downstream_cone（默认，查下游瀑布波及）或 headwater_bottlenecks（查水源头瓶颈）",
                },
                "seed_paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "mode=downstream_cone 时的起点路径列表（如 ['shipment#field.status']）",
                },
                "domain": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选：仅在指定业务域范围内核验",
                },
                "max_hops": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "mode=downstream_cone 时的最大纵向血缘跳数（默认 2）",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "mode=headwater_bottlenecks 时返回的瓶颈数量上限（默认 5）",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}


def _waterfall_check_impl(a: dict[str, Any]) -> dict[str, Any]:
    ws = get_kb_workspace()
    return ws.waterfall_check(
        mode=a.get("mode", "downstream_cone"),
        seed_paths=a.get("seed_paths"),
        domain=a.get("domain"),
        max_hops=a.get("max_hops", 2),
        top_k=a.get("top_k", 5),
    )


def handle_waterfall_check(args: dict | None = None, **kwargs) -> str:
    return _run_tool(SCHEMA_WATERFALL_CHECK, _waterfall_check_impl, args)


ALL_DB_KB_TOOLS: list[tuple[str, dict, Any]] = [
    ("db_kb_probe_source", SCHEMA_PROBE_SOURCE, handle_probe_source),
    ("db_kb_sql_outline", SCHEMA_SQL_OUTLINE, handle_sql_outline),
    ("db_kb_read_doc", SCHEMA_READ_DOC, handle_read_doc),
    ("db_kb_sync", SCHEMA_SYNC, handle_sync),
    ("db_kb_waterfall_check", SCHEMA_WATERFALL_CHECK, handle_waterfall_check),
]

from .asset_tools import NEW_DB_KB_TOOLS

ALL_DB_KB_TOOLS.extend(NEW_DB_KB_TOOLS)
