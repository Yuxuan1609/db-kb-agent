"""Semantic reads preserve business content without repeating authoritative raw."""
from copy import deepcopy
import json

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode, TextAsset
from plugins.db_kb.asset_projection import Projection, StaleCatalogError, get_node, get_text
from test_pipeline_compiler import pipeline_bundle


def test_node_definition_fields_and_named_neighbors_fit_without_duplicate_evidence(asset_root):
    assets = load_knowledge_assets(asset_root)
    raw = assets.nodes["daily_dispatch"].raw
    raw["business_definition"] = "按日汇总已发运件数，粒度为日期和仓库。"
    raw["fields"] = [{"field_id": f"f{i}", "name": f"f{i}", "data_type": "decimal",
                      "comment": f"业务字段 {i}", "usage_note": "按统计日计算", "basis": "direct",
                      "evidence": [{"source_version_id": "src-v1", "locator": {"lines": [2, 8],
                                   "anchors": [{"anchor": f"word/document.xml#p[{j}]", "body_path": "x" * 100} for j in range(50)]}}]}
                     for i in range(58)]
    before = json.dumps(raw, ensure_ascii=False)
    result = get_node(assets, "ops.daily_dispatch")
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    assert len(before) > 400_000 and len(serialized) < 20_000
    assert result["business_definition"] == raw["business_definition"]
    assert [row["name"] for row in result["fields"]] == [f"f{i}" for i in range(58)]
    assert {row["nodes"][0]["name"] for row in result["upstream"]} == {"ops.shipment", "ops.calendar"}
    assert "word/document.xml" not in serialized and '"raw"' not in serialized and '"blocks"' not in serialized
    assert result["provenance"]["reference_count"] == 59
    assert json.dumps(raw, ensure_ascii=False) == before


