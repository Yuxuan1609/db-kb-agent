"""Explicit original stage handoffs and complete reports; no live LLM calls."""
import json
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest

from core.llm_client import LLMResponse
from plugins.catalog_builder import service
from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.shard_assembly import submit_work
from plugins.db_kb.shard_reads import serve_ranges
from test_catalog_builder import material_env


def _receipt(reply):
    assert set(reply) == {"status", "receipt_path"}
    assert len(json.dumps(reply).encode("utf-8")) < 512
    assert Path(reply["receipt_path"]).is_absolute()
    receipt = read_json(Path(reply["receipt_path"]))
    assert receipt["execution_status"] == reply["status"]
    return receipt


def _submit_offline(pack):
    manifest = read_json(pack / "manifest.json")
    for sid in manifest["tasks"]:
        work = pack / "tasks" / sid / "work"
        context = read_json(work.parent / "context.json")
        evidence = [uid for uid, meta in context["evidence"].items() if meta["char_count"]]
        serve_ranges(pack, sid, [{"unit_id": uid, "char_range": [0, context["evidence"][uid]["char_count"]]}
                                 for uid in evidence])
        draft = read_json(work / "return.json")
        for row in draft["nodes"] + draft["edges"] + draft["texts"]:
            row.update(status="observed", evidence=evidence)
        for rows in draft.get("pipeline_details", {}).values():
            for row in rows.values():
                if row["status"] == "TODO":
                    row.update(status="observed", evidence=evidence, detail="Material read; execution unverified.")
        write_json(work / "return.json", draft)
        submit_work(work)
        write_json(work / "review.json", {"plan_id": manifest["plan_id"], "shard_id": sid,
                   "verdict": "待判断", "reason": "A known business issue needs L1 review", "related_shards": []})
        (work / "note.md").write_text("Known error needing host review\n" + "full note " * 150, encoding="utf-8")


class SemanticClient:
    model = "offline-generation"
    thinking_effort = "low"
    def chat(self, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        if "core" in payload:
            value = {"macro_domains": [{"domain_id": "dom_identifiers", "title": "Identifier delivery",
                "summary": "Identifier copies; execution unverified.",
                "shard_ids": [row["shard_id"] for row in payload["core"] + payload["deferred"]],
                "preferred_entry_nodes": [n["node_id"] for row in payload["core"] for n in row["tables"]]}]}
        elif payload["asset_kind"] == "text":
            value = {"body": "Identifier material; execution unverified.", "claims": []}
        else:
            value = {"business_definition": "Identifier source; execution unverified.", "fields": []}
        return LLMResponse(text=json.dumps(value), prompt_tokens=20, completion_tokens=10, finish_reason="stop")


def test_formal_validation_does_not_hide_known_report_issues_or_advance_a_phase(material_env, monkeypatch):
    source, work = material_env
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda *a, **k: pytest.fail("No model in preparation/inspection"))
    service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False})
    _submit_offline(work / "dispatch")
    reply = service.catalog_finalize({"workspace_dir": str(work), "action": "inspect"})
    receipt = _receipt(reply)
    assert reply["status"] == "success" and receipt["requires_host_review"]
    report = read_json(Path(receipt["result_path"]))
    assert report["structural_ready"] and report["requires_host_review"]
    row = next(iter(report["tasks"].values()))
    assert row["review"]["verdict"] == "待判断" and "known business issue" in row["review"]["reason"]
    assert len(row["note"]) > 1000 and row["note"].endswith("full note ")
    assert not (work / "assembled").exists() and not (work / "post_shard").exists()


def test_inspection_does_not_read_or_replay_catalog_level_history(material_env):
    source, work = material_env
    prepared = _receipt(service.catalog_builder({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False}))
    assert read_json(Path(prepared["result_path"]))["master_task"] == str(work / "dispatch/MASTER_TASK.md")
    _submit_offline(work / "dispatch")
    (work / "assembled").mkdir()
    # Even malformed, very large historical detail is only a path here. The host
    # can inspect it separately; it must not be parsed just to inspect a shard.
    historical = work / "assembled/assembly.json"
    historical.write_text("large historical detail\n" * 100000, encoding="utf-8")
    receipt = _receipt(service.catalog_finalize({"workspace_dir": str(work), "action": "inspect"}))
    assert receipt["execution_status"] == "success"
    assert receipt["report_paths"]["assembled/assembly.json"] == str(historical)
    assert "large historical detail" not in Path(receipt["result_path"]).read_text(encoding="utf-8")


