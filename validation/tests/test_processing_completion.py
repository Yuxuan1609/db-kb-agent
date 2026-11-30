import json
from copy import deepcopy

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_compiler import compile_semantic_patches
from plugins.db_kb.processing_completion import complete_patches, _render_claims
from plugins.db_kb.processing_contracts import finalize_patch, make_patch_template
from plugins.db_kb.sql_structure import analyze_sql
from plugins.db_kb.processing import prepare_asset_processing
from test_db_kb_processing_compiler import _bundle


def fixture(tmp_path):
    bundle, catalog, plan, _, knowledge, script = _bundle(tmp_path)
    assets = load_knowledge_assets(catalog)
    assets.nodes["raw"].raw["object"] = {"fully_qualified_name": "ops.raw_item"}
    assets.nodes["result"].raw["object"] = {"fully_qualified_name": "ops.result_item"}
    assets.texts[script].raw["links"] = []
    index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    unit = next(u for u in index["units"] if "INSERT" in (catalog / u["text_path"]).read_text(encoding="utf-8"))
    ref = {k: deepcopy(unit[k]) for k in ("source_version_id", "unit_id", "locator")}
    assets.edges["load"].raw["evidence"] = [ref]
    sql = (catalog / unit["text_path"]).read_text(encoding="utf-8")
    unit["sql_structure"] = analyze_sql(sql, target_columns={"ops.result_item": ["id"]})
    index["field_mapping_candidates"] = [{**m, "unit_id": unit["unit_id"], "source_version_id": unit["source_version_id"], "evidence": [{**ref, "char_range": m["char_range"]}]} for m in unit["sql_structure"]["field_mappings"]]
    return bundle, plan, assets, index, ref, knowledge, script


def test_completion_is_owner_bound_idempotent_and_compilable(tmp_path):
    bundle, plan, assets, index, ref, knowledge, script = fixture(tmp_path)
    patch = make_patch_template(plan, "main")
    patch["texts_draft"] = [{"text_id": knowledge, "claims": [
        {"claim_id": "one", "statement": "Identifiers remain unchanged only for the material version.",
         "basis": "direct", "evidence": [ref]}]}]
    original = deepcopy(patch)
    completed, dispositions = complete_patches(plan, assets, index, [patch])
    assert patch == original
    row = completed[0]["edges_semantic"]["load"]["field_mappings"][0]
    assert row["from_field"] == "raw.id" and row["to_field"] == "result.id"
    body = next(t["body"] for t in completed[0]["texts_draft"] if t["text_id"] == knowledge)
    assert "db-kb:claims-body/2" in body and "only for the material version" in body
    links = next(t["links"] for t in completed[0]["texts_draft"] if t["text_id"] == script)
    assert {l["target_id"] for l in links} == {"raw", "result"}
    assert complete_patches(plan, assets, index, completed)[0] == completed
    report = compile_semantic_patches(bundle, completed, preview=True)
    assert report["changes"]
    assert {r["kind"] for r in dispositions} >= {"claims_body", "script_links", "field_mapping"}


def test_completion_preserves_human_body_and_missing_owner(tmp_path):
    _, plan, assets, index, ref, knowledge, _ = fixture(tmp_path)
    assets.texts[knowledge].body = "An existing human explanation."
    assets.texts[knowledge].raw["claims"] = [{"claim_id": "one", "statement": "A claim", "basis": "direct", "evidence": [ref]}]
    patch = make_patch_template(plan, "other")
    completed, dispositions = complete_patches(plan, assets, index, [patch])
    assert completed == [finalize_patch(patch)]
    assert any(r["status"] == "owner_pending" for r in dispositions)
    own = make_patch_template(plan, "main")
    completed, _ = complete_patches(plan, assets, index, [own])
    assert not any("body" in t for t in completed[0]["texts_draft"] if t["text_id"] == knowledge)


