"""Unit tests for Phase 1 fact enrichment, SQL logical unit splitting, outcome anchors,
external reference mapping, and relaxed shard ownership validation using synthetic data.
"""
from __future__ import annotations

import pytest

from plugins.db_kb.clustering_lab import (
    build_phase1_enrichment_bundle,
    build_sql_logical_units,
    extract_candidate_outcome_anchors,
    load_case,
    map_external_reference,
    prepare_case,
    recover_sql_statement_roles,
    validate_result,
)
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import file_fingerprints


@pytest.fixture
def synthetic_case(tmp_path):
    source = tmp_path / "raw_materials"
    source.mkdir()
    (source / "pipeline_a.sql").write_text(
        "-- Step 1: stage table\n"
        "DROP TABLE IF EXISTS legacy_schema.stg_orders;\n"
        "CREATE TABLE legacy_schema.stg_orders (order_id INT, cust_id INT);\n"
        "DELETE FROM legacy_schema.stg_orders;\n"
        "INSERT INTO legacy_schema.stg_orders SELECT order_id, cust_id FROM raw_schema.src_orders;\n"
        "ANALYZE legacy_schema.stg_orders;\n"
        "SELECT COUNT(*) FROM legacy_schema.stg_orders;\n"
        "-- Step 2: terminal mart table\n"
        "DROP TABLE IF EXISTS prod_schema.mart_cust_summary;\n"
        "CREATE TABLE prod_schema.mart_cust_summary (cust_id INT, order_cnt INT);\n"
        "INSERT INTO prod_schema.mart_cust_summary\n"
        "SELECT a.cust_id, COUNT(*) FROM prod_schema.stg_orders a JOIN raw_schema.dim_cust b ON a.cust_id = b.cust_id GROUP BY a.cust_id;\n"
        "SELECT * FROM prod_schema.mart_cust_summary LIMIT 10;\n",
        encoding="utf-8",
    )
    (source / "monolithic_ddl.sql").write_text(
        "CREATE TABLE prod_schema.cfg_static_rules (rule_id INT, rule_name VARCHAR(50));\n"
        "CREATE TABLE prod_schema.audit_run_log (run_id INT, status VARCHAR(20));\n"
        "CREATE FUNCTION prod_schema.fn_norm_id(x INT) RETURNS INT AS $$ BEGIN RETURN x; END; $$ LANGUAGE plpgsql;\n",
        encoding="utf-8",
    )
    (source / "downstream_b.sql").write_text(
        "CREATE TABLE prod_schema.shared_feature (cust_id INT, score DECIMAL(10,2));\n"
        "LOAD DATA INPATH '/tmp/features.csv' INTO TABLE prod_schema.shared_feature;\n",
        encoding="utf-8",
    )
    (source / "spec.md").write_text(
        "# Deliverables\n"
        "The pipeline produces prod_schema.mart_cust_summary as the final customer summary table.\n",
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle)
    case_root = tmp_path / "case"
    case = prepare_case(bundle, case_root)
    alignment = {
        "version": "schema-alignment-1",
        "groups": [
            {
                "canonical_schema": "prod_schema",
                "schemas": ["legacy_schema", "prod_schema"],
                "relationship": "migration",
                "note": "Synthetic schema migration group",
            }
        ],
    }
    return case_root, case, alignment


def test_statement_roles_and_sql_logical_units_grouping(synthetic_case):
    case_root, case, alignment = synthetic_case
    roles = recover_sql_statement_roles(case_root, case, schema_alignment=alignment)
    assert roles["total_sql_statement_units"] == 15
    assert roles["statements_with_write_tables"] >= 6
    assert roles["operation_type_counts"]["ANALYZE_TABLE"] == 1
    assert roles["operation_type_counts"]["LOAD_DATA"] == 1
    assert roles["operation_type_counts"]["CREATE_FUNCTION"] == 1

    logical = build_sql_logical_units(case, roles, schema_alignment=alignment)
    # 6 stmts on stg_orders -> 1 transformation unit
    # 4 stmts on mart_cust_summary -> 1 transformation unit
    # 2 DDL stmts + 1 function in monolithic_ddl.sql -> 3 units (2 ddl_definition + 1 routine_definition)
    # 2 stmts on shared_feature -> 1 transformation unit
    assert logical["total_sql_logical_units"] == 6
    assert logical["unit_type_counts"] == {
        "ddl_definition": 2,
        "routine_definition": 1,
        "table_transformation": 3,
    }
    assert logical["intra_file_step_edge_count"] == 1
    edge = logical["intra_file_step_edges"][0]
    assert edge["via_canonical_table"] == "prod_schema.stg_orders"


