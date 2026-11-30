"""Standalone execution checks with deterministic responses, never a real API."""
import json

import httpx
from openai import OpenAI
import pytest

from core.llm_client import LLMClient, LLMResponse
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import catalog_fingerprint
from plugins.db_kb.processing_runner import run_processing_tasks


class FakeLLM:
    model = "offline-test"
    temperature = 0.1

    def __init__(self, *, invalid_first=False):
        self.requests = []
        self.invalid_first = invalid_first

    def chat(self, messages, **kwargs):
        request = json.loads(messages[-1]["content"])
        self.requests.append(request)
        if request["mode"] == "notes":
            value = {"facts": [{"statement": p["text"][:40] + p["text"][-40:], "basis": "direct",
                                "evidence": [p["id"]]} for p in request["evidence"]], "issues": []}
        else:
            evidence = [request["evidence"][0]["id"]] if "evidence" in request else request["evidence_notes"][0]["facts"][0]["evidence"]
            if self.invalid_first and len(self.requests) == 1:
                evidence = ["never_read"]
            owned = request["task"]["owned"]
            value = {
                "nodes_semantic": {n["node_id"]: {"business_definition": "Synthetic identifier output", "basis": "inferred", "evidence": evidence} for n in owned["nodes"]},
                "edges_semantic": {e["edge_id"]: {"summary": "Copies identifiers", "evidence": evidence} for e in owned["edges"]},
                "texts_draft": [{"text_id": t["text_id"], "body": "Synthetic explanation; script execution remains unverified.", "basis": "inferred", "evidence": evidence} for t in owned["texts"]],
                "structure_proposals": [], "issues": [],
            }
        return LLMResponse(text=json.dumps(value), prompt_tokens=100, completion_tokens=50, usage_source="api")


def _bundle(tmp_path, *, long_text=False):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "job.sql").write_text("CREATE TABLE ops.result(id INT);\nINSERT INTO ops.result SELECT id FROM ops.raw;\n", encoding="utf-8")
    content = ("The output retains input identifiers and only represents a material description.\n" * 150 + "TAIL_MARKER") if long_text else "The output retains identifiers."
    (source / "notes.md").write_text(content, encoding="utf-8")
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle, max_context_chars=9000 if long_text else 24000, reserved_chars=1000)
    plan = json.loads((bundle / "processing_plan.json").read_text(encoding="utf-8"))
    return bundle, plan


def test_real_contract_compile_and_resume_without_recalling_model(tmp_path):
    bundle, plan = _bundle(tmp_path)
    before = catalog_fingerprint(bundle / "candidate_catalog")
    selected = [t["shard_id"] for t in plan["tasks"]]
    llm = FakeLLM()
    run = tmp_path / "run"
    result = run_processing_tasks(bundle, run, selected, llm=llm)
    assert result["status"] == "completed" and result["accepted_tasks"] == len(selected)
    assert result["prompt_tokens"] == 100 * len(selected)
    compiled = load_knowledge_assets(result["output_catalog"])
    assert all(n.raw["business_definition"] == "Synthetic identifier output" for n in compiled.nodes.values())
    assert all(t.body.strip().startswith("Synthetic explanation") for t in compiled.texts.values())
    assert catalog_fingerprint(bundle / "candidate_catalog") == before
    count = len(llm.requests)
    assert run_processing_tasks(bundle, run, selected, llm=llm, resume=True)["status"] == "completed"
    assert len(llm.requests) == count
    with pytest.raises(ValueError, match="same plan"):
        run_processing_tasks(bundle, run, selected, llm=llm, resume=True, max_calls=13)


