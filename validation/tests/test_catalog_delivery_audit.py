from copy import deepcopy
import hashlib
import json
from pathlib import Path
import zipfile

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.delivery_audit import (
    audit_catalog, distribution, encoded_metrics, evidence_metrics,
    merge_candidates, query_report, source_report,
)
from plugins.db_kb.tools import _json_out


def test_handler_serializer_counts_unicode_and_indentation():
    payload = {"字段": ["🙂", "说明"]}
    response = _json_out(payload)
    assert encoded_metrics(payload) == {"characters": len(response), "utf8_bytes": len(response.encode("utf-8"))}
    assert encoded_metrics(payload)["characters"] > len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    assert distribution([10, 50_000, 50_001])["over_50000_fraction"] == 1 / 3
    assert distribution([])["p95"] is None


def test_audit_does_not_count_processing_index_as_original_material(asset_root, tmp_path):
    workbench = asset_root / "sources/processing"
    workbench.mkdir()
    (workbench / "index.json").write_text("x" * 60_000, encoding="utf-8")
    original = asset_root / "graph/nodes.yaml"
    before = original.read_bytes()
    result = audit_catalog(asset_root, tmp_path / "audit")
    sizes = json.loads((tmp_path / "audit/size.json").read_text(encoding="utf-8"))
    assert sizes["groups"]["processing_workbench"]["bytes"] == 60_000
    assert sizes["source_comparison"]["original_material_denominator"]["status"] == "indeterminate"
    assert sizes["generated_to_declared_unique_source_bytes"] is None
    assert sizes["source_comparison"]["registered_snapshot_unique_bytes"] == 0
    assert original.read_bytes() == before
    assert result["query_errors"] == 0
    assert result["query_cohorts"]["new_default"]["availability"] == "not_measured"
    with pytest.raises(ValueError, match="outside"):
        audit_catalog(asset_root, asset_root / "report")
    with pytest.raises(ValueError, match="original-material"):
        audit_catalog(asset_root, tmp_path / "originals/reports", source_root=tmp_path / "originals")


def test_source_dedup_and_archive_bytes_have_separate_denominators(asset_root, tmp_path):
    assets = load_knowledge_assets(asset_root)
    source = tmp_path / "originals"
    source.mkdir()
    (source / "one.sql").write_bytes(b"select 1;\n")
    (source / "duplicate.sql").write_bytes(b"select 1;\n")
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as stream:
        stream.write(source / "one.sql", "one.sql")
        stream.write(source / "duplicate.sql", "duplicate.sql")
    report = source_report(assets, source_root=source, source_package=archive)
    original = report["original_material_denominator"]
    assert original["expanded_bytes"] == 20
    assert original["unique_bytes"] == 10
    assert report["original_package"]["bytes"] == archive.stat().st_size
    assert report["original_package"]["expanded_bytes"] == 20
    with pytest.raises(ValueError, match="not a Catalog"):
        source_report(assets, source_root=asset_root / "sources")
    with pytest.raises(ValueError, match="parent containing"):
        source_report(assets, source_root=asset_root.parent)


def test_candidates_never_apply_or_assume_field_compatibility(asset_root):
    assets = load_knowledge_assets(asset_root)
    original = assets.nodes["shipment"]
    original.raw["object"].update(schema="a", name="target", fully_qualified_name="a.target")
    second = deepcopy(original)
    second.raw["node_id"] = "second"
    second.raw["object"].update(schema="b", fully_qualified_name="b.target")
    second.raw["fields"][0]["data_type"] = "INTEGER"
    assets.nodes["second"] = second
    alignment = {"version": "schema-alignment-1", "groups": [{"canonical_schema": "a", "schemas": ["a", "b"], "relationship": "equivalent"}]}
    report = merge_candidates(assets, alignment)
    assert report["candidate_group_count"] == report["configuration_covered_groups"] == 1
    assert report["groups"][0]["field_type_conflicts"][0]["field"] == "id"
    assert report["applied"] is False
    assert "second" in assets.nodes


def test_evidence_duplicates_are_counted_only_within_scope():
    row = {"source_version_id": "s", "locator": {"anchors": [{"anchor_kind": "paragraph", "anchor": "p1"}]}}
    report = evidence_metrics({"evidence": [row, row], "fields": [{"evidence": [row]}]})
    assert report["records"] == 3
    assert report["exact_duplicates_within_scope"] == 1
    assert report["anchor_count"] == 3