def test_phase_failure_has_a_small_receipt_and_preserves_the_error(material_env, monkeypatch):
    source, work = material_env
    service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False})
    message = "original failure with full evidence " * 10000
    def fail(*args, **kwargs):
        raise ValueError(message)
    monkeypatch.setattr("plugins.db_kb.shard_assembly.run_assembly", fail)
    receipt = _receipt(service.catalog_finalize({"workspace_dir": str(work), "action": "assemble"}))
    assert receipt["execution_status"] == "error" and receipt["message"] == message
    assert receipt["error_type"] == "ValueError" and not receipt["operation_returned"]
    assert not (work / "assembled").exists()


@pytest.mark.parametrize("signal", ["cancel", "unavailable"])
def test_tool_receipts_preserve_host_control_exceptions(monkeypatch, signal):
    from core.checkpoint import CancelSignal
    from core.llm_client import LLMUnavailable
    error = CancelSignal if signal == "cancel" else LLMUnavailable
    def fail(*args, **kwargs):
        raise error("host control")
    monkeypatch.setattr(service, "finalize_catalog", fail)
    with pytest.raises(error, match="host control"):
        service.catalog_finalize({"action": "inspect"})


def test_original_m3_post_shard_apply_migration_and_publication_require_separate_host_calls(material_env, monkeypatch, asset_root):
    source, work = material_env
    _receipt(service.catalog_builder({"source_dir": str(source), "workspace_dir": str(work), "catalog_id": "host-phases",
                                      "catalog_title": "客户标识流转知识库", "load_guidance": False}))
    _submit_offline(work / "dispatch")
    from plugins.db_kb.engine import KBWorkspace
    workspace = KBWorkspace(asset_root)
    workspace.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.engine.get_kb_workspace", lambda: workspace)
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda **kwargs: SemanticClient())
    for action, absent in [("assemble", "post_shard"), ("synthesize", "post_catalog"),
                           ("apply", "logical_catalog"), ("migrate", "unused")]:
        receipt = _receipt(service.catalog_finalize({"workspace_dir": str(work), "action": action}))
        assert receipt["execution_status"] == "success"
        result = read_json(Path(receipt["result_path"]))
        assert result["action"] == action and result["requires_host_review"]
        assert "reports" not in result and all(isinstance(p, str) for p in result["report_paths"].values())
        assert not (work / absent).exists()
    target = work.parent / "published"
    receipt = _receipt(service.catalog_finalize({"workspace_dir": str(work), "action": "publish", "catalog_root": str(target)}))
    result = read_json(Path(receipt["result_path"]))
    assert all(result["result"]["invariants"].values())
    assert target in workspace._known_catalog_roots and workspace.catalog_root == asset_root
    from plugins.db_kb.asset_loader import load_knowledge_assets
    published = load_knowledge_assets(target)
    assert published.catalog_id == "host-phases" and published.metadata["title"] == "客户标识流转知识库"
    with pytest.raises((ValueError, FileExistsError)):
        service.finalize_catalog({"workspace_dir": str(work), "action": "publish", "catalog_root": str(target)})


def test_post_shard_model_calls_keep_host_identity_and_cancellation(material_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from core.checkpoint import CancelSignal
    import core.session as sessions
    monkeypatch.setattr(sessions, "_context", threading.local())
    sessions.set_task_context("session", "parent")
    sessions.set_running_task_id("background")
    cancelled = [False]
    monkeypatch.setattr("core.task_runner.get_shared_runner", lambda: SimpleNamespace(
        check=lambda tid: SimpleNamespace(cancelled=cancelled[0], cancel_reason="test")))
    identities = []
    class Client(SemanticClient):
        def chat(self, **kwargs):
            identities.append((sessions.get_task_context(), sessions.get_call_context(), kwargs["timeout"]))
            return LLMResponse(text="{}")
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda **kwargs: Client())
    from plugins.catalog_builder.runtime import HostModelClient
    with sessions.call_scope({"background_task_id": "background", "record_id": "phase-call"}):
        client = HostModelClient()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(client.chat, messages=[]).result()
        cancelled[0] = True
        with pytest.raises(CancelSignal):
            pool.submit(client.chat, messages=[]).result()
    assert identities[0][0] == ("session", "parent")
    assert identities[0][1]["background_task_id"] == "background" and identities[0][2] == 180


def test_post_shard_cancellation_is_not_converted_into_fallback():
    from core.checkpoint import CancelSignal
    from plugins.db_kb.post_shard_explore import call_json
    class Client:
        def chat(self, *args, **kwargs):
            raise CancelSignal("cancelled")
    with pytest.raises(CancelSignal):
        call_json(Client(), "job", "prompt", {})
