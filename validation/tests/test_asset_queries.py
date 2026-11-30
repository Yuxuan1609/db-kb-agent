from copy import deepcopy
import hashlib
import json

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge, TextAsset
from plugins.db_kb.asset_projection import StaleCatalogError
from plugins.db_kb.asset_queries import get_lineage_context, inspect_script, search
from plugins.db_kb.catalog_files import CatalogFiles


def search_rows(result):
    return sorted((row for domain in result["domains"] for row in domain["assets"]),
                  key=lambda row: row["global_rank"])


def pair(result, source, target):
    seeds = {seed["input"]: seed["seed_ref"] for seed in result["seeds"]}
    return next(row for row in result["pair_results"]
                if row["from_seed_ref"] == seeds[source] and row["to_seed_ref"] == seeds[target])


def add_script(assets, identity, code, *, node_id="shipment", version="v1"):
    path = assets.root / "scripts" / identity / f"{version}.sql"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode("utf-8"))
    row = {"version_id": version, "source_version_id": "src-v1",
           "code_path": path.relative_to(assets.root).as_posix(),
           "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
           "validation": {"status": "unexecuted"}}
    if identity in assets.texts:
        assets.texts[identity].raw["script_versions"].append(row)
    else:
        assets.texts[identity] = TextAsset({"text_id": identity, "kind": "script", "title": identity,
             "links": [{"target_type": "node", "target_id": node_id, "role": "describes"}],
             "script_versions": [row]}, "Registered script explanation")
    return path


def test_search_multiword_identity_field_and_independent_text(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw.update(title="产品推荐结果", business_definition="客户推荐结果按日输出")
    assets.nodes["shipment"].raw["fields"][0].update(name="customer_id", usage_note="客户唯一标识")
    assets.nodes["shipment"].raw["extensions"]["db_kb"] = {"logical": {"aliases": ["old.shipment"]}}
    assets.texts["independent"] = TextAsset({"text_id": "independent", "kind": "runbook", "title": "独立运维知识", "links": []}, "客户推荐失败处理流程")
    matched = search(assets, "客户 推荐")
    assert search_rows(matched)[0]["asset_id"] == "shipment"
    assert {row["asset_id"] for row in search_rows(matched)} >= {"shipment", "independent"}
    assert search_rows(search(assets, "old.shipment"))[0]["asset_id"] == "shipment"
    field = search(assets, "customer_id", asset_kinds=["field"])
    assert search_rows(field)[0]["asset_kind"] == "node"
    assert all(hit["scope"] == "fields" for hit in search_rows(field)[0]["matches"])
    assert search_rows(search(assets, "失败", asset_kinds=["runbook"]))[0]["asset_id"] == "independent"
    assert search_rows(search(assets, "失败", domain_id="dispatch")) == []
    assert len(json.dumps(matched, ensure_ascii=False).encode("utf-8")) < 50000


def test_search_pagination_is_stable_and_checks_fingerprint(asset_root):
    assets = load_knowledge_assets(asset_root)
    first = search(assets, "id", limit=1)
    assert first["page"]["next_query"]
    second = search(assets, **first["page"]["next_query"]["arguments"])
    assert search_rows(first)[0]["asset_id"] != search_rows(second)[0]["asset_id"]
    assets.nodes["shipment"].raw["title"] = "Changed"
    assert search(assets, **first["page"]["next_query"]["arguments"])["error_code"] == "stale_catalog"
    assert search(assets, " ")["error_code"] == "invalid_arguments"


def test_logical_lineage_bounds_return_partial_unknown_not_false_absence(asset_root):
    assets = load_knowledge_assets(asset_root)
    shallow = get_lineage_context(assets, "shipment", to_target="daily_dispatch", max_hops=0)
    assert pair(shallow, "shipment", "daily_dispatch")["exact_trace_status"] == "unknown" and shallow["partial"]
    full = get_lineage_context(assets, "shipment", to_target="daily_dispatch", max_hops=2)
    assert pair(full, "shipment", "daily_dispatch")["logical_connectivity"] == "connected"
    assert full["paths"][0]["node_keys"] == ["shipment", "daily_dispatch"]
    bounded = get_lineage_context(assets, "daily_dispatch", direction="upstream", max_nodes=1)
    assert "max_nodes" in bounded["search_scope"]["limits_reached"]
    assert len(bounded["nodes"]) == 1
    assert get_lineage_context(assets, "shipment", mode="exact_trace")["error_code"] == "invalid_arguments"
    assert get_lineage_context(assets, "shipment", source_field="id")["error_code"] == "invalid_arguments"
    version = get_lineage_context(assets, "shipment", to_target="daily_dispatch", source_version_id="src-v2")
    assert pair(version, "shipment", "daily_dispatch")["logical_connectivity"] == "not_found"


def pipeline_assets(tmp_path, scripts=None, external=None):
    from test_pipeline_graph import make_graph
    from test_pipeline_queries import assets_for
    built = assets_for(make_graph(scripts or {"run.sql": "INSERT INTO db.tmp1 SELECT id FROM db.a;\nINSERT INTO db.z SELECT id FROM db.tmp1;"},
                                  external or ["db.a", "db.z"], ["db.tmp1", "db.tmp2"]))
    return KnowledgeAssets(root=tmp_path, metadata={"catalog_id": "pipeline", "kb_id": "pipeline", "format_version": "0.2", "domains": {}},
        nodes={nid: DataObjectNode(node.raw) for nid, node in built.nodes.items()},
        edges={eid: ObjectRelationEdge(edge.raw) for eid, edge in built.edges.items()},
        texts={}, source_versions={}, occurrences={}, domain_index={}, text_target_index={}, evidence_index={},
        pipeline_subgraphs=built.pipeline_subgraphs)


def test_exact_trace_reuses_real_pipeline_mapping_and_preserves_input(tmp_path):
    assets = pipeline_assets(tmp_path)
    before = deepcopy(assets.pipeline_subgraphs)
    traced = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", max_hops=2,
                                 source_field="id", target_field="id")
    proof = pair(traced, "db.a", "db.z")
    assert proof["exact_trace_status"] == "found"
    assert proof["detail_counts"]["segments"] and proof["detail_counts"]["evidence"] and proof["detail_counts"]["internal_paths"]
    details = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", section="segments")
    assert details["trace_details"][0]["kind"] == "pipeline"
    assert assets.pipeline_subgraphs == before
    blocked = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", max_hops=2,
                                 source_field="id", target_field="id", max_states=1)
    assert pair(blocked, "db.a", "db.z")["exact_trace_status"] == "unknown" and blocked["partial"]


