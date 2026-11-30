"""Unit tests for Phase 3 Round 1 candidate strategy (`anchor_relation_profile`)."""
from __future__ import annotations

from plugins.db_kb.clustering_lab.contracts import validate_result
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features, restore_result
from plugins.db_kb.shard_clustering.anchor_relation_profile import (
    anchor_relation_strategy,
    resolve_parameters,
)


def _synthetic_case_and_bodies() -> tuple[dict, dict[str, str]]:
    """Build a synthetic case with a produced utility hub, two downstream pipelines,
    an oversized multi-stage pipeline, and a pure-DDL table."""
    tables = [
        # Produced utility hub (read by many families)
        {
            "node_id": "node_util_cal",
            "table_name": "dw.util_calendar",
            "metadata": {"title": "通用日历表", "fields": [{"field_id": "dt", "name": "dt"}]},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_cal"],
        },
        # Pipeline A: 2 tables
        {
            "node_id": "node_pipe_a_stg",
            "table_name": "dw.pipe_a_stage",
            "metadata": {"title": "A流程中间表", "fields": [{"field_id": "id", "name": "id"}]},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_a1"],
        },
        {
            "node_id": "node_pipe_a_out",
            "table_name": "dw.pipe_a_output",
            "metadata": {"title": "A流程结果表", "fields": [{"field_id": "id", "name": "id"}]},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_a2"],
        },
        # Pipeline B: 2 tables
        {
            "node_id": "node_pipe_b_stg",
            "table_name": "dw.pipe_b_stage",
            "metadata": {"title": "B流程中间表", "fields": [{"field_id": "id", "name": "id"}]},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_b1"],
        },
        {
            "node_id": "node_pipe_b_out",
            "table_name": "dw.pipe_b_output",
            "metadata": {"title": "B流程结果表", "fields": [{"field_id": "id", "name": "id"}]},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_b2"],
        },
        # Pure DDL table with no active transformations
        {
            "node_id": "node_ddl_log",
            "table_name": "dw.standalone_audit_log",
            "metadata": {"title": "独立审计日志表", "fields": []},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": ["u_ddl"],
        },
    ]

    families = [
        {
            "family_id": "fam_cal",
            "family_key": "cal_build",
            "metadata": {
                "files": ["00_cal/build_cal.sql"],
                "read_tables": [],
                "written_tables": ["dw.util_calendar"],
            },
            "evidence_unit_ids": ["u_cal"],
        },
        {
            "family_id": "fam_a1",
            "family_key": "pipe_a_step1",
            "metadata": {
                "files": ["01_pipe_a/step1.sql"],
                "read_tables": ["dw.util_calendar"],
                "written_tables": ["dw.pipe_a_stage"],
            },
            "evidence_unit_ids": ["u_a1"],
        },
        {
            "family_id": "fam_a2",
            "family_key": "pipe_a_step2",
            "metadata": {
                "files": ["01_pipe_a/step2.sql"],
                "read_tables": ["dw.util_calendar", "dw.pipe_a_stage"],
                "written_tables": ["dw.pipe_a_output"],
            },
            "evidence_unit_ids": ["u_a2"],
        },
        {
            "family_id": "fam_b1",
            "family_key": "pipe_b_step1",
            "metadata": {
                "files": ["02_pipe_b/step1.sql"],
                "read_tables": ["dw.util_calendar"],
                "written_tables": ["dw.pipe_b_stage"],
            },
            "evidence_unit_ids": ["u_b1"],
        },
        {
            "family_id": "fam_b2",
            "family_key": "pipe_b_step2",
            "metadata": {
                "files": ["02_pipe_b/step2.sql"],
                "read_tables": ["dw.util_calendar", "dw.pipe_b_stage"],
                "written_tables": ["dw.pipe_b_output"],
            },
            "evidence_unit_ids": ["u_b2"],
        },
        {
            "family_id": "fam_ddl_bulk",
            "family_key": "ddl_bulk",
            "metadata": {
                "files": ["99_ddl/all_tables.sql"],
                "read_tables": [],
                "written_tables": [
                    "dw.util_calendar",
                    "dw.pipe_a_stage",
                    "dw.pipe_a_output",
                    "dw.pipe_b_stage",
                    "dw.pipe_b_output",
                    "dw.standalone_audit_log",
                ],
            },
            "evidence_unit_ids": ["u_ddl"],
        },
    ]

    units = [
        {
            "unit_id": "u_cal",
            "source_version_id": "s1",
            "rel_path": "00_cal/build_cal.sql",
            "rel_paths": ["00_cal/build_cal.sql"],
            "locator": {"lines": [1, 5], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "build_cal",
            "text_path": "evidence/u_cal.txt",
            "text_sha256": "h1",
            "char_count": 60,
            "target_tables": ["dw.util_calendar"],
        },
        {
            "unit_id": "u_a1",
            "source_version_id": "s2",
            "rel_path": "01_pipe_a/step1.sql",
            "rel_paths": ["01_pipe_a/step1.sql"],
            "locator": {"lines": [1, 5], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "a1",
            "text_path": "evidence/u_a1.txt",
            "text_sha256": "h2",
            "char_count": 80,
            "target_tables": ["dw.util_calendar", "dw.pipe_a_stage"],
        },
        {
            "unit_id": "u_a2",
            "source_version_id": "s3",
            "rel_path": "01_pipe_a/step2.sql",
            "rel_paths": ["01_pipe_a/step2.sql"],
            "locator": {"lines": [1, 5], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "a2",
            "text_path": "evidence/u_a2.txt",
            "text_sha256": "h3",
            "char_count": 90,
            "target_tables": ["dw.util_calendar", "dw.pipe_a_stage", "dw.pipe_a_output"],
        },
        {
            "unit_id": "u_b1",
            "source_version_id": "s4",
            "rel_path": "02_pipe_b/step1.sql",
            "rel_paths": ["02_pipe_b/step1.sql"],
            "locator": {"lines": [1, 5], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "b1",
            "text_path": "evidence/u_b1.txt",
            "text_sha256": "h4",
            "char_count": 80,
            "target_tables": ["dw.util_calendar", "dw.pipe_b_stage"],
        },
        {
            "unit_id": "u_b2",
            "source_version_id": "s5",
            "rel_path": "02_pipe_b/step2.sql",
            "rel_paths": ["02_pipe_b/step2.sql"],
            "locator": {"lines": [1, 5], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "b2",
            "text_path": "evidence/u_b2.txt",
            "text_sha256": "h5",
            "char_count": 90,
            "target_tables": ["dw.util_calendar", "dw.pipe_b_stage", "dw.pipe_b_output"],
        },
        {
            "unit_id": "u_ddl",
            "source_version_id": "s6",
            "rel_path": "99_ddl/all_tables.sql",
            "rel_paths": ["99_ddl/all_tables.sql"],
            "locator": {"lines": [1, 10], "statement_index": 1},
            "kind": "sql_statement",
            "format": "sql",
            "title": "ddl",
            "text_path": "evidence/u_ddl.txt",
            "text_sha256": "h6",
            "char_count": 120,
            "target_tables": ["dw.standalone_audit_log"],
        },
    ]

    case = {
        "case_id": "case_synth_p3",
        "tables": tables,
        "families": families,
        "documents": [],
        "evidence_units": units,
        "target_node_ids": [t["node_id"] for t in tables],
        "sql_view": {
            "compressed_lineage_edges": [
                {"from_table": "dw.util_calendar", "to_table": "dw.pipe_a_stage", "via_compressed_tables": []},
                {"from_table": "dw.pipe_a_stage", "to_table": "dw.pipe_a_output", "via_compressed_tables": []},
                {"from_table": "dw.util_calendar", "to_table": "dw.pipe_b_stage", "via_compressed_tables": []},
                {"from_table": "dw.pipe_b_stage", "to_table": "dw.pipe_b_output", "via_compressed_tables": []},
            ]
        },
        "provenance": {"source_fingerprint": "fp_synth_p3"},
    }
    bodies = {
        "u_cal": "INSERT INTO dw.util_calendar SELECT current_date;",
        "u_a1": "INSERT INTO dw.pipe_a_stage SELECT * FROM dw.util_calendar;",
        "u_a2": "INSERT INTO dw.pipe_a_output SELECT * FROM dw.pipe_a_stage JOIN dw.util_calendar;",
        "u_b1": "INSERT INTO dw.pipe_b_stage SELECT * FROM dw.util_calendar;",
        "u_b2": "INSERT INTO dw.pipe_b_output SELECT * FROM dw.pipe_b_stage JOIN dw.util_calendar;",
        "u_ddl": "CREATE TABLE dw.standalone_audit_log (id int);",
    }
    return case, bodies


def test_anchor_relation_profile_hub_isolation_and_ddl_deferral() -> None:
    case, bodies = _synthetic_case_and_bodies()
    fset = build_feature_set(case, bodies)
    proj = project_features(fset, ["S", "D", "T", "P"])

    raw_res = anchor_relation_strategy(
        proj,
        parameters={
            "hub_reader_family_floor": 4,
            "defer_unattached_ddl": True,
            "ddl_attach_floor": 0.50,
        },
        features={"status": "disabled"},
    )
    restored = restore_result(raw_res, fset, ["S", "D", "T", "P"])
    validate_result(restored, case, allow_unassigned=True)

    member_sets = [set(c["member_ids"]) for c in restored["clusters"]]
    # Pipeline A and Pipeline B must NOT be glued together by `node_util_cal`
    assert {"node_pipe_a_stg", "node_pipe_a_out"} in member_sets
    assert {"node_pipe_b_stg", "node_pipe_b_out"} in member_sets
    assert {"node_util_calendar" if False else "node_util_cal"} in member_sets
    # Pure DDL table with no active pipeline is cleanly deferred
    assert restored.get("unassigned_node_ids") == ["node_ddl_log"]


def test_parameter_validation() -> None:
    params = resolve_parameters({"fusion": "coarse_domain", "max_shard_active_tables": 15})
    assert params["fusion"] == "coarse_domain"
    assert params["max_shard_active_tables"] == 15
