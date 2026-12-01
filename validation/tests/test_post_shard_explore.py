import hashlib
import json
from types import SimpleNamespace

import pytest

from plugins.db_kb import post_shard_explore as explore


def sample():
    core = {"shard_id": "core_a", "owned_node_ids": ["node_a"], "source_paths": [],
            "upstream_shard_ids": [], "downstream_shard_weights": {}, "owned_pipeline_ids": [],
            "core_table_summaries": [{"node_id": "node_a", "name": "sample.result",
                "business_definition": "汇总结果", "stage": "result", "kind": "table"}], "text_summaries": []}
    deferred = {"shard_id": "tail_a", "kind": "text", "owned_node_ids": [],
                "owned_text_ids": ["text_a"], "readonly_node_ids": [], "source_paths": [],
                "owned_text_manifests": [{"text_id": "text_a", "baseline_title": "sample.py",
                    "source_version_ids": ["src_a"], "unit_ids": ["unit_a"]}],
                "raw_units": [{"unit_id": "unit_a", "source_version_id": "src_a", "text": "print(1)"}]}
    bundle = {"core_shards": [core], "deferred_shards": [deferred], "boundaries": [], "exceptions": []}
    domains = [{"domain_id": "dom_a", "title": "结果", "summary": "汇总结果与脚本",
                "shard_ids": ["core_a", "tail_a"], "preferred_entry_nodes": ["node_a"]}]
    return bundle, domains


def test_fallback_is_visible_source_bound_and_has_no_repaired_seed():
    bundle, _ = sample()
    pack, degraded = explore.assemble_pack(bundle, SimpleNamespace(), {})
    assert {r["job"] for r in degraded} == {"domains", "tail_a"}
    text = pack["deferred_text_updates"]["text_a"]
    assert text["expected_source_version_ids"] == ["src_a"]
    assert "print(1)" in text["body"]
    assert pack["boundary_issue_spec"]["raw"]["evidence"] == []
    assert "legacy_seed_token" not in explore.compact(pack)


@pytest.mark.parametrize("mutation", ["missing", "unknown", "entry"])
def test_domain_coverage_and_entry_membership(mutation):
    bundle, domains = sample()
    if mutation == "missing":
        domains[0]["shard_ids"].remove("tail_a")
    elif mutation == "unknown":
        domains[0]["shard_ids"].append("fictional")
    else:
        domains[0]["preferred_entry_nodes"] = ["fictional"]
    with pytest.raises(ValueError):
        explore.check_domains(domains, bundle)


def test_truncated_model_output_cannot_be_success():
    class Client:
        def chat(self, *args, **kwargs):
            return SimpleNamespace(text='{"texts":{}}', prompt_tokens=5, completion_tokens=4,
                                   finish_reason="length", usage_source="api")
    result, record = explore.call_json(Client(), "job", "prompt", {})
    assert result == {}
    assert record["status"] == "fallback"
    assert record["completion_tokens"] == 4


def test_only_surplus_closing_braces_can_be_repaired():
    assert explore.parse_object('{"texts":{}}}') == ({"texts": {}}, True)
    for text in ['{"texts":', '{"texts":{}} {"extra":1}', '{"texts":{}} prose', '[]']:
        with pytest.raises(ValueError):
            explore.parse_object(text)


def test_malformed_model_asset_shape_uses_visible_fallback():
    bundle, domains = sample()
    pack, degraded = explore.assemble_pack(bundle, SimpleNamespace(), {
        "domains": {"macro_domains": domains}, "tail_a": {"texts": ["bad"]}})
    assert degraded[0]["asset"] == "text_a"
    assert "print(1)" in pack["deferred_text_updates"]["text_a"]["body"]


def test_quote_checks_ignore_formatting_but_reject_reversed_formula():
    from scripts.quick_post_shard_eval import quote_supported
    evidence = {"body": "按 **`c / s`** 打分，另一个结论"}
    assert quote_supported("按 c / s 打分…另一个结论", evidence)
    assert not quote_supported("按 s / c 打分", evidence)


