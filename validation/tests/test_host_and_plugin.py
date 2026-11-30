"""Comprehensive verification tests for db-kb-agent host, plugin dual-mount, and db_kb v0.2 reactive graph/tools."""
from __future__ import annotations

import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from capability.tool_capability import ToolCapability
from core.llm_client import LLMResponse
from core.plugin_registry import get_plugin_tool_names, get_registered_plugins
from core.session import SessionStore
from core.setup import setup_executor
from core.tools import register_all_tools
from core.tools.custom_subagent import _SUB_TOOLS, _ensure_sub_tools
from core.tools.registry import ToolRegistry
from core.tools.sub_registry import sub_registry, subagent_schemas
from core.web_api import create_app
from plugins.db_kb.engine import KBWorkspace
from plugins.db_kb.probes import (
    extract_sql_outline,
    probe_source_directory,
    read_source_document,
)
from plugins.db_kb.tools import handle_waterfall_check


class DummyLLM:
    """Deterministic zero-network LLM stub."""

    def __init__(self, reply_text: str = "收到，处理完成。"):
        self.reply_text = reply_text
        self.calls: list[dict] = []

    def chat(self, messages, tools=None, **kwargs) -> LLMResponse:
        self.calls.append({"messages": messages, "tools": tools, "kwargs": kwargs})
        return LLMResponse(
            text=self.reply_text,
            tool_calls=[],
            prompt_tokens=12,
            completion_tokens=6,
        )


def test_setup_executor_and_db_kb_tools_dual_mounted(tmp_path):
    dummy = DummyLLM()
    chain, executor = setup_executor(
        workspace=tmp_path,
        auxiliary_llm=dummy,
        layer_llms={"l1": dummy},
    )
    assert chain.name == "l0_5_1"
    assert chain._downstream is None
    assert chain._agent is not None
    assert executor is not None

    plugins = get_registered_plugins()
    assert "db_kb" in plugins

    main_reg = ToolRegistry()
    register_all_tools(main_reg)
    _ensure_sub_tools()

    expected_db_kb_tools = {
        "db_kb_probe_source",
        "db_kb_sql_outline",
        "db_kb_read_doc",
        "db_kb_sync",
        "db_kb_waterfall_check",
        "db_kb_get_catalog", "db_kb_get_domain", "db_kb_get_node", "db_kb_get_edge", "db_kb_get_text",
        "db_kb_mutate_catalog", "db_kb_mutate_domain", "db_kb_mutate_node", "db_kb_mutate_edge", "db_kb_mutate_text",
        "db_kb_search", "db_kb_get_lineage_context", "db_kb_inspect_script",
    }
    retired_llm_tools = {
        "db_kb_asset_query",
        "db_kb_upsert_node",
        "db_kb_upsert_edge",
        "db_kb_upsert_text",
        "db_kb_upsert_domain",
    }
    assert len(expected_db_kb_tools) == 18
    # 1. Mounted on main ToolRegistry (canonical 18 tools, zero legacy overlap)
    assert expected_db_kb_tools.issubset(set(main_reg._entries.keys()))
    expected_builder_tools = {"catalog_builder", "catalog_finalize"}
    assert expected_db_kb_tools | expected_builder_tools == get_plugin_tool_names()
    assert expected_builder_tools.issubset(main_reg._entries)
    assert "catalog_builder" in plugins
    assert not (retired_llm_tools & set(main_reg._entries.keys()))

    # 2. Mounted on SubAgent sub_registry
    assert expected_db_kb_tools.issubset(set(sub_registry._entries.keys()))
    assert expected_builder_tools.issubset(sub_registry._entries)
    assert not (retired_llm_tools & set(sub_registry._entries.keys()))

    # 3. Exposed to L1 via ToolCapability
    cap = ToolCapability(main_reg)
    l1_exposed = {s["function"]["name"] for s in cap.get_schemas_by_layer("l0_5_1")}
    assert expected_db_kb_tools.issubset(l1_exposed)
    assert expected_builder_tools.issubset(l1_exposed)

    # 4. Exposed to custom_subagent via allowed_sub_tools
    allowed_sub_tools = _SUB_TOOLS | get_plugin_tool_names()
    sub_exposed = {
        s["function"]["name"]
        for s in subagent_schemas(sub_registry.get_definitions(allowed_sub_tools))
    }
    assert expected_db_kb_tools.issubset(sub_exposed)
    assert expected_builder_tools.issubset(sub_exposed)

    # 5. L1 user prompt automatically receives dynamic KB status from plugin hook
    res = chain._agent.decide(meta="检查知识库状态", state={"current": "开始"}, history=[])
    assert res["done"] is True
    user_msg = dummy.calls[0]["messages"][1]["content"]
    assert "[数据库知识库内存引擎 (db_kb)]" in user_msg
    assert "[Catalog 生成插件 (catalog_builder)]" in user_msg

    # 6. Full Executor.execute() round-trip collects L1 notify cleanly without missing-arg errors
    from core.types import TaskObservation
    exec_res = executor.execute(TaskObservation(meta="你好~", state={"current": "你好~"}, session={"id": "s1"}))
    assert exec_res["action_text"] == "收到，处理完成。"
    assert exec_res["notify_layers"]["l0_5_1"]["done"] is True


