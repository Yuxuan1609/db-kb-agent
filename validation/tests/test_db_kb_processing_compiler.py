"""Offline compiler acceptance paths using real frozen evidence and asset loading."""
from __future__ import annotations

from copy import deepcopy
import json

import pytest
import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_compiler import PatchValidationError, compile_semantic_patches
from plugins.db_kb.processing_contracts import (
    catalog_fingerprint, compute_plan_id, file_fingerprints, finalize_patch, make_patch_template,
)
from plugins.db_kb.processing_evidence import build_processing_evidence
from plugins.db_kb.reactive_graph import run_waterfall_check


def _bundle(tmp_path, *, verified=False):
    source = tmp_path / "material"
    source.mkdir()
    (source / "job.sql").write_text(
        "CREATE TABLE ops.raw_item (id INT);\n"
        "CREATE TABLE ops.result_item (id INT);\n"
        "INSERT INTO ops.result_item SELECT id FROM ops.raw_item;\n", encoding="utf-8",
    )
    (source / "notes.md").write_text("# Result\nThe result preserves the source item identifier.\n", encoding="utf-8")
    bundle = tmp_path / "bundle"
    catalog = bundle / "candidate_catalog"
    index = build_processing_evidence(source, catalog, node_ids_by_table={
        "ops.raw_item": "raw", "ops.result_item": "result",
    })
    unit = next(u for u in index["units"] if u["kind"] == "sql_statement")
    ref = {key: deepcopy(unit[key]) for key in ("source_version_id", "locator", "unit_id")}
    nodes = [
        {"node_id": "raw", "fields": [{"field_id": "id", "name": "id"}]},
        {"node_id": "result", "fields": [{"field_id": "id", "name": "id"}]},
    ]
    if verified:
        nodes[1].update({"basis": "verified", "business_definition": "Reviewed definition", "evidence": [ref]})
        nodes[1]["fields"][0].update({"basis": "verified", "comment": "Reviewed identifier", "evidence": [ref]})
    (catalog / "graph").mkdir()
    (catalog / "texts").mkdir()
    (catalog / "catalog.yaml").write_text("catalog_id: compiler-test\nformat_version: '0.2'\ndomains: {}\n", encoding="utf-8")
    (catalog / "graph/nodes.yaml").write_text(yaml.safe_dump({"nodes": nodes}), encoding="utf-8")
    (catalog / "graph/edges.yaml").write_text(yaml.safe_dump({"edges": [{
        "edge_id": "load", "kind": "lineage", "from_node_id": "raw", "to_node_id": "result",
    }]}), encoding="utf-8")
    texts = index["script_texts"] + index["text_assets"]
    knowledge = index["text_assets"][0]["raw"]["text_id"]
    script = index["script_texts"][0]["raw"]["text_id"]
    for text in texts:
        raw = deepcopy(text["raw"])
        if verified and raw["text_id"] == knowledge:
            raw["claims"] = [{"claim_id": "identifier", "text": "Reviewed claim", "basis": "verified", "evidence": [ref]}]
        (catalog / "texts" / (raw["text_id"] + ".md")).write_text(
            "---\n" + yaml.safe_dump(raw) + "---\n" + text["body"], encoding="utf-8",
        )
    assets = load_knowledge_assets(catalog)
    plan = {
        "schema_version": "1.0", "candidate_catalog": "candidate_catalog",
        "evidence_manifest": "candidate_catalog/sources/processing/index.json",
        "source_fingerprint": index["source_fingerprint"], "baseline_fingerprint": catalog_fingerprint(catalog),
        "tasks": [
            {"shard_id": "main", "kind": "shard", "owned_node_ids": ["result"],
             "owned_edge_ids": ["load"], "owned_text_ids": sorted(assets.texts)},
            {"shard_id": "other", "kind": "shard", "owned_node_ids": ["raw"],
             "owned_edge_ids": [], "owned_text_ids": []},
        ],
        "ownership": {"nodes": {"raw": "other", "result": "main"}, "edges": {"load": "main"},
                      "texts": {tid: "main" for tid in assets.texts}}, "parameters": {},
    }
    plan["plan_id"] = compute_plan_id(plan)
    (bundle / "processing_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return bundle, catalog, plan, ref, knowledge, script


def _patch(plan, ref, knowledge, script):
    patch = make_patch_template(plan, "main")
    patch["nodes_semantic"] = {"result": {
        "business_definition": "One output record per source item", "basis": "inferred", "evidence": [ref],
        "key_fields_semantic": [{"field_id": "id", "comment": "Source item identifier"}],
    }}
    patch["edges_semantic"] = {"load": {
        "summary": "Copies source item identifiers", "evidence": [ref],
        "field_mappings": [{"from_field": "raw.id", "to_field": "result.id", "basis": "direct"}],
    }}
    patch["texts_draft"] = [
        {"text_id": knowledge, "body": "The result retains source identifiers.", "evidence": [ref],
         "claims": [{"claim_id": "identifier", "statement": "The identifier is preserved", "basis": "direct"}],
         "links": [{"target_type": "node", "target_id": "result", "role": "describes"}]},
        {"text_id": script, "body": "This script loads the result table; execution remains unverified.", "evidence": [ref]},
    ]
    return patch


def test_preview_publish_loader_and_identical_retry(tmp_path):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    patch = finalize_patch(_patch(plan, ref, knowledge, script))
    output = tmp_path / "compiled"
    original_script = load_knowledge_assets(catalog).texts[script].raw["script_versions"]
    preview = compile_semantic_patches(bundle, [patch], output, preview=True)
    assert preview["status"] == "preview" and preview["changes"]
    assert not output.exists()
    report = compile_semantic_patches(bundle, [patch, patch], output)
    assets = load_knowledge_assets(output)
    assert assets.nodes["result"].raw["business_definition"] == "One output record per source item"
    assert assets.nodes["result"].raw["fields"][0]["comment"] == "Source item identifier"
    assert assets.edges["load"].raw["field_mappings"][0]["to_field"] == "id"
    assert assets.texts[knowledge].raw["claims"][0]["statement"] == "The identifier is preserved"
    assert assets.texts[script].raw["script_versions"] == original_script
    assert assets.metadata["domains"] == {}
    assert catalog_fingerprint(catalog) == plan["baseline_fingerprint"]
    assert report["patch_ids"] == [patch["patch_id"]]
    assert preview["output_fingerprint"] == report["output_fingerprint"]
    assert compile_semantic_patches(bundle, [patch], output)["status"] == "already_applied"
    (output / "graph/nodes.yaml").write_text("nodes: []\n", encoding="utf-8")
    with pytest.raises(PatchValidationError, match="already exists"):
        compile_semantic_patches(bundle, [patch], output)


def test_confirmed_values_protected_and_structure_proposals_retained(tmp_path):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path, verified=True)
    patch = _patch(plan, ref, knowledge, script)
    patch["structure_proposals"] = [{"operation": "add_node", "node_id": "proposed", "reason": "Needs coordination"}]
    patch["issues"] = [{"code": "pending_business_review", "message": "Check the upstream scope"}]
    output = tmp_path / "compiled"
    report = compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assets = load_knowledge_assets(output)
    assert assets.nodes["result"].raw["business_definition"] == "Reviewed definition"
    assert assets.nodes["result"].raw["fields"][0]["comment"] == "Reviewed identifier"
    assert assets.texts[knowledge].raw["claims"][0]["text"] == "Reviewed claim"
    assert "statement" not in assets.texts[knowledge].raw["claims"][0]
    assert {c["target"] for c in report["conflicts"]} >= {
        "node:result", "field:result.id", f"text:{knowledge}/claim:identifier",
    }
    assert all(c["status"] == "pending" and c["proposed_evidence"] for c in report["conflicts"])
    assert report["structure_proposals"][0]["proposal"]["node_id"] == "proposed"
    assert "proposed" not in assets.nodes and report["issues"]
    assert catalog_fingerprint(catalog) == plan["baseline_fingerprint"]