def test_exact_trace_does_not_connect_distinct_date_instances(tmp_path):
    assets = pipeline_assets(tmp_path,
        {"run.sql": "INSERT INTO db.tmp1 SELECT id FROM db.a;\nINSERT INTO db.mid20260101 SELECT id FROM db.tmp1;\nINSERT INTO db.tmp2 SELECT id FROM db.mid20260201;\nINSERT INTO db.z SELECT id FROM db.tmp2;"},
        ["db.a", "db.mid{YYYYMMDD}", "db.z"])
    result = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", max_hops=5,
                                source_field="id", target_field="id")
    assert pair(result, "db.a", "db.z")["exact_trace_status"] == "not_found"


def test_query_field_alias_adaptation_does_not_rewrite_physical_storage(tmp_path):
    assets = pipeline_assets(tmp_path)
    raw = assets.nodes["db.a"].raw
    raw["fields"][0]["field_id"] = "canonical_id"
    raw["extensions"] = {"db_kb": {"logical": {"field_aliases": [
        {"original_node_id": "db.a", "original_field_id": "id", "field_id": "canonical_id"}]}}}
    before = deepcopy(assets.pipeline_subgraphs)
    result = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", source_field="canonical_id", target_field="id")
    assert pair(result, "db.a", "db.z")["exact_trace_status"] == "found"
    aliases = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace",
                                  source_field="canonical_id", target_field="id", section="field_aliases")
    assert aliases["trace_details"][0]["physical_field_id"] == "id"
    assert assets.pipeline_subgraphs == before


@pytest.mark.parametrize("overwrite", ["INSERT OVERWRITE db.mid SELECT id FROM db.other;", "INSERT OVERWRITE db.mid VALUES (7);"])
def test_pruned_unreachable_producer_keeps_its_overwrite_barrier(tmp_path, overwrite):
    assets = pipeline_assets(tmp_path,
        {"run.sql": "INSERT INTO db.tmp1 SELECT id FROM db.a;\nINSERT INTO db.mid SELECT id FROM db.tmp1;\n" + overwrite + "\nINSERT INTO db.tmp2 SELECT id FROM db.mid;\nINSERT INTO db.z SELECT id FROM db.tmp2;"},
        ["db.a", "db.mid", "db.other", "db.z"])
    result = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", direction="downstream", max_hops=5,
                                source_field="id", target_field="id")
    assert "db.other" not in result["nodes"]
    assert pair(result, "db.a", "db.z")["exact_trace_status"] == "not_found"