def test_candidate_outcome_anchors_and_optional_ddl_tables(synthetic_case):
    case_root, case, alignment = synthetic_case
    roles = recover_sql_statement_roles(case_root, case, schema_alignment=alignment)
    logical = build_sql_logical_units(case, roles, schema_alignment=alignment)
    anchors = extract_candidate_outcome_anchors(case, roles, logical, schema_alignment=alignment)

    by_name = {p["canonical_name"]: p for p in anchors["table_profiles"]}
    assert "prod_schema.mart_cust_summary" in by_name
    mart = by_name["prod_schema.mart_cust_summary"]
    assert mart["role_tier"] == "primary_outcome_anchor"
    assert mart["is_outcome_anchor_candidate"] is True
    assert mart["requires_unique_shard"] is True
    assert "terminal_sink" in mart["anchor_signals"]
    assert "multi_source_convergence" in mart["anchor_signals"]
    assert "documented_target" in mart["anchor_signals"]

    cfg = by_name["prod_schema.cfg_static_rules"]
    assert cfg["role_tier"] == "ddl_or_config_only"
    assert cfg["optional_or_deferred_candidate"] is True
    assert cfg["requires_unique_shard"] is False


def test_external_reference_mapping_and_bundle_immutability(synthetic_case, tmp_path):
    case_root, _case, alignment = synthetic_case
    csv_path = tmp_path / "ref_index.csv"
    csv_path.write_text(
        "口径,序号,分类文件夹,整理后路径,原始相对路径,角色\n"
        "业务维度,05,订单汇总专题,业务维度\\05_订单汇总专题\\pipeline_a.sql,pipeline_a.sql,最新主脚本\n"
        "数据维度,04,指标汇总加工,数据维度\\04_指标汇总加工\\pipeline_a.sql,pipeline_a.sql,最新主脚本\n"
        "业务维度,01,全局手册,业务维度\\01_全局手册\\spec.md,spec.md,说明文档\n"
        "数据维度,14,建表DDL,数据维度\\14_建表DDL\\monolithic_ddl.sql,monolithic_ddl.sql,表结构定义\n"
        "业务维度,06,特征专题,业务维度\\06_特征专题\\downstream_b.sql,downstream_b.sql,最新主脚本\n",
        encoding="utf-8-sig",
    )
    before_fp = file_fingerprints(case_root)
    out_dir = tmp_path / "phase1_out"
    bundle = build_phase1_enrichment_bundle(
        case_root,
        schema_alignment=alignment,
        reference_csv_path=csv_path,
        output_dir=out_dir,
    )
    assert file_fingerprints(case_root) == before_fp
    assert (out_dir / "summary.json").is_file()
    assert (out_dir / "report.md").is_file()
    ref = bundle["external_reference"]
    assert ref["usage_boundary"] == "evaluation_and_audit_only_never_feature_projection"
    assert ref["matched_case_file_count"] == 4


def test_validate_result_relaxed_modes(synthetic_case):
    _case_root, case, _alignment = synthetic_case
    targets = sorted(case["target_node_ids"])
    assert len(targets) >= 3
    a, b, *rest = targets

    # Partial assignment with explicit unassigned_node_ids
    partial_res = {
        "clusters": [{"cluster_id": "c1", "member_ids": [a, b], "rationale": "Active pipeline tables"}],
        "unassigned_node_ids": rest,
    }
    with pytest.raises(ValueError):
        validate_result(partial_res, case)
    validate_result(partial_res, case, allow_unassigned=True)

    # Overlapping assignment across shards
    overlap_res = {
        "clusters": [
            {"cluster_id": "c1", "member_ids": [a, b], "rationale": "Pipeline 1"},
            {"cluster_id": "c2", "member_ids": [b, *rest], "rationale": "Pipeline 2 sharing stage table b"},
        ],
    }
    with pytest.raises(ValueError, match="one owner"):
        validate_result(overlap_res, case)
    overlap_res["shared_node_ids"] = [b]
    validate_result(overlap_res, case, allow_overlap=True)