def test_preview_uses_one_index_and_revalidates_ranges_on_next_compile(tmp_path, monkeypatch):
    from plugins.db_kb import processing_evidence as evidence
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    patch = _patch(plan, {**ref, "char_range": [0, 4]}, knowledge, script)
    loads = []
    original = evidence._load_index

    def load(root):
        loads.append(root)
        return original(root)

    monkeypatch.setattr(evidence, "_load_index", load)
    compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)
    assert loads == [catalog.resolve()]
    patch["edges_semantic"]["load"]["evidence"] = [{**ref, "char_range": [0, 100000]}]
    with pytest.raises(PatchValidationError, match="range"):
        compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)
    assert len(loads) == 2


@pytest.mark.parametrize("case,code", [
    ("ownership", "ownership_violation"), ("field_reference", "invalid_reference"),
    ("locator", "invalid_evidence"), ("stale_patch", "stale_patch"),
    ("structural_field", "forbidden_field"), ("unsupported_fact", "missing_evidence"),
    ("new_verified", "invalid_basis"), ("text_link", "invalid_compiled_catalog"),
])
def test_invalid_patch_never_publishes_partial_catalog(tmp_path, case, code):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    patch = _patch(plan, ref, knowledge, script)
    if case == "ownership":
        patch["nodes_semantic"]["raw"] = patch["nodes_semantic"].pop("result")
    elif case == "field_reference":
        patch["edges_semantic"]["load"]["field_mappings"][0]["from_field"] = "raw.missing"
    elif case == "locator":
        patch["nodes_semantic"]["result"]["evidence"] = [{**ref, "locator": {"lines": [1, 999]}}]
    elif case == "stale_patch":
        patch["baseline_fingerprint"] = "wrong"
    elif case == "structural_field":
        patch["nodes_semantic"]["result"]["physical_name"] = "replacement"
    elif case == "unsupported_fact":
        patch["nodes_semantic"]["result"].pop("evidence")
    elif case == "new_verified":
        patch["nodes_semantic"]["result"]["basis"] = "verified"
    elif case == "text_link":
        patch["texts_draft"][0]["links"][0]["target_id"] = "missing"
    output = tmp_path / "compiled"
    with pytest.raises(PatchValidationError) as rejected:
        compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assert rejected.value.code == code
    assert not output.exists() and not list(tmp_path.glob(".processing-compile-*"))
    assert catalog_fingerprint(catalog) == plan["baseline_fingerprint"]


