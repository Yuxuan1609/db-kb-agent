"""Contract, error-envelope, and output-bound tests across all 20 mounted plugin tools."""
from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

import pytest

from core.plugin_registry import get_plugin_tool_names
from core.tools import register_all_tools
from core.tools.custom_subagent import _ensure_sub_tools
from core.tools.registry import ToolRegistry
from core.tools.sub_registry import sub_registry
from plugins.db_kb.engine import KBWorkspace
from test_catalog_files import register_script

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _xlsx_bytes(sheet_names: list[str], rows_per_sheet: int = 8) -> bytes:
    sheets_xml = "".join(f'<sheet name="{name}"/>' for name in sheet_names)
    workbook = f'<workbook xmlns="{_MAIN_NS}"><sheets>{sheets_xml}</sheets></workbook>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        for idx, _ in enumerate(sheet_names, 1):
            rows = "".join(
                f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>row_{idx}_{r}_' + ("x" * 30) + "</t></is></c></row>"
                for r in range(1, rows_per_sheet + 1)
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", f'<worksheet xmlns="{_MAIN_NS}"><sheetData>{rows}</sheetData></worksheet>')
    return buf.getvalue()


@pytest.fixture
def mounted_env(asset_root, tmp_path, monkeypatch):
    # Register a real script asset so db_kb_inspect_script can inspect genuine SQL statements.
    script_meta = register_script(
        asset_root,
        "-- dispatch rebuild\nCREATE TABLE ops.daily_dispatch AS\nSELECT id FROM ops.shipment;\n",
    )

    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.tools.get_kb_workspace", lambda: ws)
    monkeypatch.setattr("plugins.db_kb.asset_tools.get_kb_workspace", lambda: ws)
    monkeypatch.setattr("plugins.catalog_builder.service.get_paths", lambda: {"data_dir": tmp_path / "data"})

    main_reg = ToolRegistry()
    register_all_tools(main_reg)
    _ensure_sub_tools()
    return main_reg, ws, asset_root, tmp_path, script_meta["text_id"]


def _dispatch_json(registry: ToolRegistry, name: str, args: dict) -> tuple[str, dict]:
    raw = registry.dispatch(name, args)
    return raw, json.loads(raw)


def test_all_twenty_plugin_tools_registered_with_strict_schemas(mounted_env):
    main_reg, _, _, _, _ = mounted_env
    names = sorted(get_plugin_tool_names())
    assert len(names) == 20
    for name in names:
        assert main_reg.base_entry(name) is not None
        assert sub_registry.base_entry(name) is not None
        schema = main_reg.base_entry(name).schema
        params = schema["function"]["parameters"]
        assert "properties" in params
        if name not in {"db_kb_search", "db_kb_inspect_script", "db_kb_get_lineage_context"}:
            assert params.get("additionalProperties") is False


@pytest.mark.parametrize("name,base_args", [
    ("db_kb_probe_source", {"source_dir": "."}),
    ("db_kb_sql_outline", {"file_path": "a.sql"}),
    ("db_kb_read_doc", {"file_path": "a.sql"}),
    ("db_kb_sync", {}),
    ("db_kb_waterfall_check", {}),
    ("db_kb_get_catalog", {}),
    ("db_kb_get_domain", {"domain_id": "dispatch"}),
    ("db_kb_get_node", {"target": "shipment"}),
    ("db_kb_get_edge", {"edge_id": "lineage-shipment"}),
    ("db_kb_get_text", {"text_id": "metric"}),
    ("db_kb_search", {"query": "dispatch"}),
    ("db_kb_get_lineage_context", {"target": "shipment"}),
    ("db_kb_inspect_script", {"target": "daily_dispatch"}),
    ("db_kb_mutate_catalog", {"action": "refresh_views"}),
    ("db_kb_mutate_domain", {"action": "upsert", "domain_id": "dispatch"}),
    ("db_kb_mutate_node", {"action": "upsert", "node_id": "shipment"}),
    ("db_kb_mutate_edge", {"action": "upsert", "edge_id": "lineage-shipment"}),
    ("db_kb_mutate_text", {"action": "upsert", "text_id": "metric"}),
    ("catalog_builder", {"source_dir": "."}),
    ("catalog_finalize", {"workspace_dir": "ws", "action": "inspect"}),
])
def test_all_twenty_tools_reject_unknown_arguments_cleanly(mounted_env, name, base_args):
    main_reg, _, _, _, _ = mounted_env
    _, data = _dispatch_json(main_reg, name, {**base_args, "unexpected_extra_param": 123})
    assert data.get("error_code") in {"invalid_argument", "invalid_arguments"}, (name, data)


def test_tools_reject_bool_integer_coercion_and_invalid_bounds(mounted_env):
    main_reg, _, asset_root, _, _ = mounted_env
    sql_path = str(asset_root / "texts" / "metric.md")
    for name, bad_args in (
        ("db_kb_probe_source", {"source_dir": str(asset_root), "max_files": True}),
        ("db_kb_sql_outline", {"file_path": sql_path, "limit": False}),
        ("db_kb_read_doc", {"file_path": sql_path, "start_line": 0}),
        ("db_kb_waterfall_check", {"mode": "headwater_bottlenecks", "top_k": True}),
        ("catalog_builder", {"source_dir": str(asset_root), "max_local_tasks": True}),
        ("catalog_finalize", {"workspace_dir": str(asset_root), "action": "inspect", "limit": 999}),
    ):
        _, data = _dispatch_json(main_reg, name, bad_args)
        assert data.get("error_code") == "invalid_argument", (name, data)


def test_happy_path_minimal_calls_across_all_twenty_tools(mounted_env):
    main_reg, _, asset_root, tmp_path, script_text_id = mounted_env
    raw_src = tmp_path / "raw_src"
    raw_src.mkdir()
    sql_file = raw_src / "etl_20260801.sql"
    sql_file.write_text(
        "-- build stage and daily target\n"
        "CREATE TABLE dw.stage_orders AS SELECT id FROM ods.orders;\n"
        "CREATE TABLE dw.daily_orders AS SELECT id FROM dw.stage_orders;\n",
        encoding="utf-8",
    )
    builder_ws = tmp_path / "builder_ws"

    checks = [
        ("db_kb_sync", {}),
        ("db_kb_sync", {"list_catalogs": True}),
        ("db_kb_probe_source", {"source_dir": str(raw_src)}),
        ("db_kb_sql_outline", {"file_path": str(sql_file)}),
        ("db_kb_read_doc", {"file_path": str(sql_file)}),
        ("db_kb_waterfall_check", {"mode": "headwater_bottlenecks", "top_k": 3}),
        ("db_kb_get_catalog", {}),
        ("db_kb_get_domain", {"domain_id": "dispatch"}),
        ("db_kb_get_node", {"target": "shipment"}),
        ("db_kb_get_edge", {"edge_id": "lineage-shipment"}),
        ("db_kb_get_text", {"text_id": "metric"}),
        ("db_kb_search", {"query": "发运"}),
        ("db_kb_get_lineage_context", {"targets": ["shipment"], "direction": "downstream"}),
        ("db_kb_inspect_script", {"scripts": [script_text_id], "construct_types": ["step_outline"]}),
        ("db_kb_mutate_catalog", {"action": "upsert_meta", "description": "updated desc"}),
        ("db_kb_mutate_domain", {"action": "upsert", "domain_id": "dispatch", "summary": "ok"}),
        ("db_kb_mutate_node", {"action": "upsert", "node_id": "shipment", "business_definition": "发运明细"}),
        ("db_kb_mutate_edge", {"action": "upsert", "edge_id": "lineage-shipment", "summary": "按日聚合"}),
        ("db_kb_mutate_text", {"action": "upsert", "text_id": "metric", "title": "发运量指标", "body": "发运量按日统计"}),
        ("catalog_builder", {"source_dir": str(raw_src), "workspace_dir": str(builder_ws), "load_guidance": False}),
        ("catalog_finalize", {"workspace_dir": str(builder_ws), "action": "inspect"}),
    ]
    for idx, (name, args) in enumerate(checks):
        raw, data = _dispatch_json(main_reg, name, args)
        assert data.get("status") != "error", (idx, name, data)
        assert "\n  " not in raw, f"{name} output should be compact single-line JSON"
        if name in {"catalog_builder", "catalog_finalize"}:
            assert set(data) == {"status", "receipt_path"}
            assert data["status"] == "success"
            assert Path(data["receipt_path"]).exists()
            assert len(raw) < 1000


def test_structured_error_envelopes_for_missing_and_unloaded_states(mounted_env):
    main_reg, ws, _, tmp_path, _ = mounted_env
    _, missing_dir = _dispatch_json(main_reg, "db_kb_probe_source", {"source_dir": str(tmp_path / "nope")})
    assert (missing_dir["status"], missing_dir["error_code"]) == ("error", "invalid_request")

    _, missing_sql = _dispatch_json(main_reg, "db_kb_sql_outline", {"file_path": str(tmp_path / "nope.sql")})
    assert (missing_sql["status"], missing_sql["error_code"]) == ("error", "invalid_request")

    _, missing_doc = _dispatch_json(main_reg, "db_kb_read_doc", {"file_path": str(tmp_path / "nope.txt")})
    assert (missing_doc["status"], missing_doc["error_code"]) == ("error", "invalid_request")

    _, missing_node = _dispatch_json(main_reg, "db_kb_get_node", {"target": "nonexistent_table"})
    assert (missing_node["status"], missing_node["error_code"]) == ("error", "not_found")

    ws.assets = None
    _, wf_unloaded = _dispatch_json(main_reg, "db_kb_waterfall_check", {"mode": "headwater_bottlenecks"})
    assert (wf_unloaded["status"], wf_unloaded["error_code"]) == ("error", "catalog_unavailable")


def test_deterministic_output_caps_and_pagination(mounted_env):
    main_reg, _, _, tmp_path, script_text_id = mounted_env

    # 1. db_kb_probe_source char cap + next_offset pagination
    many_dir = tmp_path / "many_files"
    many_dir.mkdir()
    for i in range(30):
        (many_dir / f"report_family_{i:02d}_20260801.sql").write_text(
            f"CREATE TABLE dw.tbl_{i:02d} AS SELECT * FROM ods.src_{i:02d};",
            encoding="utf-8",
        )
    collected = []
    offset = 0
    for _ in range(30):
        raw, page = _dispatch_json(main_reg, "db_kb_probe_source", {
            "source_dir": str(many_dir),
            "offset": offset,
            "page_size": 20,
            "max_output_chars": 1200,
        })
        assert len(raw) <= 1200
        collected.extend(item["rel_path"] for item in page["canonical_files"])
        if page["next_offset"] is None:
            break
        assert page["truncated"] is True
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert len(collected) == 30
    assert len(set(collected)) == 30

    # 2. db_kb_sql_outline char cap + statement pagination
    big_sql = tmp_path / "big_pipeline.sql"
    big_sql.write_text(
        "\n".join(
            f"-- step {i}\nCREATE TABLE dw.step_{i:02d} AS SELECT * FROM ods.src_{i:02d};"
            for i in range(40)
        ),
        encoding="utf-8",
    )
    seen_stmts = []
    stmt_offset = 0
    for _ in range(40):
        raw, part = _dispatch_json(main_reg, "db_kb_sql_outline", {
            "file_path": str(big_sql),
            "offset": stmt_offset,
            "limit": 25,
            "max_output_chars": 3200,
        })
        assert len(raw) <= 3200
        seen_stmts.extend(st["stmt_index"] for st in part["statements"])
        if part["next_offset"] is None:
            break
        assert part["truncated"] is True
        assert part["next_offset"] > stmt_offset
        stmt_offset = part["next_offset"]
    assert seen_stmts == list(range(1, 41))

    # 3. db_kb_read_doc text line/char pagination + xlsx sheet/char cap
    big_txt = tmp_path / "big_notes.txt"
    big_txt.write_text("\n".join(f"line_{i:03d}_" + ("a" * 40) for i in range(1, 51)), encoding="utf-8")
    _, doc_page1 = _dispatch_json(main_reg, "db_kb_read_doc", {
        "file_path": str(big_txt),
        "start_line": 1,
        "end_line": 50,
        "max_chars": 600,
    })
    assert len(doc_page1["content"]) <= 600
    assert doc_page1["truncated"] is True
    assert doc_page1["next_start_line"] == doc_page1["end_line"] + 1

    xlsx_path = tmp_path / "many_sheets.xlsx"
    xlsx_path.write_bytes(_xlsx_bytes([f"S{i}" for i in range(1, 10)], rows_per_sheet=12))
    raw_xlsx, xlsx_page = _dispatch_json(main_reg, "db_kb_read_doc", {
        "file_path": str(xlsx_path),
        "max_sheets": 3,
        "max_rows": 5,
        "max_chars": 1500,
    })
    assert len(raw_xlsx) <= 1500
    assert xlsx_page["total_sheets"] == 9
    assert len(xlsx_page["sheets"]) <= 3
    assert xlsx_page["truncated"] is True

    # 4. Higher-order v2 query tools honor max_output_chars=4000
    for qname, qargs in (
        ("db_kb_search", {"query": "发运", "max_output_chars": 4000}),
        ("db_kb_inspect_script", {"scripts": [script_text_id], "max_output_chars": 4000}),
        ("db_kb_get_lineage_context", {"targets": ["shipment"], "max_output_chars": 4000}),
    ):
        raw_q, data_q = _dispatch_json(main_reg, qname, qargs)
        assert data_q.get("status") != "error", (qname, data_q)
        assert len(raw_q) <= 4000