def test_full_query_coverage_and_explicit_errors_are_reported(asset_root):
    assets = load_knowledge_assets(asset_root)
    report = query_report(assets, full=True, search_queries=["shipment"])
    assert all(row["complete"] for row in report["coverage"].values())
    row = next(row for row in report["rows"] if row["mode"] == "node" and row["id"] == "shipment")
    assert row["characters"] == len(_json_out(assets.node_detail("shipment")))
    assets.node_detail = lambda value: (_ for _ in ()).throw(ValueError("fixture invalid"))
    broken = query_report(assets, full=True)
    assert broken["cohorts"]["legacy_compatibility"]["errors"] == len(assets.nodes)
    assert broken["coverage"]["node"]["complete"] is False


def test_frozen_unit_line_ranges_count_union_not_index_bytes(asset_root):
    assets = load_knowledge_assets(asset_root)
    directory = asset_root / "sources/processing"
    directory.mkdir()
    source = "abc\ndef"
    (directory / "original.sql").write_bytes(source.encode("utf-8"))
    assets.source_versions["src-v1"].raw.update(snapshot_path="sources/processing/original.sql", encoding="utf-8", sha256=hashlib.sha256(source.encode()).hexdigest())
    rows = []
    for identity, text, lines in (("one", "abc\ndef", [1, 2]), ("two", "def", [2, 2])):
        (directory / f"{identity}.txt").write_bytes(text.encode("utf-8"))
        rows.append({"unit_id": identity, "source_version_id": "src-v1", "text_path": f"sources/processing/{identity}.txt", "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "locator": {"lines": lines}})
    (directory / "index.json").write_text(json.dumps({"units": rows, "sql_structure": "x" * 10000}), encoding="utf-8")
    report = source_report(assets, include_processing_index=True)
    assert report["registered_snapshot_unique_bytes"] == 7
    assert report["readable_source"]["C_source"] == 7
    assert report["readable_source"]["deduplicated_unit_characters"] == 10


def test_text_file_name_is_not_used_as_asset_identity(asset_root, tmp_path):
    (asset_root / "texts/metric.md").rename(asset_root / "texts/other-name.md")
    audit_catalog(asset_root, tmp_path / "audit")
    size = json.loads((tmp_path / "audit/size.json").read_text(encoding="utf-8"))
    text = next(row for row in size["asset_rows"] if row["kind"] == "text")
    assert text["id"] == "metric"
    assert text["path"] == "texts/other-name.md"
    assert text["frontmatter_characters"] > text["body_characters"]


def test_new_read_audit_uses_compact_handler_contract_and_complete_coverage(asset_root):
    from plugins.db_kb.asset_tools import invoke_read
    assets = load_knowledge_assets(asset_root)
    report = query_report(assets, full=True, measure_new_tools=True, search_queries=["shipment"])
    assert report["cohorts"]["new_default"]["errors"] == 0
    assert all(row["complete"] for row in report["new_read_coverage"].values())
    row = next(row for row in report["rows"] if row["mode"] == "db_kb_get_node" and row["id"] == "shipment")
    expected = json.dumps(invoke_read("db_kb_get_node", assets, {"target": "shipment"}), ensure_ascii=False, separators=(",", ":"))
    assert row["characters"] == len(expected) and row["serializer"] == "compact_handler"
    assert report["representative_navigation_chains"]
    assert all(chain["call_count"] == 3 and chain["errors"] == 0 for chain in report["representative_navigation_chains"])
    reused = query_report(assets, full=True, measure_new_tools=True, reuse_projection_snapshot=True, search_queries=["shipment"])
    assert reused["projection_snapshot_reuse"]["enabled"]
    assert len(reused["projection_snapshot_reuse"]["equivalence_checks"]) == 5
    assert all(row["same_final_compact_response"] for row in reused["projection_snapshot_reuse"]["equivalence_checks"])
    # Snapshot reuse applies to the five projections. High-order v2 responses
    # include real elapsed/byte metrics whose digit width legitimately varies.
    projection_modes = {f"db_kb_get_{kind}" for kind in ("catalog", "domain", "node", "edge", "text")}
    def projection_sizes(value):
        return [(row["mode"], row["id"], row["characters"], row["utf8_bytes"])
                for row in value["rows"] if row["cohort"] == "new_default" and row["mode"] in projection_modes]
    assert projection_sizes(reused) == projection_sizes(report)
