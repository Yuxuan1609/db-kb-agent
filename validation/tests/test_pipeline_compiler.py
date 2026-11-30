"""Pipeline-local semantics share ownership, evidence and publication guarantees."""
from copy import deepcopy
import json

import pytest
import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.pipeline_graph import structural_fingerprint
from plugins.db_kb.processing_compiler import PatchValidationError, compile_semantic_patches
from plugins.db_kb.processing_contracts import finalize_patch, make_patch_template
from test_db_kb_processing_compiler import _bundle, _reseal_plan


def pipeline_bundle(tmp_path):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    path = catalog / "graph/pipelines/pipe.json"
    path.parent.mkdir()
    version = ref["source_version_id"]
    graph = {
        "schema_version": "pipeline_subgraph/1", "pipeline_node_id": "pipe",
        "records": {
            "input": {"local_id": "input", "kind": "table_instance", "source_version_id": version,
                      "external_node_id": "raw", "fields": [{"field_id": "id", "name": "id"}], "semantic": {}},
            "output": {"local_id": "output", "kind": "table_instance", "source_version_id": version,
                       "external_node_id": "result", "fields": [{"field_id": "id", "name": "id"}], "semantic": {}},
            "step": {"local_id": "step", "kind": "step", "source_version_id": version,
                     "read_local_ids": ["input"], "write_local_id": "output", "fields": [], "semantic": {}},
        },
        "relations": [
            {"relation_id": "read", "role": "read", "from_local_id": "input", "to_local_id": "step",
             "source_version_id": version, "evidence": [ref]},
            {"relation_id": "write", "role": "write", "from_local_id": "step", "to_local_id": "output",
             "source_version_id": version, "evidence": [ref]},
        ],
        "boundaries": [
            {"boundary_id": "in", "step_id": "step", "direction": "input", "external_node_id": "raw", "local_id": "input",
             "source_version_id": version, "evidence": [ref]},
            {"boundary_id": "out", "step_id": "step", "direction": "output", "external_node_id": "result", "local_id": "output",
             "source_version_id": version, "evidence": [ref]},
        ],
        "paths": [], "diagnostics": [],
    }
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    path.write_text(json.dumps(graph), encoding="utf-8")
    manifest = catalog / "catalog.yaml"
    meta = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    meta["required_capabilities"] = ["pipeline_subgraph/1"]
    manifest.write_text(yaml.safe_dump(meta), encoding="utf-8")
    nodes_path = catalog / "graph/nodes.yaml"
    nodes = yaml.safe_load(nodes_path.read_text(encoding="utf-8"))
    nodes["nodes"].append({"node_id": "pipe", "fields": [], "title": "Pipeline",
                           "object": {"type": "temp_pipeline", "name": "Pipeline",
                                      "subgraph_ref": "graph/pipelines/pipe.json"}})
    nodes_path.write_text(yaml.safe_dump(nodes), encoding="utf-8")
    edges_path = catalog / "graph/edges.yaml"
    edges = yaml.safe_load(edges_path.read_text(encoding="utf-8"))
    edges["edges"].extend([
        {"edge_id": "pin", "kind": "lineage", "lineage_level": "pipeline_boundary",
         "from_node_id": "raw", "to_node_id": "pipe", "boundary_refs": ["in"]},
        {"edge_id": "pout", "kind": "lineage", "lineage_level": "pipeline_boundary",
         "from_node_id": "pipe", "to_node_id": "result", "boundary_refs": ["out"]},
    ])
    edges_path.write_text(yaml.safe_dump(edges), encoding="utf-8")
    plan["schema_version"] = "2.0"
    plan["ownership"]["nodes"]["pipe"] = "main"
    plan["ownership"]["edges"].update(pin="main", pout="main")
    plan["tasks"][0]["owned_node_ids"].append("pipe")
    plan["tasks"][0]["owned_edge_ids"].extend(["pin", "pout"])
    _reseal_plan(bundle, catalog, plan)
    return bundle, catalog, plan, ref


def local_patch(plan, ref):
    patch = make_patch_template(plan, "main")
    patch["pipeline_details"] = {"pipe": {
        "step": {"summary": "Preserves the input identifier", "basis": "direct", "evidence": [ref],
                 "field_mappings": [{"from_local_id": "input", "from_field": "id",
                                     "to_local_id": "output", "to_field": "id", "basis": "direct"}]},
        "input": {"evidence": [ref], "key_fields_semantic": [{"field_id": "id", "comment": "Input identifier"}]},
    }}
    return patch


