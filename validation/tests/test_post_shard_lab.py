from __future__ import annotations

import json
from pathlib import Path
import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.post_shard_lab import (
    SYNTHESIS_PACK_SCHEMA_VERSION,
    evaluate_post_shard_layer1,
    extract_post_shard_bundle,
    get_default_mock_synthesis_pack,
    load_synthesis_pack,
    run_hybrid_preclustering_and_routing,
    tokenize_mixed_text,
    validate_synthesis_pack,
)


def test_tokenize_mixed_text_extracts_identifiers_and_chinese_ngrams() -> None:
    tokens = tokenize_mixed_text("mart_db.order_ranking_summary_3m 近三月订单汇总指标")
    assert "order_ranking_summary_3m" in tokens
    assert "ranking" in tokens
    assert "近三" in tokens
    assert "订单" in tokens


def test_load_synthesis_pack_normalizes_mock_and_custom_packs(tmp_path: Path) -> None:
    mock_pack = load_synthesis_pack()
    assert mock_pack["schema_version"] == SYNTHESIS_PACK_SCHEMA_VERSION
    assert mock_pack["pack_kind"] == "mock_seed"
    assert len(mock_pack["macro_domains"]) == 8
    assert len(mock_pack["deferred_text_updates"]) == 12

    custom_path = tmp_path / "custom_pack.json"
    custom_path.write_text(
        json.dumps(
            {
                "pack_kind": "experiment_v1",
                "macro_domains": [{"domain_id": "dom_test", "title": "测试域", "summary": "测试域摘要", "shard_ids": []}],
                "deferred_text_updates": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = load_synthesis_pack(custom_path)
    assert loaded["schema_version"] == SYNTHESIS_PACK_SCHEMA_VERSION
    assert loaded["pack_kind"] == "experiment_v1"
    assert loaded["macro_domains"][0]["domain_id"] == "dom_test"


def test_post_processed_catalog_passes_layer1_gate_and_validates_provenance() -> None:
    catalog_dir = Path("data/catalogs/sample_macro_catalog_v1")
    if not catalog_dir.exists():
        catalog_dir = Path("data/catalog_archive/sample_macro_catalog_v1")
    prepare_dir = Path("runs/shard_macro_round3_v1/prepare")
    assembled_dir = Path("runs/shard_macro_round3_v1/assembled")
    if not catalog_dir.exists() or not prepare_dir.exists():
        return

    bundle = extract_post_shard_bundle(prepare_dir, assembled_dir, catalog_dir)
    assert bundle["core_shard_count"] == 26
    assert bundle["deferred_shard_count"] == 11
    assert any(d.get("owned_text_manifests") for d in bundle["deferred_shards"])

    routing = run_hybrid_preclustering_and_routing(bundle, target_domain_count=7)
    assert len(routing["candidate_domains"]) == 7
    assert len(routing["deferred_routing"]) == 11

    plan = json.loads((prepare_dir / "processing_plan.json").read_text(encoding="utf-8"))
    assets = load_knowledge_assets(catalog_dir)
    layer1 = evaluate_post_shard_layer1(assets, deferred_tasks=plan, processing_plan=plan)

    assert layer1["overall_layer1_score"] >= 0.95
    assert 5 <= layer1["E1_domain_granularity_and_entry"]["domain_count"] <= 10
    assert layer1["E3_deferred_and_coverage"]["node_coverage_ratio"] == 1.0
    assert layer1["E3_deferred_and_coverage"]["text_coverage_ratio"] == 1.0
    assert layer1["E3_deferred_and_coverage"]["deferred_completion_ratio"] == 1.0
    assert layer1["E2_core_shard_cohesion_diagnostic"]["score"] >= 0.98

    cand_assets = load_knowledge_assets(prepare_dir / plan["candidate_catalog"])
    report = validate_synthesis_pack(
        assets,
        get_default_mock_synthesis_pack(),
        plan=plan,
        candidate_assets=cand_assets,
        strict=True,
    )
    assert report["status"] == "valid"
    assert report["provenance_mismatch_count"] == 0
    assert report["basis_overclaim_count"] == 0
    assert report["unknown_target_count"] == 0

    corrupted_pack = get_default_mock_synthesis_pack()
    corrupted_pack["deferred_text_updates"]["text_e88654f0bf0c8904548adcc7"]["title"] = "错误映射表（近三月榜单数据_v2.xlsx）"
    corrupted_pack["deferred_node_updates"]["node_74102b077fb28ed8698eaca0"]["fields"][0]["basis"] = "verified"

    bad_report = validate_synthesis_pack(
        assets,
        corrupted_pack,
        plan=plan,
        candidate_assets=cand_assets,
        strict=False,
    )
    assert bad_report["status"] == "warnings_detected"
    assert bad_report["provenance_mismatch_count"] == 1
    assert bad_report["basis_overclaim_count"] == 1

    with pytest.raises(ValueError, match="Synthesis pack validation failed under strict mode"):
        validate_synthesis_pack(
            assets,
            corrupted_pack,
            plan=plan,
            candidate_assets=cand_assets,
            strict=True,
        )

