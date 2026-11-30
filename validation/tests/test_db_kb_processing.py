"""Exercise the public offline prepare/read/compile workflow without a model."""
from copy import deepcopy
import json

import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_compiler import compile_semantic_patches
from plugins.db_kb.processing_contracts import file_fingerprints, finalize_patch, make_patch_template
from plugins.db_kb.processing_evidence import read_processing_evidence


def _materials(tmp_path):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "job.sql").write_text(
        "CREATE TABLE ops.result (id INT);\n"
        "INSERT INTO ops.result SELECT id FROM ops.raw;\n", encoding="utf-8",
    )
    (source / "notes.md").write_text(
        "# Result\nops.result preserves the input identifier.\n", encoding="utf-8",
    )
    return source


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_prepare_read_compile_all_asset_kinds(tmp_path):
    source = _materials(tmp_path)
    source_before = file_fingerprints(source)
    bundle = tmp_path / "bundle"
    prepared = prepare_asset_processing(source, bundle, max_shard_tables=1)
    catalog = bundle / "candidate_catalog"
    plan = _read_json(bundle / "processing_plan.json")
    assets = load_knowledge_assets(catalog)
    baseline_before = file_fingerprints(catalog)
    assert prepared["llm_called"] is False
    assert assets.metadata["domains"] == {}
    assert len(plan['tasks']) == 1 and plan['tasks'][0]['kind'] == 'tables'
    assert plan['tasks'][0]['owned_text_ids'] and plan['tasks'][0]['owned_edge_ids']
    assert plan['clustering']['algorithm_id'] == 'deterministic_dual_view'
    assert set(plan["ownership"]["nodes"]) == set(assets.nodes)
    assert set(plan["ownership"]["edges"]) == set(assets.edges)
    assert set(plan["ownership"]["texts"]) == set(assets.texts)
    by_table = {n.raw["object"]["fully_qualified_name"]: n.node_id for n in assets.nodes.values()}
    assert "ops.raw" in by_table  # The external source also has a write owner.
    target = by_table["ops.result"]
    assert assets.nodes[target].raw["fields"][0]["field_id"] == "id"
    index = _read_json(catalog / "sources/processing/index.json")
    patches = {}

    def patch_for(kind, asset_id):
        owner = plan["ownership"][kind][asset_id]
        return patches.setdefault(owner, make_patch_template(plan, owner))

    sql_unit = next(u for u in index["units"] if "INSERT" in read_processing_evidence(catalog, u["unit_id"])["text"])
    ref = {k: deepcopy(sql_unit[k]) for k in ("unit_id", "source_version_id", "locator")}
    patch_for("nodes", target)["nodes_semantic"][target] = {
        "business_definition": "One output per input identifier", "basis": "inferred", "evidence": [ref],
    }
    edge = next(iter(assets.edges))
    patch_for("edges", edge)["edges_semantic"][edge] = {
        "summary": "Loads source identifiers", "evidence": [ref],
    }
    for text_id, text in assets.texts.items():
        unit = next(u for u in index["units"] if text_id in u.get("text_ids", [u.get("text_id")]))
        text_ref = {k: deepcopy(unit[k]) for k in ("unit_id", "source_version_id", "locator")}
        patch_for("texts", text_id)["texts_draft"].append({
            "text_id": text_id, "body": "Explains the identifier processing flow.", "evidence": [text_ref],
        })
    finalized = [finalize_patch(p) for p in patches.values()]
    output = tmp_path / "compiled"
    assert compile_semantic_patches(bundle, finalized, output, preview=True)["status"] == "preview"
    assert not output.exists()
    report = compile_semantic_patches(bundle, finalized, output)
    compiled = load_knowledge_assets(output)
    assert compiled.nodes[target].raw["business_definition"] == "One output per input identifier"
    assert all(t.body.strip() == "Explains the identifier processing flow." for t in compiled.texts.values())
    assert compiled.metadata["domains"] == {} and report["conflicts"] == []
    assert file_fingerprints(catalog) == baseline_before
    assert file_fingerprints(source) == source_before