def test_inherited_claim_support_updates_legacy_and_repeated_generated_body(tmp_path):
    _, plan, assets, index, ref, knowledge, _ = fixture(tmp_path)
    text = assets.texts[knowledge]
    claim = {"claim_id": "one", "statement": "Original accepted statement", "basis": "direct"}
    text.raw.update(claims=[claim], evidence=[ref])
    text.body = _render_claims([{**claim, "evidence": [ref]}], legacy=True)
    patch = make_patch_template(plan, "main")
    patch["texts_draft"] = [{"text_id": knowledge, "claims": [{**claim, "statement": "Corrected statement"}]}]
    completed, _ = complete_patches(plan, assets, index, [patch])
    draft = next(t for t in completed[0]["texts_draft"] if t["text_id"] == knowledge)
    assert "Corrected statement" in draft["body"] and "Original accepted" not in draft["body"]
    assert complete_patches(plan, assets, index, completed)[0] == completed

    # Simulate accepted content loaded in the following iteration. Claim support
    # remains inherited, and the TextAsset's evidence may now contain more refs.
    text.raw.update(claims=draft["claims"], evidence=[ref, {**ref, "unit_id": "additional"}])
    text.body = draft["body"]
    patch["texts_draft"][0]["claims"][0]["statement"] = "Second correction"
    updated, _ = complete_patches(plan, assets, index, [patch])
    assert "Second correction" in next(t["body"] for t in updated[0]["texts_draft"] if t["text_id"] == knowledge)
    text.body += "\nHuman clarification: preserve this."
    preserved, _ = complete_patches(plan, assets, index, [patch])
    assert not any("body" in t for t in preserved[0]["texts_draft"] if t["text_id"] == knowledge)


def test_mapping_needs_exact_version_and_direct_edge(tmp_path):
    _, plan, assets, index, _, _, _ = fixture(tmp_path)
    patch = make_patch_template(plan, "main")
    for reason in ("version", "pipeline"):
        changed = deepcopy(assets)
        if reason == "version":
            changed.edges["load"].raw["evidence"][0]["source_version_id"] = "different"
        else:
            changed.edges["load"].raw["lineage_level"] = "pipeline_boundary"
        completed, _ = complete_patches(plan, changed, index, [patch])
        assert not completed[0]["edges_semantic"]


def test_fresh_builder_direct_edge_binds_through_registered_step(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "job.sql").write_text("INSERT INTO ops.result(id) SELECT a.id FROM ops.raw a;", encoding="utf-8")
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle)
    plan = json.loads((bundle / "processing_plan.json").read_text(encoding="utf-8"))
    catalog = bundle / "candidate_catalog"
    assets = load_knowledge_assets(catalog)
    index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    patches = [make_patch_template(plan, t["shard_id"]) for t in plan["tasks"]]
    completed, dispositions = complete_patches(plan, assets, index, patches)
    assert any(d["kind"] == "field_mapping" and d["status"] == "added" for d in dispositions)
    assert compile_semantic_patches(bundle, completed, preview=True)["changes"]
    invalid = deepcopy(index)
    for unit in invalid["units"]:
        unit.pop("sql_steps", None)
        unit.pop("sql_step", None)
    declined, _ = complete_patches(plan, assets, invalid, patches)
    assert all(not p["edges_semantic"] for p in declined)


def test_fresh_pipeline_completion_uses_local_instances_and_compiles(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "job.sql").write_text(
        "CREATE TABLE ops.tmp_x AS SELECT a.id FROM ops.raw a;\n"
        "INSERT INTO ops.result(id) SELECT t.id FROM ops.tmp_x t;", encoding="utf-8")
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle)
    plan = json.loads((bundle / "processing_plan.json").read_text(encoding="utf-8"))
    catalog = bundle / "candidate_catalog"
    assets = load_knowledge_assets(catalog)
    assert assets.pipeline_subgraphs
    index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    patches = [make_patch_template(plan, t["shard_id"]) for t in plan["tasks"]]
    completed, dispositions = complete_patches(plan, assets, index, patches)
    assert any(d["kind"] == "local_mapping" and d["status"] == "added" for d in dispositions)
    assert compile_semantic_patches(bundle, completed, preview=True)["changes"]
