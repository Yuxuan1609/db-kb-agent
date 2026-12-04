"""Deterministic Stage 2 regressions using synthetic, domain-neutral materials."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from plugins.db_kb.engine import normalize_table_identifier
from plugins.db_kb.probes import (
    _normalize_family_key,
    _read_xlsx_preview,
    build_table_first_corpus_plan,
    extract_sql_outline,
    probe_source_directory,
)

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _worksheet_xml(values: list[str]) -> str:
    rows = "".join(
        f'<row r="{index}"><c r="A{index}" t="inlineStr"><is><t>{escape(value)}</t></is></c></row>'
        for index, value in enumerate(values, 1)
    )
    return f'<worksheet xmlns="{_MAIN_NS}"><sheetData>{rows}</sheetData></worksheet>'


def test_xlsx_preview_respects_workbook_rels_sheet_order(tmp_path):
    path = tmp_path / "reordered.xlsx"
    workbook = (
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}"><sheets>'
        '<sheet name="Ten" r:id="rId10"/><sheet name="One" r:id="rId1"/>'
        '<sheet name="Two" r:id="rId2"/><sheet name="Missing" r:id="rId3"/>'
        '<sheet name="External" r:id="rId4"/><sheet name="Chart" r:id="rId5"/>'
        '</sheets></workbook>'
    )
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="/xl/worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_REL_NS}/worksheet" Target="worksheets/../worksheets/sheet2.xml"/>'
        f'<Relationship Id="rId10" Type="{_REL_NS}/worksheet" Target="worksheets/sheet10.xml"/>'
        '<Relationship Id="rId3" Target="worksheets/sheet99.xml"/>'
        '<Relationship Id="rId4" Target="https://example.invalid/sheet.xml" TargetMode="External"/>'
        f'<Relationship Id="rId5" Type="{_REL_NS}/chartsheet" Target="chartsheets/sheet1.xml"/>'
        '</Relationships>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", relationships)
        # ZIP order, lexical filename order, and workbook order deliberately differ.
        for number in (2, 10, 1):
            archive.writestr(f"xl/worksheets/sheet{number}.xml", _worksheet_xml([f"header_{number}", f"value_{number}"]))
        archive.writestr("xl/chartsheets/sheet1.xml", f'<chartsheet xmlns="{_MAIN_NS}"/>')
    path.write_bytes(buffer.getvalue())
    sheets = _read_xlsx_preview(path)["sheets"]
    assert [(sheet["sheet_name"], sheet["sample_rows"]) for sheet in sheets] == [
        ("Ten", [["header_10"], ["value_10"]]),
        ("One", [["header_1"], ["value_1"]]),
        ("Two", [["header_2"], ["value_2"]]),
    ]
    assert all(sheet["total_rows"] == 2 for sheet in sheets)

    # Missing relationships use numeric order, including mixed mapped/unmapped sheets.
    for rels in (None, '<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("xl/workbook.xml", workbook.replace('name="Ten" r:id="rId10"', 'name="First" r:id="rId1"').replace('name="One" r:id="rId1"', 'name="Second" r:id="absent"'))
            if rels:
                archive.writestr("xl/_rels/workbook.xml.rels", rels)
            for number in (10, 2, 1):
                archive.writestr(f"xl/worksheets/sheet{number}.xml", _worksheet_xml([str(number)]))
        assert [sheet["sample_rows"] for sheet in _read_xlsx_preview(path)["sheets"]] == [[["1"]], [["2"]], [["10"]]]


def test_normalize_table_identifier_temp_prefixes_and_short_dates():
    cases = [
        ("temp_user_step1", "temp_user_step1", "ephemeral_tmp"),
        ("dw.tmp_calc_01", "dw.tmp_calc_01", "ephemeral_tmp"),
        ("dw.rpt_vt_250117", "dw.rpt_vt_{YYMMDD}", "ephemeral_tmp"),
        ("dw.stat_0606_0619", "dw.stat_{MMDD_RANGE}", "core"),
        ("dw.report_250117_detail", "dw.report_{YYMMDD}_detail", "core"),
        ("dw.report_0606_0619_detail", "dw.report_{MMDD_RANGE}_detail", "core"),
        ("dw.report_20260101", "dw.report_{YYYYMMDD}", "core"),
        ("dw.report_202601", "dw.report_{YYYYMM}", "core"),
        ("dw.report_${run_date}", "dw.report_{VAR}", "core"),
        ("dw.report_{run_date}", "dw.report_{VAR}", "core"),
        ("dw.report_vt", "dw.report_vt", "ephemeral_tmp"),
        ("dw.report_test12_detail", "dw.report_test12_detail", "ephemeral_tmp"),
        ("dw.report_test12", "dw.report_test12", "ephemeral_tmp"),
        ("dw.report_bak_detail", "dw.report_bak_detail", "ephemeral_tmp"),
        ("dw.report_bak", "dw.report_bak", "ephemeral_tmp"),
        ("dw.report_tmp1_detail", "dw.report_tmp1_detail", "ephemeral_tmp"),
        ("dw.report_temp_detail", "dw.report_temp_detail", "ephemeral_tmp"),
        ('`catalog`.`dw`.`report_250117`', "dw.report_{YYMMDD}", "core"),
    ]
    for raw, canonical, role in cases:
        result = normalize_table_identifier(raw)
        assert (result["canonical"], result["role_hint"]) == (canonical, role)
        assert normalize_table_identifier(canonical)["canonical"] == canonical
    for schema in ("ods_core", "dwd_mkt", "dws_rpt", "arbitrary_schema"):
        assert normalize_table_identifier(f"{schema}.cust_profile")["role_hint"] == "core"


def test_context_aware_family_key_and_routine_separation(tmp_path):
    assert _normalize_family_key(Path("alpha/run.sql")) != _normalize_family_key(Path("beta/run.sql"))
    assert _normalize_family_key(Path("2026-01-01/job.sql")) == _normalize_family_key(Path("2026-01-08/job.sql"))
    assert _normalize_family_key(Path("alpha/alpha/run.sql")) == "alpha::run.sql_or_txt"
    for directory in ("2026_01_01", "2026年01月01日", "2026-01", "1月"):
        assert _normalize_family_key(Path(directory) / "job.sql") == "{PERIOD}::job.sql_or_txt"
    for relative in ("alpha/run.sql", "beta/run.sql", "2026-01-01/job.sql", "2026-01-08/job.sql"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SELECT * FROM ods_core.cust_profile;", encoding="utf-8")
    assert probe_source_directory(tmp_path)["canonical_file_count"] == 3

    path = tmp_path / "routine.sql"
    path.write_text(
        "CREATE OR REPLACE FUNCTION dw.score_fn() RETURNS INT AS $$\n"
        "SELECT count(*) FROM ods_core.cust_profile;\n$$;\n"
        "CREATE OR REPLACE PROCEDURE dw.refresh_job() AS\n"
        "SELECT * FROM ods_core.cust_profile;\n"
        "CREATE TABLE dw.daily_summary AS SELECT * FROM dw.score_fn();\n"
        "CREATE TABLE dw.same_line AS SELECT ';' FROM ods_core.cust_profile; SELECT * FROM dw.score_fn();\n"
        "SELECT * FROM dw.refresh_job();\n",
        encoding="utf-8",
    )
    outline = extract_sql_outline(path)
    assert outline["routines"] == ["dw.refresh_job", "dw.score_fn"]
    assert outline["table_roles_summary"] == {
        "core_target_tables": ["dw.daily_summary", "dw.same_line"],
        "external_upstream_tables": ["ods_core.cust_profile"],
        "ephemeral_tmp_tables": [],
    }


def test_build_table_first_corpus_plan_isolates_super_hubs(tmp_path):
    hub = "ods_core.common_dimension"
    for domain in ("alpha", "beta"):
        for index in range(3):
            statements = []
            if index == 0:
                statements.extend([
                    f"CREATE TABLE dw.tmp_{domain}_step AS SELECT * FROM {hub};",
                    f"CREATE TABLE dw.tmp_{domain}_shared AS SELECT * FROM {hub};",
                    f"CREATE TABLE dw.tmp_{domain}_documented AS SELECT * FROM {hub};",
                ])
            statements.append(
                f"CREATE TABLE dw.{domain}_detail_{index}_250117 AS\n"
                f"SELECT * FROM ods_core.{domain}_source a JOIN {hub} h ON a.id = h.id"
                + (f" JOIN dw.tmp_{domain}_shared s ON a.id = s.id" if index == 1 else "")
                + ";"
            )
            for snapshot in (("2026-01-01", "2026-01-08") if index == 0 else ("2026-01-08",)):
                path = tmp_path / domain / snapshot / f"job_{index}.sql"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(" ".join(statements), encoding="utf-8")

    # A broad orchestration script must not glue all six core tables back together.
    core_tables = [f"dw.{domain}_detail_{index}_{{YYMMDD}}" for domain in ("alpha", "beta") for index in range(3)]
    (tmp_path / "orchestrate.sql").write_text(
        "SELECT * FROM dw.alpha_detail_0_250117 a\n" + "\n".join(
            f"JOIN {table.replace('{YYMMDD}', '250117')} t{index} ON a.id = t{index}.id"
            for index, table in enumerate(core_tables[1:])
        ) + ";", encoding="utf-8",
    )
    (tmp_path / "notes.txt").write_text("dw.tmp_alpha_documented\ndw.alpha_detail_0_250117", encoding="utf-8")
    (tmp_path / "~$lock.xlsx").write_bytes(b"lock")
    with zipfile.ZipFile(tmp_path / "dictionary.xlsx", "w") as archive:
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{_MAIN_NS}"><sheets><sheet name="Mappings"/></sheets></workbook>')
        archive.writestr("xl/worksheets/sheet1.xml", _worksheet_xml(["header"] * 30 + ["dw.tmp_beta_documented"]))

    plan = build_table_first_corpus_plan(tmp_path)
    assert plan["total_sql_families"] == 7  # dated snapshots count once
    assert plan["hub_family_threshold"] == 5
    assert plan["diagnostics"] == []
    assert plan["broad_script_families"] == ["root::orchestrate.sql_or_txt"]
    lifecycle = plan["table_lifecycle"]
    assert lifecycle["global_super_hub_upstreams"] == [hub]
    assert len(plan["tables"][hub]["read_by_families"]) == 6
    assert lifecycle["core_produced"] == core_tables
    assert lifecycle["domain_specific_upstreams"] == ["ods_core.alpha_source", "ods_core.beta_source"]
    assert lifecycle["single_family_ephemeral_tmp"] == ["dw.tmp_alpha_step", "dw.tmp_beta_step"]
    assert lifecycle["cross_family_shared_tmp"] == [
        "dw.tmp_alpha_documented", "dw.tmp_alpha_shared", "dw.tmp_beta_documented", "dw.tmp_beta_shared",
    ]
    assert plan["tables"]["dw.tmp_beta_documented"]["doc_mentions"] == [
        {"rel_path": "dictionary.xlsx", "sheet_name": "Mappings"},
    ]
    assert len(plan["table_clusters"]) == 2
    for cluster, domain in zip(plan["table_clusters"], ("alpha", "beta")):
        assert cluster["core_produced_tables"] == [table for table in core_tables if f".{domain}_" in table]
        assert cluster["domain_upstream_tables"] == [f"ods_core.{domain}_source"]
        assert cluster["global_hub_upstreams"] == [hub]
        assert cluster["ephemeral_tmp_tables"] == [f"dw.tmp_{domain}_step"]
        assert cluster["shared_tmp_tables"] == [f"dw.tmp_{domain}_documented", f"dw.tmp_{domain}_shared"]
        assert cluster["explicit_doc_mentions"]
    assert build_table_first_corpus_plan(tmp_path) == plan
    json.dumps(plan)  # pipeline output contains no sets or other non-JSON values
    higher_threshold = build_table_first_corpus_plan(tmp_path, hub_family_ratio=1.0, min_hub_families=1)
    assert higher_threshold["hub_family_threshold"] == 7
    assert higher_threshold["table_lifecycle"]["global_super_hub_upstreams"] == []
    assert hub in higher_threshold["table_lifecycle"]["domain_specific_upstreams"]


def test_stage2_internal_step_pruning_capacity_and_3layer_doc_routing(tmp_path):
    # Cluster 1: Multi-step pipeline with strictly internal step tables + Chinese comments/aliases
    push_dir = tmp_path / "消息推送周报"
    push_dir.mkdir(parents=True)
    (push_dir / "push_pipeline.sql").write_text(
        "-- 统计每周消息推送曝光与综合点击率\n"
        "CREATE TABLE dw.push_step_1 AS\n"
        "SELECT a.campaign_id, a.push_channel_code, a.expose_cnt FROM ods_core.push_raw_log a;\n"
        "CREATE TABLE dw.push_step_2 AS\n"
        "SELECT s.campaign_id, s.push_channel_code, s.expose_cnt FROM dw.push_step_1 s;\n"
        "CREATE TABLE dw.push_weekly_summary AS\n"
        "SELECT p.campaign_id, p.push_channel_code, p.expose_cnt AS 综合曝光量\n"
        "FROM dw.push_step_2 p;\n",
        encoding="utf-8",
    )
    # L2 directory-affiliated document (no table name mentioned, same directory)
    (push_dir / "周报运行说明.md").write_text(
        "每周一早上定时执行脚本生成周报汇总结果。",
        encoding="utf-8",
    )

    # Cluster 2: Product recommendation script in another folder
    rec_dir = tmp_path / "理财产品推荐"
    rec_dir.mkdir(parents=True)
    (rec_dir / "rec_model.sql").write_text(
        "-- 稳健理财产品推荐模型圈人加工\n"
        "CREATE TABLE dw.rec_prod_target AS\n"
        "SELECT c.cust_level_code, c.risk_score_val, c.hold_asset_bal AS 持仓资产规模\n"
        "FROM ods_core.wealth_cust_base c;\n",
        encoding="utf-8",
    )

    # Root-level documents testing L1 (column fingerprint), L3 (Chinese proxy similarity), and Standalone fallback
    docs_dir = tmp_path / "global_docs"
    docs_dir.mkdir(parents=True)
    # L1 match via >= 3 English column fingerprint tokens (`cust_level_code`, `risk_score_val`, `hold_asset_bal`)
    (docs_dir / "field_spec.md").write_text(
        "字段字典包含 cust_level_code、risk_score_val 以及 hold_asset_bal 三个核心特征字段。",
        encoding="utf-8",
    )
    # L3 match via Chinese semantic proxy ("消息推送曝光与综合点击率" / "综合曝光量") in a different folder without table/col names
    (docs_dir / "business_kpi.md").write_text(
        "本指标体系重点监控每周消息推送曝光与综合点击率，核心口径为综合曝光量。",
        encoding="utf-8",
    )
    # Unrelated administrative notice -> should route to standalone_text_assets
    (docs_dir / "office_wifi_guide.md").write_text(
        "办公楼无线网络密码重置与访客登记管理规定。",
        encoding="utf-8",
    )

    plan = build_table_first_corpus_plan(tmp_path, max_visible_tables=1, max_backend_tables=10)

    # 1. Pure internal step tables (`dw.push_step_1`, `dw.push_step_2`) are pruned from core_produced & DataObjectNodes
    assert plan["internal_step_tables"] == ["dw.push_step_1", "dw.push_step_2"]
    assert plan["table_lifecycle"]["core_produced"] == ["dw.push_weekly_summary", "dw.rec_prod_target"]
    assert "dw.push_step_1" in plan["data_node_plan"]["excluded_non_node_tables"]
    assert "dw.push_step_2" in plan["data_node_plan"]["excluded_non_node_tables"]

    # 2. Path compression preserves `ods_core.push_raw_log -> dw.push_weekly_summary` across the 2 pruned step tables
    assert {
        "from_table": "ods_core.push_raw_log",
        "to_table": "dw.push_weekly_summary",
        "via_compressed_tables": ["dw.push_step_1", "dw.push_step_2"],
    } in plan["compressed_lineage_edges"]

    # 3. 100+500 capacity contract: when total tables <= max_visible + max_backend, auto-show top N without splitting
    assert len(plan["data_node_plan"]["visible_top_tables"]) == 1
    assert len(plan["data_node_plan"]["backend_hidden_tables"]) == 3
    assert plan["data_node_plan"]["requires_catalog_split"] is False

    # When total valid tables exceed max_visible + max_backend, requires_catalog_split becomes True
    tight_plan = build_table_first_corpus_plan(tmp_path, max_visible_tables=1, max_backend_tables=2)
    assert tight_plan["data_node_plan"]["requires_catalog_split"] is True
    split_warnings = [d for d in tight_plan["diagnostics"] if d.get("code") == "requires_catalog_split"]
    assert len(split_warnings) == 1 and split_warnings[0]["severity"] == "warning"
    assert "split" in split_warnings[0]["message"].lower()

    # 4. 3-Layer Non-SQL whole-document routing + standalone TextAsset fallback
    routing_by_path = {item["rel_path"]: item["matched_clusters"] for item in plan["document_routing"]}
    assert any(m["layer"] == "L2_directory_tree_affinity" for m in routing_by_path["消息推送周报/周报运行说明.md"])
    assert any(m["layer"] == "L1_identifier_or_column_fingerprint" for m in routing_by_path["global_docs/field_spec.md"])
    assert any(m["layer"] == "L3_chinese_proxy_similarity" for m in routing_by_path["global_docs/business_kpi.md"])
    standalone_paths = [item["rel_path"] for item in plan["standalone_text_assets"]]
    assert standalone_paths == ["global_docs/office_wifi_guide.md"]

    # 5. Subagent output shards have strictly orthogonal ownership
    shards = plan["subagent_shards"]
    assert len(shards) == 2
    assert set(shards[0]["owned_node_ids"]).isdisjoint(set(shards[1]["owned_node_ids"]))
    edges_0 = {e["to_table"] for e in shards[0]["owned_lineage_edges"]}
    edges_1 = {e["to_table"] for e in shards[1]["owned_lineage_edges"]}
    assert edges_0.isdisjoint(edges_1)


def test_sql_digest_snapshot_folding_and_cluster_consolidation(tmp_path):
    # Family with 3 dated snapshots:
    # - 20250601 and 20250701 differ ONLY in date literals / IN-list length / comments -> identical digest_hash
    # - 20250801 adds a new filter condition -> distinct digest_hash + diff hunk
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir(parents=True)
    (snap_dir / "active_cust_20250601.sql").write_text(
        "-- 6月快照\n"
        "CREATE TABLE dw.active_cust AS\n"
        "SELECT cust_id FROM ods.cust_log\n"
        "WHERE dt = '2025-06-01' AND channel_code IN ('01', '02');\n",
        encoding="utf-8",
    )
    (snap_dir / "active_cust_20250701.sql").write_text(
        "-- 7月快照（仅字面量与IN列表个数变化）\n"
        "CREATE TABLE dw.active_cust AS\n"
        "SELECT cust_id FROM ods.cust_log\n"
        "WHERE dt = '2025-07-01' AND channel_code IN ('01', '02', '03', '04');\n",
        encoding="utf-8",
    )
    (snap_dir / "active_cust_20250801.sql").write_text(
        "-- 8月快照（新增VIP过滤逻辑变更）\n"
        "CREATE TABLE dw.active_cust AS\n"
        "SELECT cust_id FROM ods.cust_log\n"
        "WHERE dt = '2025-08-01' AND channel_code IN ('01', '02') AND is_vip = 1;\n",
        encoding="utf-8",
    )
    # Add two more independent core tables in the same directory so target_clusters=1 consolidates them
    (snap_dir / "other_metric_a.sql").write_text(
        "CREATE TABLE dw.metric_a AS SELECT id FROM ods.src_a;\n",
        encoding="utf-8",
    )
    (snap_dir / "other_metric_b.sql").write_text(
        "CREATE TABLE dw.metric_b AS SELECT id FROM ods.src_b;\n",
        encoding="utf-8",
    )

    plan = build_table_first_corpus_plan(tmp_path, target_clusters=2, max_clusters=50)
    assert len(plan["table_clusters"]) <= 2

    fam_digest = plan["script_families"]["snapshots::active_cust_{DATE}.sql_or_txt"]["version_digest"]
    assert fam_digest["snapshot_count"] == 3
    assert fam_digest["distinct_digest_count"] == 2
    assert len(fam_digest["logic_diff_hunks"]) == 1
    assert any("is_vip" in ln for ln in fam_digest["logic_diff_hunks"][0]["diff_lines"])

    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.corpus_organizer import export_corpus_baseline_bundle

    bundle_out = tmp_path / "_exported_bundle"
    meta = export_corpus_baseline_bundle(tmp_path, bundle_out, target_clusters=2)
    assert meta["shard_count"] <= 2
    assets = load_knowledge_assets(meta["candidate_catalog_dir"])
    topo = assets.topology()
    assert len(topo["nodes"]) == meta["total_catalog_nodes"]