def test_manifest_completion_checks_source_identity_and_file_hash(tmp_path, monkeypatch):
    bundle, _ = sample()
    bundle["deferred_shards"][0]["raw_units"] = []
    (tmp_path / "unit.txt").write_bytes(b"print(1)")
    unit = {"unit_id": "unit_a", "source_version_id": "src_a", "text_path": "unit.txt",
            "text_sha256": hashlib.sha256(b"print(1)").hexdigest()}
    explore.save(tmp_path / "processing_plan.json", {"candidate_catalog": ".", "evidence_manifest": "index.json"})
    explore.save(tmp_path / "index.json", {"units": [unit]})
    monkeypatch.setattr(explore, "extract_post_shard_bundle", lambda *a: json.loads(json.dumps(bundle)))
    completed, _, added = explore.complete_inputs(tmp_path, tmp_path, tmp_path)
    assert added == ["unit_a"]
    assert completed["deferred_shards"][0]["raw_units"][0]["text"] == "print(1)"
    (tmp_path / "unit.txt").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="hash mismatch"):
        explore.complete_inputs(tmp_path, tmp_path, tmp_path)
    unit["source_version_id"] = "wrong_source"
    explore.save(tmp_path / "index.json", {"units": [unit]})
    with pytest.raises(ValueError, match="source mismatch"):
        explore.complete_inputs(tmp_path, tmp_path, tmp_path)


def test_text_job_keeps_manifest_identity_and_combines_only_bound_units():
    bundle, domains = sample()
    shard = bundle["deferred_shards"][0]
    shard["owned_text_manifests"][0]["unit_ids"].append("unit_b")
    shard["raw_units"].extend([
        {"unit_id": "unit_b", "source_version_id": "src_a", "text": "table content"},
        {"unit_id": "unit_other", "source_version_id": "src_other", "text": "unrelated"}])
    jobs = explore.make_jobs(bundle, SimpleNamespace())
    assert [j[0] for j in jobs] == ["domains", "text_a"]
    assert [u["unit_id"] for u in jobs[1][2]["raw_units"]] == ["unit_a", "unit_b"]
    pack, degraded = explore.assemble_pack(bundle, SimpleNamespace(), {
        "domains": {"macro_domains": domains}, "text_a": {"body": "combined content"}})
    assert not degraded
    assert list(pack["deferred_text_updates"]) == ["text_a"]


def test_zero_field_note_uses_exact_object_sql_without_graph_assumptions():
    assets = SimpleNamespace(nodes={"n": SimpleNamespace(raw={"fields": [],
        "object": {"fully_qualified_name": "one.sample"}})}, pipeline_subgraphs={})
    bundle = {"sql_usage": [
        {"unit_id": "read_probe", "op_type": "SELECT_OR_OTHER", "source_tables": ["ONE.SAMPLE"]},
        {"unit_id": "unrelated_ddl", "op_type": "CREATE", "target_table": "two.sample"}]}
    note = explore.zero_field_notes(bundle, assets)["n"]
    assert "read_probe" in note and "unrelated_ddl" not in note
    assert "不代表物理表无字段" in note


@pytest.fixture
def frozen_inputs(tmp_path, monkeypatch):
    bundle, _ = sample()
    units = []
    for uid, source in [("unit_a", "src_a"), ("unit_b", "src_a"), ("unit_other", "src_other")]:
        raw = uid.encode()
        (tmp_path / f"{uid}.txt").write_bytes(raw)
        units.append({"unit_id": uid, "source_version_id": source, "text_path": f"{uid}.txt",
                      "text_sha256": hashlib.sha256(raw).hexdigest()})
    explore.save(tmp_path / "processing_plan.json", {"candidate_catalog": ".", "evidence_manifest": "index.json"})
    monkeypatch.setattr(explore, "extract_post_shard_bundle", lambda *a: json.loads(json.dumps(bundle)))
    return bundle, units


@pytest.mark.parametrize("invalid", ["missing", "escape"])
def test_manifest_completion_rejects_missing_or_external_units(tmp_path, frozen_inputs, invalid):
    _, units = frozen_inputs
    if invalid == "missing":
        units = units[1:]
    else:
        units[0]["text_path"] = "../outside.txt"
    explore.save(tmp_path / "index.json", {"units": units})
    error, message = (KeyError, "unit_a") if invalid == "missing" else (ValueError, "escapes frozen catalog")
    with pytest.raises(error, match=message):
        explore.complete_inputs(tmp_path, tmp_path, tmp_path)