def test_segmented_reading_retains_all_ranges_and_bounded_messages(tmp_path):
    bundle, plan = _bundle(tmp_path, long_text=True)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    llm = FakeLLM()
    run = tmp_path / "run"
    result = run_processing_tasks(bundle, run, [task["shard_id"]], llm=llm)
    assert result["status"] == "completed"
    assert len([r for r in llm.requests if r["mode"] == "notes"]) >= 2
    assert "TAIL_MARKER" in json.dumps(llm.requests[-1])
    evidence = json.loads((run / "tasks" / task["shard_id"] / "evidence.json").read_text(encoding="utf-8"))
    ranges = evidence["planned_ranges"]
    assert ranges[0]["offset"] == 0
    assert all(left["end_offset"] == right["offset"] for left, right in zip(ranges, ranges[1:]))
    assert ranges[-1]["end_offset"] == task["workload"]["evidence_chars"]
    assert all(c["input_chars"] <= 8000 for c in result["calls"])
    assert all("source_position" in piece and "source_version_id" in piece
               for request in llm.requests for piece in request.get("evidence", []))


def test_unread_citation_gets_one_bounded_repair(tmp_path):
    bundle, plan = _bundle(tmp_path)
    task = next(t for t in plan["tasks"] if t["kind"] == "tables")
    llm = FakeLLM(invalid_first=True)
    result = run_processing_tasks(bundle, tmp_path / "run", [task["shard_id"]], llm=llm)
    assert result["status"] == "completed" and len(llm.requests) == 2
    assert result["tasks"][task["shard_id"]]["validation_errors"][0]["code"] == "unread_evidence"
    assert llm.requests[-1]["validation_feedback"]["code"] == "unread_evidence"


def test_resume_reuses_validated_batch_and_rejects_modified_checkpoint(tmp_path):
    class Interrupted(FakeLLM):
        def chat(self, messages, **kwargs):
            if len(self.requests) == 1:
                raise RuntimeError("offline interruption before batch two")
            return super().chat(messages, **kwargs)

    bundle, plan = _bundle(tmp_path, long_text=True)
    sid = next(t["shard_id"] for t in plan["tasks"] if t["kind"] == "text")
    run = tmp_path / "run"
    first = Interrupted()
    assert run_processing_tasks(bundle, run, [sid], llm=first)["status"] == "failed"
    checkpoint = run / "tasks" / sid / "checkpoints/0001.json"
    saved = checkpoint.read_bytes()
    edited = json.loads(saved)
    edited["notes"]["facts"][0]["statement"] = "changed"
    checkpoint.write_text(json.dumps(edited), encoding="utf-8")
    next_llm = FakeLLM()
    rejected = run_processing_tasks(bundle, run, [sid], llm=next_llm, resume=True)
    assert rejected["tasks"][sid]["error_code"] == "invalid_checkpoint"
    assert not next_llm.requests
    checkpoint.write_bytes(saved)
    result = run_processing_tasks(bundle, run, [sid], llm=next_llm, resume=True)
    assert result["status"] == "completed"
    assert first.requests[0] not in next_llm.requests
    assert next_llm.requests[-1]["evidence_notes"][0] == json.loads(saved)["notes"]


def test_call_budget_keeps_unstarted_tasks_and_accepted_results(tmp_path):
    bundle, plan = _bundle(tmp_path)
    selected = [t["shard_id"] for t in plan["tasks"]]
    result = run_processing_tasks(bundle, tmp_path / "run", selected, llm=FakeLLM(), max_calls=1)
    assert result["status"] == "partial" and result["logical_calls"] == 1
    assert result["selected_tasks"] == len(selected) and result["accepted_tasks"] == 1
    assert sum(t["status"] == "not_started" for t in result["tasks"].values()) == len(selected)-1


def test_stale_bundle_rejected_before_any_call(tmp_path):
    bundle, plan = _bundle(tmp_path)
    (bundle / "candidate_catalog/changed.txt").write_text("unexpected", encoding="utf-8")
    llm = FakeLLM()
    with pytest.raises(ValueError, match="immutable"):
        run_processing_tasks(bundle, tmp_path / "run", [plan["tasks"][0]["shard_id"]], llm=llm)
    assert not llm.requests and not (tmp_path / "run").exists()