def test_in_memory_kb_workspace_v02_lifecycle(asset_root, tmp_path):
    # 1. Unloaded directory reports empty status and raises RuntimeError on asset queries
    empty_ws = KBWorkspace(kb_root=tmp_path / "empty_kb")
    empty_summary = empty_ws.sync_from_disk()
    assert empty_summary["status"] == "empty"
    assert empty_summary["asset_format"] == "none"
    assert empty_summary["node_count"] == 0
    with pytest.raises(RuntimeError, match="No v0.2 knowledge assets loaded"):
        empty_ws.get_asset_overview()

    # 2. Switching to a v0.2 Catalog root loads KnowledgeAssets into memory
    loaded_summary = empty_ws.switch_catalog(catalog_root=asset_root)
    assert loaded_summary["status"] == "ready"
    assert loaded_summary["asset_format"] == "0.2"
    assert loaded_summary["node_count"] == 3
    assert loaded_summary["edge_count"] == 2
    assert loaded_summary["text_count"] == 1
    assert loaded_summary["domain_count"] == 2
    assert empty_ws.get_asset_node("shipment")["node"]["node_id"] == "shipment"


def test_canonical_ids_fine_grained_locks_confirmation_gate_and_waterfall(tmp_path, monkeypatch):
    ws = KBWorkspace(kb_root=tmp_path / "reactive_kb")
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: ws)
    monkeypatch.setattr("plugins.db_kb.tools.get_kb_workspace", lambda: ws)

    # 1. Upsert upstream node with canonical ID prefix `node_` and 2 fields:
    #    - `status`: verified_by="user_confirm" -> defaults to locked=True!
    #    - `ship_tz`: basis="pending", verified_by="probe_result" -> defaults to locked=False!
    r_n1 = ws.upsert_node(
        node_id="ops.shipment",
        title="发运单流水表",
        position={"stage": "upstream", "basis": "direct"},
        fields_patch=[
            {
                "field_id": "status",
                "type": "int",
                "usage_note": "10=待装车, 20=已发运",
                "verification": {
                    "verified_by": "user_confirm",
                    "note": "人工拍板确认：10与20为正式状态",
                },
            },
            {
                "field_id": "ship_tz",
                "type": "string",
                "basis": "pending",
                "usage_note": "时区待确认",
                "verification": {
                    "verified_by": "probe_result",
                    "note": "初步抽样观察，暂不加锁",
                },
            },
        ],
    )
    assert r_n1["status"] == "applied"
    assert r_n1["node_id"] == "node_ops_shipment"
    # user_confirm defaults to locked=True; probe_result defaults to locked=False
    assert r_n1["locked_paths"] == ["node_ops_shipment#field.status"]
    assert "shard_id" not in ws.assets.nodes["node_ops_shipment"].raw

    # 2. Upsert downstream node + lineage edge + mounted metric text + second-class domain
    r_n2 = ws.upsert_node(
        node_id="ops.daily_dispatch",
        title="日度发运汇总表",
        position={"stage": "result", "basis": "direct"},
        fields_patch=[
            {"field_id": "dispatch_cnt", "type": "bigint", "basis": "direct"},
            {"field_id": "stat_date", "type": "date", "basis": "direct"},
        ],
    )
    assert r_n2["node_id"] == "node_ops_daily_dispatch"

    r_e1 = ws.upsert_edge(
        kind="lineage",
        from_node_id="node_ops_shipment",
        to_node_id="node_ops_daily_dispatch",
        summary="按日汇总已发运单量",
        field_mappings=[
            {"from_field": "status", "to_field": "dispatch_cnt", "note": "过滤 status=20"},
            {"from_field": "ship_tz", "to_field": "stat_date", "note": "按时区折算日期"},
        ],
    )
    assert r_e1["status"] == "applied"
    assert r_e1["edge_id"] == "edge_lin_ops_shipment__ops_daily_dispatch"

    r_t1 = ws.upsert_text(
        text_id="dispatch_kpi",
        kind="knowledge",
        title="日度发运量指标口径",
        body="# 日度发运量\n按 status=20 统计。",
        links=[
            {"target_type": "node", "target_id": "node_ops_daily_dispatch", "role": "describes"},
            {"target_type": "field", "target_id": "node_ops_shipment.status", "role": "constrains"},
        ],
    )
    assert r_t1["status"] == "applied"
    assert r_t1["text_id"] == "text_knowledge_dispatch_kpi"

    r_dom = ws.upsert_domain(
        domain_id="warehouse",
        title="仓储履约域",
        node_ids=["node_ops_shipment", "node_ops_daily_dispatch"],
        edge_ids=["edge_lin_ops_shipment__ops_daily_dispatch"],
        text_ids=["text_knowledge_dispatch_kpi"],
    )
    assert r_dom["status"] == "applied"
    assert r_dom["domain_id"] == "dom_warehouse"

    # 3. Fine-grained lock isolation: modifying unlocked sibling field `ship_tz` succeeds immediately
    r_unlocked_edit = ws.upsert_node(
        node_id="node_ops_shipment",
        fields_patch=[
            {"field_id": "ship_tz", "usage_note": "时区仍待业务最终确认", "basis": "pending"}
        ],
    )
    assert r_unlocked_edit["status"] == "applied"

    # 4. Modifying or unlocking locked field `status` triggers deterministic confirmation gate!
    #    (a) When Web QA is off -> stages PendingLockProposal without modifying the locked field
    r_locked_edit = ws.upsert_node(
        node_id="node_ops_shipment",
        fields_patch=[
            {"field_id": "status", "usage_note": "10=待装车, 20=已发运, 99=测试脏数据需剔除"}
        ],
    )
    assert r_locked_edit["status"] == "pending_user_confirmation"
    prop_id = r_locked_edit["proposal_id"]
    assert r_locked_edit["diff_summary"][0]["target_path"] == "node_ops_shipment#field.status"
    assert r_locked_edit["diff_summary"][0]["action"] == "modify_locked"

    # Original value is untouched before confirmation
    cur_fields = {f["field_id"]: f for f in ws.assets.nodes["node_ops_shipment"].raw["fields"]}
    assert cur_fields["status"]["usage_note"] == "10=待装车, 20=已发运"

    # Confirm via deterministic workspace/API confirmation
    confirm_res = ws.confirm_lock_proposal(prop_id)
    assert confirm_res["status"] == "applied"
    cur_fields_after = {f["field_id"]: f for f in ws.assets.nodes["node_ops_shipment"].raw["fields"]}
    assert cur_fields_after["status"]["usage_note"] == "10=待装车, 20=已发运, 99=测试脏数据需剔除"

    #    (b) When Web QA is enabled -> automatically prompts user with diff summary and applies on "确认"
    monkeypatch.setattr("core.web_qa.enabled", lambda: True)
    asked_questions: list[str] = []

    def fake_ask(q: str, timeout=None):
        asked_questions.append(q)
        return {"response": "确认", "question_id": "qa_1"}

    monkeypatch.setattr("core.web_qa.ask", fake_ask)
    r_unlock_via_qa = ws.upsert_node(
        node_id="node_ops_shipment",
        fields_patch=[
            {
                "field_id": "status",
                "verification": {"locked": False, "verified_by": "user_confirm", "note": "用户同意临时解锁"},
            }
        ],
    )
    assert r_unlock_via_qa["status"] == "applied"
    assert r_unlock_via_qa["confirmed_via"] == "web_qa"
    assert len(asked_questions) == 1
    assert "unlock" in asked_questions[0]
    assert "node_ops_shipment#field.status" not in ws.assets.lock_index

    # 5. Deterministic Waterfall Downstream Verification (`db_kb_waterfall_check`)
    #    (a) downstream_cone from `node_ops_shipment#field.status` follows topological order:
    #        Step 1: Edge mapping -> Step 2: Downstream node field -> Step 3: Mounted text
    wf_cone = json.loads(
        handle_waterfall_check(
            {
                "mode": "downstream_cone",
                "seed_paths": ["node_ops_shipment#field.status"],
            }
        )
    )
    queue_targets = [item["target_path"] for item in wf_cone["waterfall_review_queue"]]
    assert queue_targets == [
        "edge_lin_ops_shipment__ops_daily_dispatch#mapping.status->dispatch_cnt",
        "node_ops_daily_dispatch#field.dispatch_cnt",
        "text_knowledge_dispatch_kpi",
    ]

    #    (b) full downstream_cone detects `UPSTREAM_TAINTED` on `ship_tz -> stat_date`
    wf_full = json.loads(
        handle_waterfall_check(
            {
                "mode": "downstream_cone",
                "seed_paths": ["node_ops_shipment"],
            }
        )
    )
    issue_codes = {iss["code"] for iss in wf_full["consistency_issues"]}
    assert "UPSTREAM_TAINTED" in issue_codes

    #    (c) headwater_bottlenecks ranks `node_ops_shipment#field.ship_tz` as the #1 upstream bottleneck
    wf_bottlenecks = json.loads(
        handle_waterfall_check({"mode": "headwater_bottlenecks", "top_k": 3})
    )
    recs = wf_bottlenecks["headwater_probe_recommendations"]
    assert len(recs) >= 1
    assert recs[0]["target_path"] == "node_ops_shipment#field.ship_tz"
    assert recs[0]["layer_index"] == 0
    assert recs[0]["waterfall_taint_cone_size"] > 0

    # 6. Reloading from disk preserves v0.2 Catalog, reactive indices, and domain references
    ws_reloaded = KBWorkspace(kb_root=tmp_path / "reactive_kb")
    reloaded_status = ws_reloaded.sync_from_disk()
    assert reloaded_status["status"] == "ready"
    assert reloaded_status["node_count"] == 2
    assert reloaded_status["edge_count"] == 1
    assert reloaded_status["text_count"] == 1
    assert reloaded_status["domain_count"] == 1
    dom_view = ws_reloaded.get_asset_domain("dom_warehouse")
    assert {n["node_id"] for n in dom_view["nodes"]} == {
        "node_ops_shipment",
        "node_ops_daily_dispatch",
    }