def test_replanning_preserves_inherited_identity_and_domains(tmp_path):
    source = _materials(tmp_path)
    (source / "duplicate_job.sql").write_bytes((source / "job.sql").read_bytes())
    first = tmp_path / "first"
    prepare_asset_processing(source, first, max_shard_tables=1)
    inherited = first / "candidate_catalog"
    manifest = inherited / "catalog.yaml"
    metadata = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    metadata["domains"] = {"existing_domain": {"title": "Existing domain"}}
    manifest.write_text(yaml.safe_dump(metadata), encoding="utf-8")
    nodes_path = inherited / "graph/nodes.yaml"
    nodes = yaml.safe_load(nodes_path.read_text(encoding="utf-8"))
    nodes["nodes"][0]["domain_ids"] = ["existing_domain"]
    nodes_path.write_text(yaml.safe_dump(nodes), encoding="utf-8")
    for path in (inherited / "texts").glob("*.md"):
        _, front, body = path.read_text(encoding="utf-8").split("---", 2)
        raw = yaml.safe_load(front)
        if raw["kind"] != "script":
            raw["text_id"] = "inherited_" + raw["text_id"]
        for ref in raw.get("evidence", []):
            ref.pop("unit_id", None)
        path.write_text("---\n" + yaml.safe_dump(raw) + "---\n" + body, encoding="utf-8")
    before = file_fingerprints(inherited)
    second = tmp_path / "second"
    prepare_asset_processing(source, second, candidate_catalog=inherited, max_shard_tables=12)
    old = load_knowledge_assets(inherited)
    new = load_knowledge_assets(second / "candidate_catalog")
    assert set(old.nodes) == set(new.nodes)
    assert set(old.edges) == set(new.edges)
    assert set(old.texts) == set(new.texts)
    assert old.metadata["domains"] == new.metadata["domains"]
    index = _read_json(second / "candidate_catalog/sources/processing/index.json")
    assert all(tid in new.texts for u in index["units"] for tid in u.get("text_ids", []))
    assert {nid: n.raw.get("domain_ids") for nid, n in old.nodes.items()} == {
        nid: n.raw.get("domain_ids") for nid, n in new.nodes.items()
    }
    assert file_fingerprints(inherited) == before


def test_new_script_family_with_identical_code_keeps_its_identity(tmp_path):
    source = _materials(tmp_path)
    first = tmp_path / "first"
    prepare_asset_processing(source, first)
    (source / "another_job.sql").write_bytes((source / "job.sql").read_bytes())
    incremental, fresh = tmp_path / "incremental", tmp_path / "fresh"
    prepare_asset_processing(source, incremental, candidate_catalog=first / "candidate_catalog")
    prepare_asset_processing(source, fresh)
    increment_assets = load_knowledge_assets(incremental / "candidate_catalog")
    fresh_assets = load_knowledge_assets(fresh / "candidate_catalog")
    assert set(increment_assets.texts) == set(fresh_assets.texts)
    assert sum(t.raw["kind"] == "script" for t in increment_assets.texts.values()) == 2


def test_script_detail_decodes_frozen_non_utf8_code(tmp_path):
    source = tmp_path / "materials"
    source.mkdir()
    original = "-- 中文材料说明\nCREATE TABLE ops.result(id INT);\n".encode("gb18030")
    (source / "job.sql").write_bytes(original)
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle)
    assets = load_knowledge_assets(bundle / "candidate_catalog")
    script = next(t for t in assets.texts.values() if t.raw["kind"] == "script")
    detail = assets.text_detail(script.text_id)
    assert "中文材料说明" in detail["blocks"]["business"]["script_versions"][0]["code_preview"]
    code = bundle / "candidate_catalog" / script.raw["script_versions"][0]["code_path"]
    assert code.read_bytes() == original


def test_prepare_preserves_inherited_locked_fields_when_evidence_changes(tmp_path):
    from plugins.db_kb.reactive_graph import detect_node_lock_diffs

    source = _materials(tmp_path)
    first = tmp_path / 'first'
    prepare_asset_processing(source, first)
    inherited = first / 'candidate_catalog'
    nodes_path = inherited / 'graph/nodes.yaml'
    data = yaml.safe_load(nodes_path.read_text(encoding='utf-8'))
    node = next(n for n in data['nodes'] if n['object']['fully_qualified_name'] == 'ops.result')
    node['fields'][0]['verification'] = {'verified_by': 'user_confirm', 'note': 'Synthetic confirmed field',
                                         'verified_at': '2026-01-01T00:00:00Z'}
    nodes_path.write_text(yaml.safe_dump(data), encoding='utf-8')
    locked_node = deepcopy(load_knowledge_assets(inherited).nodes[node['node_id']].raw)
    before = file_fingerprints(inherited)
    sql = source / 'job.sql'
    sql.write_text('-- New source version\n' + sql.read_text(encoding='utf-8'), encoding='utf-8')
    second = tmp_path / 'second'
    report = prepare_asset_processing(source, second, candidate_catalog=inherited)
    assets = load_knowledge_assets(second / 'candidate_catalog')
    assert assets.nodes[node['node_id']].raw['fields'] == locked_node['fields']
    assert detect_node_lock_diffs(node['node_id'], locked_node, assets.nodes[node['node_id']].raw) == []
    assert any(d['code'] == 'locked_field_evidence_preserved' for d in report['diagnostics'])
    assert file_fingerprints(inherited) == before