def test_truncated_json_does_not_retry_at_the_same_output_limit(tmp_path):
    class TruncatedLLM(FakeLLM):
        def chat(self, messages, **kwargs):
            self.requests.append(messages)
            return LLMResponse(text='{"texts_draft":[', prompt_tokens=100,
                               completion_tokens=kwargs["max_tokens"], usage_source="api")

    bundle, plan = _bundle(tmp_path)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    llm = TruncatedLLM()
    result = run_processing_tasks(bundle, tmp_path / "run", [task["shard_id"]], llm=llm, repair_attempts=2)
    assert result["status"] == "failed" and len(llm.requests) == 1
    assert result["tasks"][task["shard_id"]]["error_code"] == "output_budget_exhausted"
    assert "output_catalog" not in result


def test_generic_issue_cannot_hide_unprocessed_owned_assets(tmp_path):
    class MissingLLM(FakeLLM):
        def chat(self, messages, **kwargs):
            return LLMResponse(text='{"issues":[{"reason":"Not processed"}]}', usage_source="api")

    bundle, plan = _bundle(tmp_path)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    result = run_processing_tasks(bundle, tmp_path / "run", [task["shard_id"]], llm=MissingLLM(), repair_attempts=0)
    assert result["status"] == "failed"
    assert result["tasks"][task["shard_id"]]["error_code"] == "incomplete_asset_coverage"


@pytest.mark.parametrize("unlimited,explicit,expected", [
    (True, None, None), (False, None, 8000), (False, 9000, 9000),
])
def test_output_override_reaches_sdk_without_mutating_config(tmp_path, unlimited, explicit, expected):
    sent = []
    fake = FakeLLM()

    def respond(request):
        body = json.loads(request.content)
        sent.append(body)
        response = fake.chat(body["messages"])
        return httpx.Response(200, json={
            "id": "offline", "object": "chat.completion", "created": 0, "model": "offline-test",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": response.text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        })

    bundle, plan = _bundle(tmp_path)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    run = tmp_path / "run"
    with OpenAI(api_key="offline-only", base_url="https://offline.invalid/v1",
                http_client=httpx.Client(transport=httpx.MockTransport(respond))) as sdk:
        llm = LLMClient(sdk, "offline-test")
        llm.max_tokens = 8000
        llm.thinking_enabled = True
        llm.thinking_effort = "max"
        result = run_processing_tasks(bundle, run, [task["shard_id"]], llm=llm,
                                      max_output_tokens=explicit, no_output_limit=unlimited,
                                      request_timeout=600)
        assert llm.max_tokens == 8000
    assert result["status"] == "completed"
    assert len(sent) == 1
    assert sent[0]["reasoning_effort"] == "max"
    assert sent[0]["thinking"] == {"type": "enabled"}
    recorded = json.loads((run / "calls/0001_request.json").read_text(encoding="utf-8"))
    assert recorded["timeout"] == 600
    assert result["limits"]["max_output_tokens"] == expected
    for payload in (sent[0], recorded):
        if unlimited:
            assert "max_tokens" not in payload
        else:
            assert payload["max_tokens"] == expected
    with pytest.raises(ValueError, match="same plan"):
        run_processing_tasks(bundle, run, [task["shard_id"]], llm=llm, resume=True,
                             no_output_limit=unlimited, max_output_tokens=explicit)


def test_invalid_json_without_output_cap_still_reports_parse_error(tmp_path):
    class InvalidLLM(FakeLLM):
        def chat(self, messages, **kwargs):
            assert kwargs["max_tokens"] is None
            return LLMResponse(text='{"texts_draft":[', completion_tokens=20000, usage_source="api")

    bundle, plan = _bundle(tmp_path)
    task = next(t for t in plan["tasks"] if t["kind"] == "text")
    result = run_processing_tasks(bundle, tmp_path / "run", [task["shard_id"]], llm=InvalidLLM(),
                                  no_output_limit=True, repair_attempts=0)
    assert result["status"] == "failed" and result["logical_calls"] == 1
    assert result["tasks"][task["shard_id"]]["error_code"] == "invalid_json"