def test_stale_catalog_and_modified_patch_identity_rejected(tmp_path):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    patch = finalize_patch(_patch(plan, ref, knowledge, script))
    patch["issues"].append({"message": "Changed after finalization"})
    with pytest.raises(PatchValidationError) as invalid:
        compile_semantic_patches(bundle, [patch], preview=True)
    assert invalid.value.code == "invalid_patch_id"
    (catalog / "unplanned.txt").write_text("unexpected baseline change", encoding="utf-8")
    with pytest.raises(PatchValidationError) as stale:
        compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)
    assert stale.value.code == "stale_baseline"


def test_nested_effect_evidence_is_sufficient(tmp_path):
    bundle, _, plan, ref, _, _ = _bundle(tmp_path)
    patch = make_patch_template(plan, "main")
    patch["nodes_semantic"] = {"result": {"effect_outlook": {
        "text": "Supports downstream item lookup", "basis": "inferred", "evidence": [ref],
    }}}
    assert compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)["changes"]


def _reseal_plan(bundle, catalog, plan):
    plan['baseline_fingerprint'] = catalog_fingerprint(catalog)
    plan['plan_id'] = compute_plan_id(plan)
    (bundle / 'processing_plan.json').write_text(json.dumps(plan), encoding='utf-8')


@pytest.mark.parametrize('target', ['node', 'field', 'edge', 'mapping', 'text', 'claim'])
@pytest.mark.parametrize('preview', [False, True])
def test_offline_compiler_enforces_live_lock_boundary(tmp_path, target, preview):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    verification = {'locked': True, 'verified_by': 'user_confirm', 'note': 'Keep reviewed value'}
    nodes_path, edges_path = catalog / 'graph/nodes.yaml', catalog / 'graph/edges.yaml'
    nodes = yaml.safe_load(nodes_path.read_text(encoding='utf-8'))
    edges = yaml.safe_load(edges_path.read_text(encoding='utf-8'))
    result = next(n for n in nodes['nodes'] if n['node_id'] == 'result')
    edge = edges['edges'][0]
    patch = _patch(plan, ref, knowledge, script)
    if target == 'node':
        result.update(verification=verification, business_definition='Locked definition')
    elif target == 'field':
        result['fields'][0].update(verification=verification, comment='Locked comment')
    elif target == 'edge':
        edge.update(verification=verification, summary='Locked summary')
    elif target == 'mapping':
        edge['field_mappings'] = [{'from_field': 'id', 'to_field': 'id', 'basis': 'direct',
                                   'note': 'Locked note', 'verification': verification}]
        patch['edges_semantic']['load']['field_mappings'][0]['note'] = 'Changed note'
    else:
        path = next(p for p in (catalog / 'texts').glob('*.md') if f'text_id: {knowledge}\n' in p.read_text(encoding='utf-8'))
        _, front, body = path.read_text(encoding='utf-8').split('---', 2)
        raw = yaml.safe_load(front)
        if target == 'text':
            raw['verification'] = verification
        else:
            raw['claims'] = [{'claim_id': 'identifier', 'statement': 'Locked claim',
                              'basis': 'direct', 'verification': verification}]
        path.write_text('---\n' + yaml.safe_dump(raw) + '---\n' + body, encoding='utf-8')
    nodes_path.write_text(yaml.safe_dump(nodes), encoding='utf-8')
    edges_path.write_text(yaml.safe_dump(edges), encoding='utf-8')
    _reseal_plan(bundle, catalog, plan)
    patch.update(plan_id=plan['plan_id'], baseline_fingerprint=plan['baseline_fingerprint'])
    before = file_fingerprints(catalog)
    output = tmp_path / 'compiled'
    with pytest.raises(PatchValidationError) as rejected:
        compile_semantic_patches(bundle, [finalize_patch(patch)], output, preview=preview)
    assert rejected.value.code == 'locked_asset_change'
    assert rejected.value.context['lock_diffs']
    assert not output.exists() and file_fingerprints(catalog) == before