def test_stress_resilient_probes_encoding_dedup_sql_and_docx(tmp_path):
    src = tmp_path / "raw_handover"
    src.mkdir(parents=True)

    # 1. GB18030 encoded SQL file with dynamic date table, upstream table, and _tmp table
    gbk_sql = (
        "-- 1.1 生成临时表\n"
        "create table stg_db.step_tmp1 as\n"
        "select a.cust_id, b.txn_amt from edw_db.t05_order_event a\n"
        "inner join dim_db.customer_info b on a.cust_id = b.cust_id;\n\n"
        "-- 1.2 写入核心月度特征表\n"
        "insert overwrite table hive_cat.mart_db.order_summary_20260731\n"
        "select cust_id, sum(txn_amt) as total_amt from stg_db.step_tmp1 group by cust_id;\n"
    )
    sql_202607 = src / "跑批脚本_20260731.sql"
    sql_202608 = src / "跑批脚本_20260831.sql"
    sql_202607.write_bytes(gbk_sql.encode("gb18030"))
    sql_202608.write_bytes(gbk_sql.replace("20260731", "20260831").encode("gb18030"))

    # Office lock file that should be ignored
    (src / "~$跑批说明.docx").write_bytes(b"lock")

    # Minimal valid .docx file
    docx_path = src / "跑批说明.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>月初跑批质检红线：prod_min_hold_day 不能有大量现金管理类</w:t></w:r></w:p>"
            "<w:tbl>"
            "<w:tr><w:tc><w:p><w:r><w:t>序号</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>输出表</w:t></w:r></w:p></w:tc></w:tr>"
            "<w:tr><w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>mart_db.order_summary_{data_time}</w:t></w:r></w:p></w:tc></w:tr>"
            "</w:tbl>"
            "</w:body></w:document>",
        )

    # Probe directory
    probe_res = probe_source_directory(src)
    assert probe_res["ignored_temp_or_lock_files_count"] == 1
    assert probe_res["encoding_summary"].get("gb18030") == 2
    assert probe_res["duplicate_family_count"] == 1
    fam = probe_res["duplicate_families"][0]
    assert "20260831" in fam["canonical"]

    # Extract SQL outline from GB18030 SQL
    outline = extract_sql_outline(sql_202608)
    assert outline["encoding"] == "gb18030"
    assert outline["statement_count"] == 2
    roles = outline["table_roles_summary"]
    assert roles["core_target_tables"] == ["mart_db.order_summary_{YYYYMMDD}"]
    assert set(roles["external_upstream_tables"]) == {
        "edw_db.t05_order_event",
        "dim_db.customer_info",
    }
    assert roles["ephemeral_tmp_tables"] == ["stg_db.step_tmp1"]

    # Read .docx as Markdown
    doc_res = read_source_document(docx_path)
    assert doc_res["format"] == "docx"
    assert "prod_min_hold_day" in doc_res["content"]
    assert "| 序号 | 输出表 |" in doc_res["content"]


