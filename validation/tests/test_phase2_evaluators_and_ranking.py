"""Unit tests for the modular Phase 2 D1-D4 Shard Evaluators and Multi-Variant Ranking engine.

Tests cover:
1. Independent execution of D1, D2, D3 intrinsic evaluators and D4 optional extrinsic evaluator;
2. Automatic fallback to intrinsic-only (D1-D3) mode with weight renormalization when
   external reference / calibration data is absent (general domain deployment);
3. Pluggable custom DimensionEvaluator subsystem replacement;
4. Hard Gate rejection of single-cluster and all-singleton extremes, plus exemption of
   `ddl_or_config_only` optional tables;
5. Pareto frontier tiering, epsilon-tolerant ordinal ranking, and Borda/minimax tie-breaking.
"""
from __future__ import annotations

import pytest
from copy import deepcopy

from plugins.db_kb.clustering_lab import (
    D1DataflowClarityEvaluator,
    D2BoundaryInterfaceEvaluator,
    D3BalanceDuplicationEvaluator,
    D4ExternalCalibrationEvaluator,
    DimensionEvaluator,
    build_partition_view,
    build_phase1_enrichment_bundle,
    evaluate_variant,
    load_phase2_config,
    prepare_case,
    rank_variants,
    render_ranking_markdown,
)
from plugins.db_kb.processing import prepare_asset_processing


def test_macro_only_shard_cannot_disappear_from_ranking_gate(enriched_synthetic_env):
    case, facts, _ = enriched_synthetic_env
    targets=case['target_node_ids']
    physical={'clusters':[{'cluster_id':'a','member_ids':targets[:2],'rationale':'a'},
                          {'cluster_id':'b','member_ids':targets[2:],'rationale':'b'}]}
    source=deepcopy(physical)
    source['clusters'].append({'cluster_id':'pipeline','member_ids':['atomic-pipeline'],'rationale':'pipe'})
    report=rank_variants({'candidate':physical},case=case,phase1_bundle=facts,
                         config={'hard_gates':{'max_core_shards':2}},source_partitions={'candidate':source})
    assert report['standings']==[]
    assert report['variant_reports']['candidate']['shard_count']==3
    assert 'source_partition_shard_count_exceeds_limit' in report['disqualified'][0]['violations']
    source['clusters'][0]['member_ids']=[]
    with pytest.raises(ValueError,match='unique nonempty'):
        rank_variants({'candidate':physical},case=case,phase1_bundle=facts,
                      source_partitions={'candidate':source})


@pytest.fixture
def enriched_synthetic_env(tmp_path):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "flow_orders.sql").write_text(
        "-- Order pipeline\n"
        "CREATE TABLE s1.stg_order (id INT, cid INT);\n"
        "INSERT INTO s1.stg_order SELECT id, cid FROM raw.orders;\n"
        "CREATE TABLE s2.mart_order (cid INT, cnt INT);\n"
        "INSERT INTO s2.mart_order SELECT cid, COUNT(*) FROM s2.stg_order GROUP BY cid;\n",
        encoding="utf-8",
    )
    (source / "flow_payments.sql").write_text(
        "-- Payment pipeline\n"
        "CREATE TABLE s2.stg_pay (id INT, cid INT, amt DECIMAL(10,2));\n"
        "INSERT INTO s2.stg_pay SELECT id, cid, amt FROM raw.payments;\n"
        "CREATE TABLE s2.mart_pay (cid INT, total_amt DECIMAL(10,2));\n"
        "INSERT INTO s2.mart_pay SELECT cid, SUM(amt) FROM s2.stg_pay GROUP BY cid;\n",
        encoding="utf-8",
    )
    (source / "ddl_only.sql").write_text(
        "CREATE TABLE s2.cfg_params (k VARCHAR(20), v VARCHAR(20));\n",
        encoding="utf-8",
    )
    (source / "notes.md").write_text(
        "# Docs\ns2.mart_order and s2.mart_pay are key deliverables.\n",
        encoding="utf-8",
    )
    bundle_dir = tmp_path / "bundle"
    prepare_asset_processing(source, bundle_dir)
    case_root = tmp_path / "case"
    case = prepare_case(bundle_dir, case_root)
    alignment = {
        "version": "schema-alignment-1",
        "groups": [
            {
                "canonical_schema": "s2",
                "schemas": ["s1", "s2"],
                "relationship": "migration",
            }
        ],
    }
    csv_path = tmp_path / "ref.csv"
    csv_path.write_text(
        "口径,序号,分类文件夹,整理后路径,原始相对路径,角色\n"
        "业务,05,订单专题,业务\\05\\flow_orders.sql,flow_orders.sql,主脚本\n"
        "加工,02,订单汇总,加工\\02\\flow_orders.sql,flow_orders.sql,主脚本\n"
        "业务,06,支付专题,业务\\06\\flow_payments.sql,flow_payments.sql,主脚本\n"
        "加工,03,支付汇总,加工\\03\\flow_payments.sql,flow_payments.sql,主脚本\n"
        "加工,14,DDL定义,加工\\14\\ddl_only.sql,ddl_only.sql,表结构\n"
        "业务,01,总览手册,业务\\01\\notes.md,notes.md,文档\n",
        encoding="utf-8-sig",
    )
    p1_with_ref = build_phase1_enrichment_bundle(
        case_root, schema_alignment=alignment, reference_csv_path=csv_path
    )
    p1_no_ref = build_phase1_enrichment_bundle(
        case_root, schema_alignment=alignment, reference_csv_path=None
    )
    return case, p1_with_ref, p1_no_ref