@pytest.mark.parametrize('from_field,to_field', [
    ('id', 'id'), ('raw.id', 'result.id'), ('raw#field.id', 'result#field.id'),
])
def test_compiled_mapping_uses_live_field_index_and_waterfall(tmp_path, from_field, to_field):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    patch = _patch(plan, ref, knowledge, script)
    patch['edges_semantic']['load']['field_mappings'][0].update(from_field=from_field, to_field=to_field)
    output = tmp_path / 'compiled'
    compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assets = load_knowledge_assets(output)
    mapping = assets.edges['load'].raw['field_mappings'][0]
    assert (mapping['from_field'], mapping['to_field']) == ('id', 'id')
    assert 'load#mapping.id->id' in assets.field_ref_index['raw#field.id']
    assert 'load#mapping.id->id' in assets.field_ref_index['result#field.id']
    waterfall = run_waterfall_check(assets, seed_paths=['raw#field.id'])
    targets = {item['target_path'] for item in waterfall['waterfall_review_queue']}
    assert {'load#mapping.id->id', 'result#field.id'} <= targets
    assert not any(item['code'] in {'MISSING_UPSTREAM_FIELD', 'MISSING_DOWNSTREAM_FIELD'}
                   for item in waterfall['consistency_issues'])


def test_legacy_mapping_merge_keeps_one_mapping_and_rejects_wrong_endpoints(tmp_path):
    bundle, catalog, plan, ref, knowledge, script = _bundle(tmp_path)
    path = catalog / 'graph/edges.yaml'
    edges = yaml.safe_load(path.read_text(encoding='utf-8'))
    edges['edges'][0]['field_mappings'] = [
        {'from_field': 'raw.id', 'to_field': 'result.id', 'basis': 'direct', 'note': 'Old note'},
    ]
    path.write_text(yaml.safe_dump(edges), encoding='utf-8')
    _reseal_plan(bundle, catalog, plan)
    patch = _patch(plan, ref, knowledge, script)
    mapping = patch['edges_semantic']['load']['field_mappings'][0]
    mapping.update(from_field='raw#field.id', to_field='result#field.id', note='Updated note')
    output = tmp_path / 'compiled'
    compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    mappings = load_knowledge_assets(output).edges['load'].raw['field_mappings']
    assert len(mappings) == 1 and mappings[0]['note'] == 'Updated note'
    assert mappings[0]['from_field'] == 'id'
    mapping['from_field'] = 'result#field.id'
    with pytest.raises(PatchValidationError) as rejected:
        compile_semantic_patches(bundle, [finalize_patch(patch)], preview=True)
    assert rejected.value.code == 'invalid_reference'