def test_web_api_endpoints_and_db_kb_plugin_routes(asset_root, tmp_path, monkeypatch):
    store = SessionStore(db_path=tmp_path / "sessions.db")
    monkeypatch.setattr("core.web_api._get_store", lambda: store)

    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: ws)

    app = create_app()
    client = TestClient(app)

    # 1. Index HTML serves the compiled React workbench.
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "知脉 · DB-KB 工作台" in r_index.text
    assert '<div id="root"></div>' in r_index.text
    assert 'type="module"' in r_index.text

    # 2. Plugin status endpoint exposes v0.2 counts
    r_status = client.get("/api/plugins/db_kb/status")
    assert r_status.status_code == 200
    sdata = r_status.json()
    assert sdata["asset_format"] == "0.2"
    assert sdata["domain_count"] == 2
    assert sdata["node_count"] == 3
    assert sdata["edge_count"] == 2
    assert sdata["text_count"] == 1

    # 3. Waterfall check and lock proposals endpoints work
    r_wf = client.get("/api/plugins/db_kb/assets/waterfall", params={"mode": "headwater_bottlenecks"})
    assert r_wf.status_code == 200
    assert "headwater_probe_recommendations" in r_wf.json()

    r_props = client.get("/api/plugins/db_kb/locks/proposals")
    assert r_props.status_code == 200
    assert r_props.json()["count"] == 0

    # 4. Session detail endpoint returns durable token_usage summary
    sid = store.create_session("token-test")["id"]
    store.save_llm_record({
        "id": "call1",
        "session_id": sid,
        "parent_task_id": "t1",
        "layer": "l1",
        "model": "test-model",
        "status": "done",
        "started_at": 1.0,
        "finished_at": 2.0,
        "duration_ms": 100.0,
        "prompt_tokens": 1200,
        "completion_tokens": 300,
        "usage_source": "api",
        "error": "",
    })
    r_sess = client.get(f"/api/sessions/{sid}")
    assert r_sess.status_code == 200
    usage = r_sess.json()["token_usage"]
    assert usage["context_tokens"] == 1500
    assert usage["total_tokens"] == 1500
    assert usage["call_count"] == 1
    assert usage["context_limit"] > 0

    # 5. Removed v0.1 endpoints return 404
    assert client.get("/api/plugins/db_kb/lint").status_code == 404
    assert client.get("/api/plugins/db_kb/clusters/trade/order_cluster").status_code == 404
    assert client.post("/api/plugins/db_kb/questions/Q101/resolve", json={"answer": "x"}).status_code == 404