def test_fields_continuations_are_complete_and_bound_to_authoritative_snapshot(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["fields"] = [{"field_id": f"f{i}", "name": f"f{i}"} for i in range(7)]
    first = get_node(assets, "shipment", section="fields", limit=2)
    collected = first["fields"][:]
    page = first["pages"]["fields"]
    while page["next_query"]:
        result = get_node(assets, **page["next_query"])
        collected += result["fields"]
        page = result["pages"]["fields"]
    assert [field["field_id"] for field in collected] == [f"f{i}" for i in range(7)]
    assert not page["next_query"]
    assets.nodes["shipment"].raw["business_definition"] = "changed"
    with pytest.raises(StaleCatalogError):
        get_node(assets, **first["pages"]["fields"]["next_query"])


def test_text_body_claims_open_kind_and_source_versions_are_independent_pages(asset_root):
    assets = load_knowledge_assets(asset_root)
    text = assets.texts["metric"]
    text.body = "abcdefghijk"
    text.raw["kind"] = "runbook"
    text.raw["claims"] = [{"claim_id": f"c{i}", "statement": f"Rule {i}", "basis": "direct",
                            "evidence": [{"source_version_id": "src-v1", "locator": {"lines": [i + 1, i + 2]}}]}
                           for i in range(4)]
    first = get_text(assets, "metric", body_limit=4, limit=2)
    assert first["kind"] == "runbook" and first["body"] == "abcd"
    assert first["claims"][0]["statement"] == "Rule 0"
    assert "evidence" not in first["claims"][0]
    assert get_text(assets, **first["pages"]["body"]["next_query"])["body"] == "efgh"
    assert get_text(assets, **first["pages"]["claims"]["next_query"])["claims"][0]["claim_id"] == "c2"
    assert "raw_previews" not in first


def test_script_source_is_not_implicitly_embedded_and_explicit_preview_is_bounded(asset_root):
    assets = load_knowledge_assets(asset_root)
    code_path = asset_root / "scripts/probe/v1.sql"
    code_path.parent.mkdir(parents=True)
    code_path.write_text("SELECT 1;\n" * 5000, encoding="utf-8")
    assets.texts["probe"] = TextAsset(raw={"text_id": "probe", "title": "Probe", "kind": "script",
                                         "script_versions": [{"version_id": "v1", "code_path": "scripts/probe/v1.sql",
                                                              "validation": {"status": "unexecuted"}}]}, body="Usage explanation")
    assert "SELECT" not in json.dumps(get_text(assets, "probe"))
    explicit = get_text(assets, "probe", include_raw_preview=True)
    assert explicit["raw_previews"][0]["line_count"] == 20
    assert explicit["raw_previews"][0]["partial"]
    assert explicit["script_versions"][0]["validation"]["status"] == "unexecuted"


def test_domain_keeps_unknown_roles_independent_texts_and_all_members(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["position"] = {"stage": "reference", "basis": "inferred"}
    assets.texts["independent"] = TextAsset(raw={"text_id": "independent", "title": "Independent", "kind": "runbook",
                                               "domain_ids": [], "links": []}, body="Standalone knowledge")
    projection = Projection(assets)
    domain = projection.get_domain("dispatch")
    assert "reference" in domain["objects"] and "unknown" in domain["objects"]
    assert domain["texts"][0]["kind"] == "metric"
    catalog = projection.get_catalog()
    assert "independent" in {row["text_id"] for row in catalog["global_texts"]}
    assert len(catalog["domains"]) == 2


def test_pipeline_dependency_order_and_local_semantics_are_preserved(tmp_path):
    _, root, _, _ = pipeline_bundle(tmp_path)
    assets = load_knowledge_assets(root)
    graph = assets.pipeline_subgraphs["pipe"]
    graph["records"]["step"]["semantic"] = {"summary": "Preserves input identifier", "basis": "direct",
                                              "field_mappings": [{"from_local_id": "input", "from_field": "id",
                                                                  "to_local_id": "output", "to_field": "id"}]}
    projection = Projection(assets)
    pipeline = projection.get_node("pipe")["pipeline"]
    assert [row["local_id"] for row in pipeline["records"]] == ["input", "step", "output"]
    assert pipeline["boundaries"]["input"][0]["node_id"] == "raw"
    local = projection.get_node("pipe", local_id="step")["pipeline"]["records"][0]
    assert local["semantic"]["field_mappings"][0]["to_local_id"] == "output"
    graph["relations"].append({"from_local_id": "output", "to_local_id": "input"})
    assert Projection(assets).get_node("pipe")["pipeline"]["topology_status"] == "cycle_detected"


@pytest.mark.parametrize("kwargs", [{"offset": -1}, {"limit": 0}, {"limit": True}, {"section": "raw"}])
def test_invalid_pagination_or_sections_do_not_expose_raw(asset_root, kwargs):
    with pytest.raises(ValueError):
        get_node(load_knowledge_assets(asset_root), "shipment", **kwargs)


def test_pair_edge_queries_keep_parallel_conversions_separate(asset_root):
    assets = load_knowledge_assets(asset_root)
    edge = deepcopy(assets.edges["lineage-shipment"])
    edge.raw.update(edge_id="second-conversion", transformation_id="other-rebuild", summary="Another process")
    assets.edges["second-conversion"] = edge
    result = Projection(assets).get_edge(from_node="ops.shipment", to_node="ops.daily_dispatch")
    assert {row["edge_id"] for row in result["edges"]} == {"lineage-shipment", "second-conversion"}
    assert result["pages"]["edges"]["total"] == 2


def test_scoped_field_variants_have_independent_complete_continuations(asset_root):
    assets = load_knowledge_assets(asset_root)
    field = assets.nodes["shipment"].raw["fields"][0]
    field.setdefault("extensions", {}).setdefault("db_kb", {})["logical"] = {
        "variant_assertions": [{"origin_id": f"archive_{i}", "values": {"comment": f"Scoped rule {i}"}} for i in range(5)]}
    first = get_node(assets, "shipment", section="variant_assertions", field_id="id", limit=2)
    rows = first["variant_assertions"][:]
    page = first["pages"]["variant_assertions"]
    while page["next_query"]:
        assert page["next_query"]["field_id"] == "id"
        result = get_node(assets, **page["next_query"])
        rows.extend(result["variant_assertions"])
        page = result["pages"]["variant_assertions"]
    assert [row["values"]["comment"] for row in rows] == [f"Scoped rule {i}" for i in range(5)]
    normal = get_node(assets, "shipment")
    assert normal["fields"][0]["variant_query"]["field_id"] == "id"
    assert "variant" in normal["fields"][0]["variant_note"]


def test_opaque_pipeline_name_uses_registered_script_and_keeps_anchor_address(tmp_path):
    _, root, _, _ = pipeline_bundle(tmp_path)
    assets = load_knowledge_assets(root)
    assets.nodes["pipe"].raw.update(title="加工管道 (3 个内部表)")
    assets.nodes["pipe"].raw["object"]["name"] = "pipe"
    assets.texts["bound-script"] = TextAsset(raw={"text_id": "bound-script", "kind": "script",
                                                  "title": "Monthly outbound ranking.sql",
                                                  "links": [{"target_type": "node", "target_id": "pipe", "role": "describes"}]}, body="Registered script")
    assets.metadata["domains"] = {"processing": {"name": "Processing", "node_ids": ["pipe"], "entry_node_ids": ["pipe"]}}
    projection = Projection(assets)
    identity = projection.identities["pipe"]
    assert "Monthly outbound ranking.sql" in identity["name"] and identity["title"] != "pipe"
    assert identity["display_name_source"] == "bound_script_title"
    neighbor = next(node for row in projection.get_node("raw")["downstream"] for node in row["nodes"] if node["node_id"] == "pipe")
    assert neighbor["node_id"] == "pipe" and "Monthly outbound ranking.sql" in neighbor["name"]
    anchor = projection.get_catalog()["domains"][0]["anchors"][0]
    assert anchor["node_id"] == "pipe" and anchor["name"] == identity["name"]


def test_opaque_pipeline_name_falls_back_to_actual_source_filename_then_definition(tmp_path):
    _, root, _, _ = pipeline_bundle(tmp_path)
    assets = load_knowledge_assets(root)
    assets.nodes["pipe"].raw.update(title="pipe", business_definition="Ranks outbound messages through temporary steps")
    assets.nodes["pipe"].raw["object"]["name"] = "pipe"
    assets.texts = {tid: text for tid, text in assets.texts.items() if text.raw.get("kind") != "script"}
    version = next(iter(assets.pipeline_subgraphs["pipe"]["records"].values()))["source_version_id"]
    assets.occurrences = {version: [{"path": "C:\\materials\\sql\\outbound_rules.sql"}]}
    result = Projection(assets).get_node("pipe")["identity"]
    assert "outbound_rules.sql" in result["name"] and result["display_name_source"] == "source_filename"
    assets.occurrences = {}
    result = Projection(assets).get_node("pipe")["identity"]
    assert "Ranks outbound messages" in result["name"] and result["display_name_source"] == "business_definition"