def _node_ids_by_suffix(case, suffix):
    return [t["node_id"] for t in case["tables"] if t["table_name"].endswith(suffix)]


def test_modular_d1_to_d4_evaluators_and_general_domain_fallback(enriched_synthetic_env):
    case, p1_with_ref, p1_no_ref = enriched_synthetic_env
    order_nodes = _node_ids_by_suffix(case, "stg_order") + _node_ids_by_suffix(case, "mart_order")
    pay_nodes = _node_ids_by_suffix(case, "stg_pay") + _node_ids_by_suffix(case, "mart_pay")

    # Note: `cfg_params` is `ddl_or_config_only` and left unassigned to verify optional table exemption!
    clean_result = {
        "clusters": [
            {"cluster_id": "shard_orders", "member_ids": sorted(set(order_nodes)), "rationale": "Order flow"},
            {"cluster_id": "shard_payments", "member_ids": sorted(set(pay_nodes)), "rationale": "Payment flow"},
        ],
    }

    # 1. General domain mode (no external reference pack, no manual judgments)
    rep_general = evaluate_variant(
        "clean_2_shards",
        clean_result,
        case=case,
        phase1_bundle=p1_no_ref,
        include_extrinsic=True,
    )
    assert rep_general["hard_gates"]["passed"] is True
    assert rep_general["hard_gates"]["optional_unassigned_core_count"] == 1
    assert rep_general["dimensions"]["D1_dataflow_clarity"]["score"] > 0.85
    assert rep_general["dimensions"]["D2_boundary_interface"]["score"] == 1.0
    assert rep_general["dimensions"]["D3_balance_and_duplication"]["score"] > 0.70
    assert rep_general["dimensions"]["D4_concordance_and_reference"]["status"] == "skipped_unavailable_in_context"
    assert rep_general["dimensions"]["D4_concordance_and_reference"]["score"] is None

    # 2. Benchmark mode (with external reference pack)
    rep_bench = evaluate_variant(
        "clean_2_shards",
        clean_result,
        case=case,
        phase1_bundle=p1_with_ref,
        include_extrinsic=True,
    )
    assert rep_bench["dimensions"]["D4_concordance_and_reference"]["status"] == "evaluated"
    assert rep_bench["dimensions"]["D4_concordance_and_reference"]["score"] > 0.90