def test_isolated_node_completion_includes_only_same_source_context(tmp_path, frozen_inputs):
    bundle, units = frozen_inputs
    shard = bundle["deferred_shards"][0]
    shard.update(owned_text_manifests=[], owned_text_ids=[], owned_node_ids=["isolated"])
    explore.save(tmp_path / "index.json", {"units": units})
    completed, _, added = explore.complete_inputs(tmp_path, tmp_path, tmp_path)
    assert added == ["unit_b"]
    assert [u["unit_id"] for u in completed["deferred_shards"][0]["raw_units"]] == ["unit_a", "unit_b"]


@pytest.mark.parametrize("with_lines", [True, False], ids=["sql-lines-and-columns", "document-index-order"])
def test_job_receives_evidence_in_source_order(tmp_path, frozen_inputs, with_lines):
    bundle, units = frozen_inputs
    manifest = bundle["deferred_shards"][0]["owned_text_manifests"][0]
    manifest["unit_ids"] = ["unit_a", "unit_b", "unit_z"]
    first, second, unrelated = units
    payload = b"first statement"
    (tmp_path / "unit_z.txt").write_bytes(payload)
    opening = {**first, "unit_id": "unit_z", "text_path": "unit_z.txt",
               "text_sha256": hashlib.sha256(payload).hexdigest()}
    in_source_order = [opening, second, first]
    if with_lines:
        opening["locator"] = {"lines": [1, 1]}
        second["locator"] = {"lines": [1, 1], "columns": [10, 18]}
        first["locator"] = {"lines": [2, 2]}
    indexed = in_source_order[::-1] if with_lines else in_source_order
    explore.save(tmp_path / "index.json", {"units": [unrelated, *indexed]})

    completed, _, _ = explore.complete_inputs(tmp_path, tmp_path, tmp_path)
    _, _, job = explore.make_jobs(completed, SimpleNamespace())[1]
    assert job["manifest"] == manifest
    assert [u["unit_id"] for u in job["raw_units"]] == ["unit_z", "unit_b", "unit_a"]
    assert [u["text"] for u in job["raw_units"]] == ["first statement", "unit_b", "unit_a"]


def test_shared_source_assets_keep_separate_jobs_and_fallback_evidence():
    bundle, domains = sample()
    shard = bundle["deferred_shards"][0]
    shard["owned_text_ids"].append("text_b")
    shard["owned_text_manifests"].append({"text_id": "text_b", "baseline_title": "companion",
        "source_version_ids": ["src_a"], "unit_ids": ["unit_b"]})
    shard["raw_units"].append({"unit_id": "unit_b", "source_version_id": "src_a", "text": "companion evidence"})
    jobs = {name: payload for name, _, payload in explore.make_jobs(bundle, SimpleNamespace())}
    assert [u["unit_id"] for u in jobs["text_a"]["raw_units"]] == ["unit_a"]
    assert [u["unit_id"] for u in jobs["text_b"]["raw_units"]] == ["unit_b"]
    pack, degraded = explore.assemble_pack(bundle, SimpleNamespace(), {
        "domains": {"macro_domains": domains}, "text_a": {"body": "primary summary"}})
    updates = pack["deferred_text_updates"]
    assert set(updates) == {"text_a", "text_b"}
    assert [row["asset"] for row in degraded] == ["text_b"]
    assert "companion evidence" in updates["text_b"]["body"]
    assert "print(1)" not in updates["text_b"]["body"]
    assert updates["text_a"]["expected_source_version_ids"] == updates["text_b"]["expected_source_version_ids"]


@pytest.mark.parametrize("has_boundary", [False, True])
def test_generated_boundary_override_keeps_uncertainty_and_actual_evidence(has_boundary):
    from plugins.db_kb.post_shard_lab import _build_generic_boundary_issue_asset
    bundle, domains = sample()
    evidence = [{"source_version_id": "src_a", "locator": {"lines": [2, 3]}}] if has_boundary else []
    if has_boundary:
        bundle["boundaries"] = [{"kind": "uncertain_boundary", "detail": "Transfer requires confirmation", "evidence": evidence}]
    pack, _ = explore.assemble_pack(bundle, SimpleNamespace(), {"domains": {"macro_domains": domains}})
    asset = _build_generic_boundary_issue_asset(SimpleNamespace(source_versions={"unrelated": None}),
        {}, ["dom_a"], spec_override=pack["boundary_issue_spec"])
    assert asset.raw["basis"] == "inferred" and asset.raw["claims"] == []
    assert asset.raw["evidence"] == evidence
    assert "unrelated" not in explore.compact(asset.raw)
    assert "legacy_seed_token" not in asset.body and "跨环境落表/同步关系" not in asset.body