def test_mutate_impact_hint_and_waterfall_lock_conflict(asset_root, monkeypatch):
    from plugins.db_kb.asset_tools import handle as handle_asset_tool
    from plugins.db_kb.tools import handle_sync

    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: ws)
    monkeypatch.setattr("plugins.db_kb.tools.get_kb_workspace", lambda: ws)
    monkeypatch.setattr("plugins.db_kb.asset_tools.get_kb_workspace", lambda: ws)

    # 1. db_kb_sync(list_catalogs=True) lists catalogs without switching
    cat_list = json.loads(handle_sync({"list_catalogs": True}))
    assert cat_list["active_catalog_id"] == "fixture"
    assert any(c["catalog_id"] == "fixture" for c in cat_list["catalogs"])

    # 2. Lock downstream field on daily_dispatch, then revise upstream shipment field to pending
    lock_res = json.loads(
        handle_asset_tool(
            "db_kb_mutate_node",
            {
                "action": "upsert",
                "node_id": "daily_dispatch",
                "fields_patch": [
                    {
                        "field_id": "dispatch_cnt",
                        "verification": {"verified_by": "user_confirm", "note": "报表核心锁定指标"},
                    }
                ],
            },
        )
    )
    assert lock_res["status"] == "applied"
    assert "impact_hint" in lock_res

    # Ensure field mapping exists from shipment.id -> daily_dispatch.dispatch_cnt
    ws.mutate_edge(
        "upsert",
        edge_id="lineage-shipment",
        field_mappings_patch=[{"from_field": "id", "to_field": "dispatch_cnt", "note": "按运单主键计数"}],
    )

    up_res = json.loads(
        handle_asset_tool(
            "db_kb_mutate_node",
            {
                "action": "upsert",
                "node_id": "shipment",
                "fields_patch": [
                    {"field_id": "id", "basis": "conflict", "semantic_gap": "拆单重发运单主键是否去重待确认"}
                ],
            },
        )
    )
    assert up_res["status"] == "applied"
    hint = up_res["impact_hint"]
    assert hint["direct_downstream_edge_count"] >= 1
    assert hint["suggest_waterfall_check"] is True
    assert hint["has_downstream_lock_conflict_risk"] is True
    assert "daily_dispatch#field.dispatch_cnt" in hint["downstream_locked_targets"]
    assert hint["recommended_seed_paths"] == ["shipment#field.id"]

    # 3. Waterfall downstream_cone surfaces LOCK_CONFLICT on locked downstream target
    wf = json.loads(
        handle_waterfall_check(
            {"mode": "downstream_cone", "seed_paths": hint["recommended_seed_paths"]}
        )
    )
    lock_conflicts = [i for i in wf["consistency_issues"] if i["code"] == "LOCK_CONFLICT"]
    assert any(i["target_path"] == "daily_dispatch#field.dispatch_cnt" for i in lock_conflicts)