def test_ranking_pareto_and_custom_subsystem_injection(enriched_synthetic_env):
    case, p1_with_ref, p1_no_ref = enriched_synthetic_env
    stg_order = _node_ids_by_suffix(case, "stg_order")
    mart_order = _node_ids_by_suffix(case, "mart_order")
    stg_pay = _node_ids_by_suffix(case, "stg_pay")
    mart_pay = _node_ids_by_suffix(case, "mart_pay")

    good_variant = {
        "clusters": [
            {"cluster_id": "s_order", "member_ids": sorted(set(stg_order + mart_order)), "rationale": "Order DAG"},
            {"cluster_id": "s_pay", "member_ids": sorted(set(stg_pay + mart_pay)), "rationale": "Pay DAG"},
        ],
    }
    # Cross-cut variant tears both pipelines across stages (stage1 vs stage2)
    torn_variant = {
        "clusters": [
            {"cluster_id": "s_stages", "member_ids": sorted(set(stg_order + stg_pay)), "rationale": "All staging"},
            {"cluster_id": "s_marts", "member_ids": sorted(set(mart_order + mart_pay)), "rationale": "All marts"},
        ],
    }
    degenerate_one = {
        "clusters": [
            {"cluster_id": "giant", "member_ids": list(case["target_node_ids"]), "rationale": "Single giant"},
        ],
    }

    variants = {
        "good_flow": good_variant,
        "torn_flow": torn_variant,
        "giant_extreme": degenerate_one,
    }

    # Test ranking in general domain intrinsic mode (no D4)
    rank_intr = rank_variants(variants, case=case, phase1_bundle=p1_no_ref)
    assert rank_intr["evaluation_mode"] == "intrinsic_only_D1_D2_D3"
    assert "D4_concordance_and_reference" not in rank_intr["active_dimensions"]
    assert abs(sum(rank_intr["normalized_dimension_weights"].values()) - 1.0) < 1e-5
    assert len(rank_intr["disqualified"]) == 1
    assert rank_intr["disqualified"][0]["variant_id"] == "giant_extreme"
    assert rank_intr["standings"][0]["variant_id"] == "good_flow"
    assert rank_intr["standings"][0]["pareto_tier"] == 1
    assert "good_flow" in render_ranking_markdown(rank_intr)

    # Test custom DimensionEvaluator injection (subsystem extensibility)
    class CustomD1Evaluator(DimensionEvaluator):
        dimension_id = "D1_dataflow_clarity"
        is_intrinsic = True

        def evaluate(self, partition_view, context, config):
            return {
                "dimension_id": self.dimension_id,
                "is_intrinsic": True,
                "status": "evaluated",
                "score": 0.99 if partition_view["shard_count"] == 2 else 0.50,
                "sub_metrics": {"custom_probe": 1.0},
            }

    custom_evs = {
        "D1_dataflow_clarity": CustomD1Evaluator(),
        "D2_boundary_interface": D2BoundaryInterfaceEvaluator(),
        "D3_balance_duplication": D3BalanceDuplicationEvaluator(),
    }
    ev_custom = evaluate_variant(
        "good_flow",
        good_variant,
        case=case,
        phase1_bundle=p1_no_ref,
        evaluators=custom_evs,
    )
    assert ev_custom["dimensions"]["D1_dataflow_clarity"]["score"] == 0.99
    assert ev_custom["dimensions"]["D1_dataflow_clarity"]["sub_metrics"]["custom_probe"] == 1.0