@pytest.mark.parametrize('supplied,expected', [
    ('id', 'id'),
    ('raw.id', {'raw': 'id'}),
    ('raw#field.id', {'raw': 'id'}),
    ({'raw': 'raw.id', 'result': 'result#field.id'}, {'raw': 'id', 'result': 'id'}),
])
def test_association_join_keys_reach_live_field_index(tmp_path, supplied, expected):
    bundle, catalog, plan, ref, _, _ = _bundle(tmp_path)
    path = catalog / 'graph/edges.yaml'
    edge = {'edge_id': 'load', 'kind': 'association', 'node_ids': ['raw', 'result']}
    path.write_text(yaml.safe_dump({'edges': [edge]}), encoding='utf-8')
    _reseal_plan(bundle, catalog, plan)
    patch = make_patch_template(plan, 'main')
    patch['edges_semantic'] = {'load': {'join_keys': [supplied], 'evidence': [ref]}}
    output = tmp_path / 'compiled'
    compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    assets = load_knowledge_assets(output)
    assert assets.edges['load'].raw['join_keys'] == [expected]
    assert 'load#join_key.0' in assets.field_ref_index['raw#field.id']
    if expected == 'id' or 'result' in expected:
        assert 'load#join_key.0' in assets.field_ref_index['result#field.id']


def test_unchanged_locked_legacy_mapping_keeps_identity(tmp_path):
    bundle, catalog, plan, ref, _, _ = _bundle(tmp_path)
    path = catalog / 'graph/edges.yaml'
    edges = yaml.safe_load(path.read_text(encoding='utf-8'))
    mapping = {'from_field': 'raw.id', 'to_field': 'result.id', 'basis': 'direct',
               'verification': {'locked': True, 'verified_by': 'user_confirm'}}
    edges['edges'][0]['field_mappings'] = [mapping]
    path.write_text(yaml.safe_dump(edges), encoding='utf-8')
    _reseal_plan(bundle, catalog, plan)
    patch = make_patch_template(plan, 'main')
    patch['edges_semantic'] = {'load': {
        'field_mappings': [{'from_field': 'raw#field.id', 'to_field': 'result#field.id', 'basis': 'direct'}],
        'evidence': [ref],
    }}
    output = tmp_path / 'compiled'
    compile_semantic_patches(bundle, [finalize_patch(patch)], output)
    mappings = load_knowledge_assets(output).edges['load'].raw['field_mappings']
    assert len(mappings) == 1 and mappings[0]['from_field'] == 'raw.id'
    assert mappings[0]['verification']['locked'] is True