def test_exact_context_preserves_cross_version_uncertainty(tmp_path):
    assets = pipeline_assets(tmp_path, {
        "first.sql": "INSERT INTO db.tmp1 SELECT id FROM db.a; INSERT INTO db.mid SELECT id FROM db.tmp1;",
        "second.sql": "INSERT INTO db.tmp2 SELECT id FROM db.mid; INSERT INTO db.z SELECT id FROM db.tmp2;"},
        ["db.a", "db.mid", "db.z"])
    result = get_lineage_context(assets, "db.a", to_target="db.z", mode="exact_trace", max_hops=5)
    proof = pair(result, "db.a", "db.z")
    assert proof["exact_trace_status"] == "unknown"
    assert "unbound_cross_version_execution" in proof["diagnostic_codes"]


def test_many_logical_paths_stop_at_generation_budget(asset_root):
    assets = load_knowledge_assets(asset_root)
    for index in range(20):
        nid = f"mid_{index}"
        assets.nodes[nid] = DataObjectNode({"node_id": nid, "object": {"type": "table", "name": nid}, "fields": []})
        for first, last in (("shipment", nid), (nid, "daily_dispatch")):
            eid = f"edge_{first}_{last}"
            assets.edges[eid] = ObjectRelationEdge({"edge_id": eid, "kind": "lineage", "from_node_id": first, "to_node_id": last})
    result = get_lineage_context(assets, "shipment", to_target="daily_dispatch", max_paths=1, max_states=5)
    assert len(result["paths"]) <= 1
    assert result["search_scope"]["expanded_path_states"] <= 5
    assert result["partial"] and result["search_scope"]["limits_reached"]


def test_lineage_script_conclusion_is_not_repeated_for_each_mount(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "script_run", "SELECT 1;\n")
    assets.texts["script_run"].raw["links"].append({"target_type": "edge", "target_id": "lineage-shipment", "role": "describes"})
    result = get_lineage_context(assets, "shipment")
    relations = list(result["relations"].values())
    assert any("script_run" in row["script_ids"] for row in relations)
    assert all(len(row["script_ids"]) == len(set(row["script_ids"])) for row in relations)
    assert "Registered script explanation" not in json.dumps(result)


def test_script_candidates_do_not_guess_current_version(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "script_run", "SELECT 1;\n", version="v1")
    add_script(assets, "script_run", "SELECT 2;\n", version="v2")
    choice = inspect_script(assets, scripts=["script_run"])
    assert choice["page"]["total"] == 2
    assert set(choice["documents"]) == {"v1", "v2"}
    result = inspect_script(assets, script_id="script_run", version_id="v2")
    assert set(result["documents"]) == {"v2"}
    assert result["documents"]["v2"]["logical_matches"][0]["excerpt"] == "SELECT 2"


def test_script_windows_hash_lines_keyword_and_long_line_continuation(asset_root):
    assets = load_knowledge_assets(asset_root)
    path = add_script(assets, "script_run", "-- header\nSELECT " + "x" * 8000 + ";\n-- end\n")
    result = inspect_script(assets, script_id="script_run", keyword="select", max_chars=10)
    assert result["error_code"] == "legacy_read_parameters"
    assert result["recovery"][0]["tool"] == "grep"
    files = CatalogFiles(assets)
    result = files.read_file(str(path), offset=2, limit=1)
    fragments = [result["lines"][0]["text"]]
    while result["next_query"]:
        result = files.read_file(**result["next_query"])
        fragments.extend(row["text"] for row in result["lines"] if row["line_number"] == 2)
    assert "".join(fragments) == "SELECT " + "x" * 8000 + ";"
    path.write_bytes(b"SELECT changed;")
    assert inspect_script(assets, script_id="script_run")["error_code"] == "source_changed"


def test_script_reader_rejects_registered_path_outside_scripts_and_stale_windows(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "script_run", "SELECT 1;\nSELECT 2;\n")
    first = inspect_script(assets, script_id="script_run", max_matches_per_script=1)
    assets.texts["script_run"].raw["title"] = "Changed"
    following = first["documents"]["v1"]["matches_page"]["next_query"]
    assert inspect_script(assets, **following["arguments"])["error_code"] == "stale_catalog"
    native = assets.texts["script_run"].raw["script_versions"][0]
    native["code_path"] = "graph/nodes.yaml"
    native["content_sha256"] = hashlib.sha256((asset_root / native["code_path"]).read_bytes()).hexdigest()
    assert inspect_script(assets, script_id="script_run")["error_code"] == "capability_denied"