def test_macro_pipeline_d1_to_d4_and_operational_workload_ranking(enriched_synthetic_env, tmp_path):
    case, _, _ = enriched_synthetic_env
    case_root = tmp_path / "case"
    csv_path = tmp_path / "ref.csv"
    alignment = {
        "version": "schema-alignment-1",
        "groups": [{"canonical_schema": "s2", "schemas": ["s1", "s2"], "relationship": "migration"}],
    }

    macro_case = deepcopy(case)
    order_mart = _node_ids_by_suffix(case, "mart_order")[0]
    order_stg = _node_ids_by_suffix(case, "stg_order")[0]
    pay_mart = _node_ids_by_suffix(case, "mart_pay")[0]
    pay_nodes = _node_ids_by_suffix(case, "stg_pay") + _node_ids_by_suffix(case, "mart_pay")
    pipe_id = "node_pipe_order_sub"
    order_unit_ids = [
        u["unit_id"] for u in case["evidence_units"] if "flow_orders.sql" in u.get("rel_path", "")
    ]
    macro_case["pipeline_nodes"] = [
        {
            "node_id": pipe_id,
            "kind": "temp_pipeline",
            "cost": {"step_count": 6, "explanation_step_count": 6, "required_range_chars": 8000},
            "input_node_ids": [order_stg],
            "output_node_ids": [order_mart],
            "output_steps": [{"step_id": "step_out_1", "external_node_id": order_mart}],
            "structure_fingerprint": "fp_pipe_order",
        }
    ]
    macro_case["tables"].append(
        {
            "node_id": pipe_id,
            "table_name": f"__pipeline__.{pipe_id}",
            "metadata": {"object_kind": "temp_pipeline", "fields": []},
            "sql_facts": {"table_lifecycle": "core_produced"},
            "evidence_unit_ids": order_unit_ids,
        }
    )
    macro_case["target_node_ids"] = sorted(set(macro_case["target_node_ids"]) | {pipe_id})
    macro_case["macro_graph"] = {
        "node_ids": [t["node_id"] for t in macro_case["tables"]],
        "edges": [
            {"kind": "lineage", "from_node_id": order_stg, "to_node_id": pipe_id},
            {"kind": "lineage", "from_node_id": pipe_id, "to_node_id": order_mart},
        ],
    }

    macro_facts = build_phase1_enrichment_bundle(
        case_root, case_data=macro_case, schema_alignment=alignment, reference_csv_path=csv_path
    )
    profiles = {p["logical_node_id"]: p for p in macro_facts["outcome_anchors"]["table_profiles"]}
    assert pipe_id in profiles
    assert profiles[pipe_id]["object_kind"] == "temp_pipeline"
    assert profiles[pipe_id]["is_core_target"] is True
    assert profiles[pipe_id]["role_tier"] == "stage_interface_anchor"
    assert macro_facts["external_reference"]["logical_tables"][pipe_id]["dim1_specific"] == ["05"]

    balanced_variant = {
        "clusters": [
            {
                "cluster_id": "s_pipe",
                "member_ids": sorted(set(_node_ids_by_suffix(case, "stg_order") + [pipe_id])),
                "rationale": "Upstream staging + pipeline shard",
            },
            {"cluster_id": "s_order", "member_ids": [order_mart]},
            {"cluster_id": "s_pay", "member_ids": sorted(set(pay_nodes))},
        ]
    }
    overloaded_variant = {
        "clusters": [
            {
                "cluster_id": "s_mega",
                "member_ids": sorted(set(_node_ids_by_suffix(case, "stg_order") + [order_mart, pipe_id])),
            },
            {"cluster_id": "s_pay", "member_ids": sorted(set(pay_nodes))},
        ]
    }
    op_reports = {
        "balanced": {
            "tasks": {
                "s_pipe": {"source_range_union_chars": 85000},
                "s_order": {"source_range_union_chars": 50000},
                "s_pay": {"source_range_union_chars": 35000},
            }
        },
        "overloaded": {
            "tasks": {
                "s_mega": {"source_range_union_chars": 420000},
                "s_pay": {"source_range_union_chars": 35000},
            }
        },
    }
    ranked = rank_variants(
        {"balanced": balanced_variant, "overloaded": overloaded_variant},
        case=macro_case,
        phase1_bundle=macro_facts,
        operational_reports=op_reports,
    )
    d3_bal = ranked["variant_reports"]["balanced"]["dimensions"]["D3_balance_and_duplication"]["score"]
    d3_ovr = ranked["variant_reports"]["overloaded"]["dimensions"]["D3_balance_and_duplication"]["score"]
    assert d3_bal > d3_ovr
    assert (
        ranked["variant_reports"]["overloaded"]["dimensions"]["D3_balance_and_duplication"]["sub_metrics"][
            "max_shard_evidence_chars"
        ]
        == 420000
    )
    assert (
        ranked["variant_reports"]["balanced"]["dimensions"]["D2_boundary_interface"]["sub_metrics"][
            "quotient_dag_acyclicity"
        ]
        == 1.0
    )

