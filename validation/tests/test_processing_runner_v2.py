"""The standalone runner has its own exact-read and pipeline acceptance path."""
import json
from copy import deepcopy

import pytest

from core.llm_client import LLMResponse
from plugins.db_kb.processing_evidence import FrozenEvidence
from plugins.db_kb.processing_runner import _evidence_batches, _merge_page_patches, _task_pages, _check_page_scope, _compact_pipeline, ProcessingRunError, run_processing_tasks
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_contracts import make_patch_template
from plugins.db_kb.pipeline_graph import structural_fingerprint
from test_db_kb_processing_compiler import _reseal_plan
from test_db_kb_processing_runner import FakeLLM, _bundle
from test_pipeline_compiler import pipeline_bundle


def test_disjoint_ranges_have_unique_exact_citations_and_real_receipts(tmp_path):
    bundle, plan = _bundle(tmp_path, long_text=True)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    uid = task["candidate_evidence_unit_ids"][0]
    task["primary_evidence_unit_ids"] = [uid]
    task["required_evidence_ranges"] = {uid: [[0, 10], [30, 45]]}
    _reseal_plan(bundle, bundle / "candidate_catalog", plan)
    run = tmp_path / "run"
    llm = FakeLLM()
    result = run_processing_tasks(bundle, run, [task["shard_id"]], llm=llm)
    assert result["status"] == "completed"
    pieces = llm.requests[0]["evidence"]
    assert [p["char_range"] for p in pieces] == [[0, 10], [30, 45]]
    assert len({p["id"] for p in pieces}) == 2
    receipts = list((run / "receipts").glob("*.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert [p["char_range"] for p in receipt["delivered_ranges"]] == [[0, 10], [30, 45]]
    aliases = json.loads((run / "tasks" / task["shard_id"] / "evidence.json").read_text(encoding="utf-8"))["aliases"]
    assert [r["char_range"] for r in aliases.values()] == [[0, 10], [30, 45]]


def test_planning_or_failed_transport_never_creates_read_receipts(tmp_path):
    class Broken(FakeLLM):
        def chat(self, **kwargs):
            raise RuntimeError("transport not delivered")

    bundle, plan = _bundle(tmp_path)
    task = plan["tasks"][0]
    run = tmp_path / "run"
    result = run_processing_tasks(bundle, run, [task["shard_id"]], llm=Broken(), repair_attempts=0)
    assert result["status"] == "failed" and not (run / "receipts").exists()
    uid = task["candidate_evidence_unit_ids"][0]
    task["required_evidence_ranges"] = {uid: [[0, 9999999]]}
    with pytest.raises(ProcessingRunError, match="bounded Unicode"):
        _evidence_batches(bundle / "candidate_catalog", task, {}, 20000)


@pytest.mark.parametrize("local_semantics", [True, False])
def test_pipeline_standalone_contract_and_step_coverage(tmp_path, local_semantics):
    bundle, catalog, plan, _ = pipeline_bundle(tmp_path)
    reader = FrozenEvidence(catalog)
    task = plan["tasks"][0]
    task.update(context_limit_chars=40000, reserved_chars=1000,
                candidate_evidence_unit_ids=list(reader.units), primary_evidence_unit_ids=list(reader.units),
                readonly_node_ids=["raw"])
    _reseal_plan(bundle, catalog, plan)

    class PipelineLLM(FakeLLM):
        def chat(self, messages, **kwargs):
            response = super().chat(messages, **kwargs)
            value = json.loads(response.text)
            request = self.requests[-1]
            assert request["task"]["pipeline_details"]["pipe"]["records"]["step"]["write_local_id"] == "output"
            if local_semantics:
                value["pipeline_details"] = {"pipe": {"step": {
                    "summary": "Preserves the identifier", "basis": "direct",
                    "evidence": [request["evidence"][0]["id"]]}}}
            return LLMResponse(text=json.dumps(value), usage_source="api")

    result = run_processing_tasks(bundle, tmp_path / "run", [task["shard_id"]], llm=PipelineLLM(), repair_attempts=0)
    if local_semantics:
        assert result["status"] == "completed"
        graph = json.loads((tmp_path / "run/tasks/main/patch.json").read_text(encoding="utf-8"))
        assert graph["pipeline_details"]["pipe"]["step"]["evidence"][0]["char_range"]
    else:
        assert result["tasks"]["main"]["error_code"] == "incomplete_pipeline_coverage"


def test_structural_step_and_boundary_need_no_semantics_or_issue(tmp_path):
    bundle, catalog, plan, _ = pipeline_bundle(tmp_path)
    path = catalog / "graph/pipelines/pipe.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    graph["records"]["step"]["semantic_requirement"] = "structural"
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    path.write_text(json.dumps(graph), encoding="utf-8")
    task = plan["tasks"][0]
    task.update(context_limit_chars=40000, reserved_chars=1000,
                candidate_evidence_unit_ids=list(FrozenEvidence(catalog).units), readonly_node_ids=["raw"])
    _reseal_plan(bundle, catalog, plan)
    llm = FakeLLM()
    result = run_processing_tasks(bundle, tmp_path / "run", ["main"], llm=llm, repair_attempts=0)
    assert result["status"] == "completed"
    context = llm.requests[0]["task"]
    assert {e["edge_id"] for e in context["owned"]["edges"]} == {"load"}
    assert next(i for i in context["work_items"] if i.get("local_id") == "step")["structural"]
    patch = json.loads((tmp_path / "run/tasks/main/patch.json").read_text(encoding="utf-8"))
    assert not patch["pipeline_details"] and not patch["issues"]
    assert "pin" not in patch["edges_semantic"] and "pout" not in patch["edges_semantic"]


def _large_pipeline(tmp_path):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    path = catalog / "graph/pipelines/pipe.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    graph["records"]["step"]["evidence"] = [ref]
    for number in range(20):
        lid = f"step_{number:02d}"
        graph["records"][lid] = {**deepcopy(graph["records"]["step"]), "local_id": lid}
        graph["relations"].extend([
            {**deepcopy(graph["relations"][0]), "relation_id": f"read{number}", "to_local_id": lid},
            {**deepcopy(graph["relations"][1]), "relation_id": f"write{number}", "from_local_id": lid}])
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    path.write_text(json.dumps(graph), encoding="utf-8")
    task = plan["tasks"][0]
    task.update(context_limit_chars=10000, reserved_chars=1000,
                candidate_evidence_unit_ids=list(FrozenEvidence(catalog).units), readonly_node_ids=["raw"])
    _reseal_plan(bundle, catalog, plan)
    return bundle, plan


class PagedLLM(FakeLLM):
    def __init__(self, *, break_second=False, out_of_page=False):
        super().__init__()
        self.break_second, self.out_of_page = break_second, out_of_page

    def chat(self, messages, **kwargs):
        request = json.loads(messages[-1]["content"])
        self.requests.append(request)
        if self.break_second and len(self.requests) == 2:
            raise RuntimeError("Interrupted after first durable page")
        context = request["task"]
        evidence = [request["evidence"][0]["id"]] if request.get("evidence") else []
        value = {"issues": [], "pipeline_details": {}}
        for item in context["work_items"]:
            if item.get("local_id") and evidence:
                value["pipeline_details"].setdefault(item["asset_id"], {})[item["local_id"]] = {
                    "summary": "The registered step preserves identifiers", "basis": "direct", "evidence": evidence}
            elif not item.get("structural"):
                value["issues"].append({**{k: v for k, v in item.items() if k in {"asset_id", "local_id"}},
                                        "reason": "No accepted interpretation for this work item"})
        if self.out_of_page:
            value["nodes_semantic"] = {"pipe": {"business_definition": "Outside this page", "evidence": evidence}}
        return LLMResponse(text=json.dumps(value), usage_source="api")


def test_large_pipeline_pages_resume_and_cover_every_internal_step(tmp_path):
    bundle, plan = _large_pipeline(tmp_path)
    run = tmp_path / "run"
    first = PagedLLM(break_second=True)
    result = run_processing_tasks(bundle, run, ["main"], llm=first, max_calls=100, max_read_batches=100, repair_attempts=0)
    assert result["status"] == "failed" and result["tasks"]["main"]["pages_completed"] == 1
    assert (run / "tasks/main/partial_patch.json").exists()
    next_llm = PagedLLM()
    result = run_processing_tasks(bundle, run, ["main"], llm=next_llm, max_calls=100, max_read_batches=100, repair_attempts=0, resume=True)
    assert result["status"] == "completed", result["tasks"]["main"]
    assert first.requests[0] not in next_llm.requests
    patch = json.loads((run / "tasks/main/patch.json").read_text(encoding="utf-8"))
    assert set(patch["pipeline_details"]["pipe"]) == {"step", *(f"step_{n:02d}" for n in range(20))}
    assert all(c["input_chars"] <= 9000 for c in result["calls"])
    pages = json.loads((run / "tasks/main/pages.json").read_text(encoding="utf-8"))
    assert set(uid for page in pages for uid in page["primary_evidence_unit_ids"]) >= set(plan["tasks"][0]["candidate_evidence_unit_ids"])


def test_page_scope_rejects_other_owned_asset_and_preserves_no_false_acceptance(tmp_path):
    bundle, _ = _large_pipeline(tmp_path)
    result = run_processing_tasks(bundle, tmp_path / "run", ["main"], llm=PagedLLM(out_of_page=True), repair_attempts=0)
    assert result["tasks"]["main"]["error_code"] == "page_scope_violation"


def test_page_merge_keys_fields_and_claims_and_rejects_conflicting_values(tmp_path):
    _, plan = _large_pipeline(tmp_path)
    parts = [make_patch_template(plan, "main") for _ in range(2)]
    for number, part in enumerate(parts):
        part["nodes_semantic"] = {"result": {"key_fields_semantic": [{"field_id": str(number), "comment": "Field note"}]}}
        part["texts_draft"] = [{"text_id": "text", "claims": [{"claim_id": str(number), "statement": "Claim"}]}]
    merged = _merge_page_patches(plan, plan["tasks"][0], parts)
    assert len(merged["nodes_semantic"]["result"]["key_fields_semantic"]) == 2
    assert len(merged["texts_draft"][0]["claims"]) == 2
    assert _merge_page_patches(plan, plan["tasks"][0], [merged, merged]) == merged
    parts[1]["texts_draft"][0]["claims"][0] = {"claim_id": "0", "statement": "Conflicting claim"}
    with pytest.raises(ProcessingRunError, match="Incompatible page values"):
        _merge_page_patches(plan, plan["tasks"][0], parts)


def test_text_claim_navigation_pages_preserve_all_identities_and_limit_writes(tmp_path):
    bundle, plan = _large_pipeline(tmp_path)
    catalog = bundle / "candidate_catalog"
    assets = load_knowledge_assets(catalog)
    task = plan["tasks"][0]
    tid = task["owned_text_ids"][0]
    ref = next(iter(FrozenEvidence(catalog).units.values()))
    assets.texts[tid].raw["claims"] = [
        {"claim_id": f"c{n}", "statement": "Unabridged statement. " * 30, "basis": "direct",
         "evidence": [{k: ref[k] for k in ("unit_id", "source_version_id", "locator")}]} for n in range(20)]
    task["schema_alignment"] = {"config_id": "alignment", "groups": [
        {"canonical_name": f"unrelated.t{n}", "native_ids": [f"unrelated_{n}"],
         "physical_names": [f"unrelated.t{n}"]} for n in range(200)]}
    pages = _task_pages(task, assets, FrozenEvidence(catalog).index, 7800)
    fragments = [c for _, c in pages if any("claim_ids" in i for i in c["work_items"])]
    assert len(fragments) == 20
    assert {cid for c in fragments for item in c["work_items"] for cid in item["claim_ids"]} == {f"c{n}" for n in range(20)}
    assert all(not c["schema_alignment"]["groups"] for _, c in pages)
    patch = make_patch_template(plan, "main")
    patch["texts_draft"] = [{"text_id": tid, "claims": [{"claim_id": "c0", "statement": "Corrected"}]}]
    _check_page_scope(patch, fragments[0])
    patch["texts_draft"][0]["body"] = "This would overwrite other claim pages"
    with pytest.raises(ProcessingRunError, match="only amend"):
        _check_page_scope(patch, fragments[0])
    assets.nodes["result"].raw["business_definition"] = "Unbreakable existing explanation " * 2000
    with pytest.raises(ProcessingRunError, match="node:result.*not truncated"):
        _task_pages(task, assets, FrozenEvidence(catalog).index, 7800)


def test_baseline_is_delivered_before_variant_without_extra_authority(tmp_path):
    bundle, plan = _large_pipeline(tmp_path)
    catalog = bundle / "candidate_catalog"
    task = plan["tasks"][0]
    baseline, variant = task["candidate_evidence_unit_ids"][:2]
    task["primary_evidence_unit_ids"] = [variant]
    task["reading_plan"] = {variant: {"version_diff": {"baseline_unit_id": baseline}}}
    _, batches, _ = _evidence_batches(catalog, task, {}, 20000)
    assert [piece["unit_id"] for batch in batches for piece in batch] == [baseline, variant]
    task["candidate_evidence_unit_ids"].remove(baseline)
    with pytest.raises(ProcessingRunError, match="outside read authority"):
        _evidence_batches(catalog, task, {}, 20000)


def test_pipeline_navigation_omits_only_duplicate_field_display_names():
    graph = {"pipeline_node_id": "pipe", "structure_fingerprint": "frozen", "records": {
        "local": {"local_id": "local", "kind": "table_instance", "source_version_id": "version",
                  "fields": [{"field_id": "id", "name": "id", "data_type": "INT", "comment": "Identifier", "basis": "direct"},
                             {"field_id": "code", "name": "Business Code", "data_type": "VARCHAR", "comment": "Business meaning"}]}}}
    original = deepcopy(graph)
    fields = _compact_pipeline(graph)["records"]["local"]["fields"]
    assert fields == [
        {"field_id": "id", "data_type": "INT", "comment": "Identifier", "basis": "direct"},
        {"field_id": "code", "name": "Business Code", "data_type": "VARCHAR", "comment": "Business meaning"}]
    assert graph == original