def test_pipeline_compile_preview_reload_and_idempotent_publish(tmp_path):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    before = json.loads((catalog / "graph/pipelines/pipe.json").read_text(encoding="utf-8"))
    patch = finalize_patch(local_patch(plan, ref))
    assert patch["schema_version"] == "2.0"
    preview = compile_semantic_patches(bundle, [patch], preview=True)
    output = tmp_path / "output"
    report = compile_semantic_patches(bundle, [patch, patch], output)
    loaded = load_knowledge_assets(output)
    graph = loaded.pipeline_subgraphs["pipe"]
    assert graph["records"]["step"]["semantic"]["summary"] == "Preserves the input identifier"
    assert graph["records"]["input"]["semantic"]["key_fields_semantic"][0]["comment"] == "Input identifier"
    assert graph["structure_fingerprint"] == structural_fingerprint(before) == structural_fingerprint(graph)
    assert preview["output_fingerprint"] == report["output_fingerprint"]
    assert "graph/pipelines/pipe.json" in report["output_files"]
    assert compile_semantic_patches(bundle, [patch], output)["status"] == "already_applied"
    assert json.loads((catalog / "graph/pipelines/pipe.json").read_text(encoding="utf-8")) == before


@pytest.mark.parametrize("case,code", [
    ("owner", "ownership_violation"), ("unknown_record", "invalid_reference"),
    ("structure", "forbidden_field"), ("unknown_field", "invalid_reference"),
    ("mapping_direction", "invalid_reference"), ("evidence", "invalid_evidence"),
    ("missing_evidence", "missing_evidence"), ("verified", "invalid_basis"),
    ("old_patch", "unsupported_schema"),
])
def test_invalid_pipeline_patch_does_not_publish(tmp_path, case, code):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    patch = local_patch(plan, ref)
    step = patch["pipeline_details"]["pipe"]["step"]
    if case == "owner":
        patch["shard_id"] = "other"
    elif case == "unknown_record":
        patch["pipeline_details"]["pipe"]["absent"] = patch["pipeline_details"]["pipe"].pop("step")
    elif case == "structure":
        step["write_local_id"] = "input"
    elif case == "unknown_field":
        step["field_mappings"][0]["to_field"] = "missing"
    elif case == "mapping_direction":
        step["field_mappings"][0]["from_local_id"] = "output"
    elif case == "evidence":
        step["evidence"] = [{**ref, "char_range": [0, 1000000]}]
    elif case == "missing_evidence":
        step.pop("evidence")
    elif case == "verified":
        step["basis"] = "verified"
    elif case == "old_patch":
        patch["schema_version"] = "1.0"
    output = tmp_path / "output"
    with pytest.raises(PatchValidationError) as exc:
        compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assert exc.value.code == code
    assert not output.exists()


@pytest.mark.parametrize("scope", ["node", "record", "semantic", "field", "mapping"])
def test_pipeline_locks_preserve_the_entire_transaction(tmp_path, scope):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    path = catalog / "graph/pipelines/pipe.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    lock = {"locked": True, "verified_by": "user_confirm"}
    patch = local_patch(plan, ref)
    if scope == "node":
        node_path = catalog / "graph/nodes.yaml"
        nodes = yaml.safe_load(node_path.read_text(encoding="utf-8"))
        next(n for n in nodes["nodes"] if n["node_id"] == "pipe")["verification"] = lock
        node_path.write_text(yaml.safe_dump(nodes), encoding="utf-8")
    elif scope == "field":
        graph["records"]["input"]["fields"][0]["verification"] = lock
    elif scope == "mapping":
        mapping = deepcopy(patch["pipeline_details"]["pipe"]["step"]["field_mappings"][0])
        mapping.update(note="Reviewed", verification=lock)
        graph["records"]["step"]["semantic"]["field_mappings"] = [mapping]
        patch["pipeline_details"]["pipe"]["step"]["field_mappings"][0]["note"] = "Changed"
    else:
        target = graph["records"]["step"]
        if scope == "semantic":
            target = target["semantic"]
        target["verification"] = lock
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    path.write_text(json.dumps(graph), encoding="utf-8")
    _reseal_plan(bundle, catalog, plan)
    patch.update({key: plan[key] for key in ("plan_id", "baseline_fingerprint")})
    output = tmp_path / "output"
    with pytest.raises(PatchValidationError) as exc:
        compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assert exc.value.code == "locked_asset_change"
    assert not output.exists()


def test_old_plan_template_retains_old_contract(tmp_path):
    bundle, _, plan, ref, _, _ = _bundle(tmp_path)
    patch = make_patch_template(plan, "main")
    assert patch["schema_version"] == "1.0" and "pipeline_details" not in patch
    patch["pipeline_details"] = {}
    with pytest.raises(PatchValidationError) as exc:
        compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)
    assert exc.value.code == "forbidden_field"


def test_registered_verified_local_field_is_preserved_as_conflict(tmp_path):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    path = catalog / "graph/pipelines/pipe.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    graph["records"]["input"]["fields"][0].update(comment="Reviewed identifier", basis="verified")
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    path.write_text(json.dumps(graph), encoding="utf-8")
    _reseal_plan(bundle, catalog, plan)
    report = compile_semantic_patches(bundle, [finalize_patch(local_patch(plan, ref))], tmp_path / "output")
    loaded = load_knowledge_assets(tmp_path / "output")
    field = loaded.pipeline_subgraphs["pipe"]["records"]["input"]["semantic"]["key_fields_semantic"][0]
    assert field["comment"] == "Reviewed identifier"
    assert field["basis"] == "verified"
    assert any(item["reason"] == "existing_verified_value" for item in report["conflicts"])
