"""Offline regressions for constrained hosts through the real builder and publish entries."""
from pathlib import Path
from zipfile import ZipFile

import pytest

from plugins.catalog_builder import service
from plugins.db_kb.clustering_lab.contracts import read_json
from plugins.db_kb.shard_reads import serve_ranges
from test_catalog_builder import material_env
from test_catalog_builder_phases import SemanticClient, _submit_offline
from test_catalog_append import reg, start, submit_local, phase


PROFILE = {"context_tokens": 1024, "target_fraction": .2, "max_fraction": .4, "supports_subagents": False}


def test_single_agent_pack_is_bounded_and_resumable(material_env):
    source, root = material_env
    (source / "broken.pdf").write_bytes(b"%PDF-damaged")
    (source / "readme.md").write_text("资料 alpha " * 500, encoding="utf-8")
    args = dict(source_dir=str(source), workspace_dir=str(root), load_guidance=False, execution_profile=PROFILE)
    result = service.prepare_catalog(args)
    assert "broken.pdf" in result["material_warning"]
    assert result["supports_subagents"] is False and result["recommended_parallelism"] == 1
    assert result["todo_total"] > 0 and result["next_todos"]
    assert Path(result["master_task"]).name == "TODO.md"
    pack = root / "dispatch"
    windows = sorted(pack.glob("tasks/*/reading/*.json"))
    assert windows
    for file in windows:
        requests = read_json(file)
        assert 4 * sum(b-a for row in requests for a,b in [row["char_range"]]) <= 1024 * .4
    file = windows[0]
    serve_ranges(pack, file.parents[1].name, read_json(file))
    inspected = service.finalize_catalog({"workspace_dir": str(root), "action": "inspect"})
    assert inspected["todo_done"] >= 1 and "[x]" in Path(inspected["todo_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("append", [False, True])
def test_execution_mode_survives_prompt_render_and_pack_refresh(material_env, asset_root, parallel, append):
    from core.layers.l0_5_1.manager import L1Agent
    from plugins.db_kb.shard_task_pack import refresh_master_brief

    from core.tools.custom_subagent import _SUB_SYSTEM
    assert all(label in _SUB_SYSTEM for label in ("主代理串行", "允许子代理并行", "TODO.md"))
    system = L1Agent(None)._build_system_prompt()
    assert all(label in system for label in ("主代理串行", "允许子代理并行", "target_fraction", "max_fraction"))
    source, root = material_env
    args = dict(source_dir=str(source), workspace_dir=str(root), load_guidance=False,
                execution_profile={**PROFILE, "supports_subagents": parallel})
    if append:
        args.update(mode="append", catalog_root=str(asset_root))
    result = service.prepare_catalog(args)
    pack = root / "dispatch"
    label = "允许子代理并行" if parallel else "主代理串行"
    for refresh in (False, True):
        if refresh:
            refresh_master_brief(pack, batch_size=4)
        payload = read_json(pack / "dispatch_prompts.json")
        assert payload["execution_profile"]["supports_subagents"] is parallel
        assert label in (pack / "MASTER_TASK.md").read_text(encoding="utf-8")
        if not parallel:
            assert payload["batch_size"] == 1
        for sid, slot in payload["shards"].items():
            prompt = Path(result["prompt_files"][sid]).read_text(encoding="utf-8")
            assert prompt == slot["subagent_prompt"]
            task = (pack / "tasks" / sid / "TASK.md").read_text(encoding="utf-8")
            for text in (task, prompt):
                assert "TODO.md" in text and "--compact-text" in text
                assert "--read-required" not in text
                assert ("主代理" in text) is (not parallel)
            if append:
                assert "matched_nodes.json" in prompt


def test_documents_without_sql_still_dispatch_readable_materials(material_env):
    source, root = material_env
    (source / "job.sql").unlink()
    (source / "readable.md").write_text("Dispatch is reviewed daily.", encoding="utf-8")
    (source / "old.doc").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1"))
    result = service.prepare_catalog(dict(source_dir=str(source), workspace_dir=str(root), load_guidance=False))
    assert result["prompt_files"] and result["readable_count"] == 1 and result["gap_count"] == 1


def test_unreadable_only_stops_before_dispatch(material_env):
    source, root = material_env
    (source / "job.sql").unlink()
    (source / "old.doc").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1"))
    result = service.catalog_builder(dict(source_dir=str(source), workspace_dir=str(root), load_guidance=False))
    assert result["status"] == "no_readable_materials" and "old.doc" in result["material_warning"]
    assert not (root / "dispatch").exists()


def test_docx_basic_body_remains_locatable_when_full_parser_fails(tmp_path, monkeypatch):
    from plugins.db_kb.processing_evidence import _document_units
    from plugins.db_kb import doc_parser
    def unavailable(*args, **kwargs):
        raise ImportError("native parser unavailable")
    monkeypatch.setattr(doc_parser, "parse_document", unavailable)
    path = tmp_path / "demo.docx"
    with ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>发运口径</w:t></w:r></w:p></w:body></w:document>')
    units, diagnostics = _document_units(path, ".docx")
    assert units[0][:2] == ("发运口径", {"format": "docx", "part": "word/document.xml"})
    assert any(row["code"] == "document_basic_text" for row in diagnostics)


def test_append_pauses_before_mutating_then_requires_fresh_human_approval(asset_root, tmp_path, reg):
    from plugins.db_kb.asset_mutations import asset_content_fingerprint
    from plugins.db_kb.asset_loader import load_knowledge_assets
    source, work = tmp_path / "incoming", tmp_path / "work"
    source.mkdir()
    (source / "note.md").write_text("ops.shipment is the source.", encoding="utf-8")
    (source / "manual.pdf").write_bytes(b"%PDF-corrupt")
    initial = asset_content_fingerprint(load_knowledge_assets(asset_root))
    result = start(reg, asset_root, source, work)
    assert "manual.pdf" in result["material_warning"] and result["plan_id"]
    submit_local(work)
    phase(reg, work, "assemble")
    args = {"workspace_dir": str(work), "action": "publish"}
    paused = service.finalize_catalog({**args, "confirm_publication": True})["result"]
    assert paused["status"] == "pending_user_confirmation"
    audit = read_json(Path(paused["review_path"]))
    assert audit["alarms"] == ["input_documents"]
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == initial
    rejected = service.finalize_catalog(args, confirm_publication=lambda message, version: False)
    assert rejected["result"]["status"] == "pending_user_confirmation"
    approved = service.finalize_catalog(args, confirm_publication=lambda message, version: version == paused["review_version"])
    assert approved["result"]["status"] == "applied"
    assert all(row.get("path") != "manual.pdf" for rows in load_knowledge_assets(asset_root).occurrences.values() for row in rows)


@pytest.mark.parametrize("kind", ["star", "cycle", "shallow"])
def test_extreme_topologies_keep_all_writers_and_bound_divisible_groups(kind):
    from plugins.db_kb.shard_clustering.macro_anchor import bounded_groups
    nodes = [f"n{i}" for i in range(12)]
    forward = {n: set() for n in nodes}
    if kind == "cycle":
        for i, n in enumerate(nodes):
            forward[n].add(nodes[(i+1) % len(nodes)])
    elif kind == "star":
        forward[nodes[0]].update(nodes[1:])
    else:
        for n in nodes[:6]:
            forward[n].update(nodes[6:])
    costs = dict.fromkeys(nodes, 10)
    a, decisions = bounded_groups([nodes], forward, costs, 30)
    assert decisions and all(decision["reason"].strip() for decision in decisions)
    b, _ = bounded_groups([list(reversed(nodes))], forward, costs, 30)
    assert a == b and max(map(len, a)) <= 3
    assert sorted(n for group in a for n in group) == sorted(nodes)


def test_create_candidate_is_reviewed_again_on_every_attempt(material_env, tmp_path, monkeypatch):
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.catalog_builder.quality import publication_review
    source, root = material_env
    (source / "incomplete.pdf").write_bytes(b"%PDF-broken")
    service.prepare_catalog(dict(source_dir=str(source), workspace_dir=str(root), load_guidance=False))
    _submit_offline(root / "dispatch")
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda **kwargs: SemanticClient())
    for action in ("assemble", "synthesize", "apply", "migrate"):
        service.finalize_catalog({"workspace_dir": str(root), "action": action})
    target = tmp_path / "delivery"
    args = {"workspace_dir": str(root), "action": "publish", "catalog_root": str(target)}
    held = service.catalog_finalize(args)
    assert held["status"] == "pending_user_confirmation" and not target.exists()
    audit = read_json(Path(held["review_path"]))
    assert "input_documents" in audit["alarms"]
    candidate = load_knowledge_assets(root / "logical_catalog")
    candidate.texts.clear()
    candidate.nodes.clear()
    candidate.edges.clear()
    candidate.pipeline_subgraphs.clear()
    lost = publication_review(root, candidate)
    assert {"cited_sources", "physical_tables", "evidence_locations"} <= set(lost["alarms"])
    def approve(message, version):
        assert "incomplete.pdf" in message
        return version == Path(held["review_path"]).stem
    released = service.finalize_catalog(args, confirm_publication=approve)
    assert released["result"]["status"] == "packaged" and target.is_dir()


def test_manual_publication_question_is_independent_of_chat_setting(tmp_path):
    from core.session import SessionStore
    store = SessionStore(tmp_path / "host.db")
    try:
        sid = store.create_session("demo")["id"]
        store.register_task("build", sid, "task")
        identity = {"layer": "L1", "tool_call_id": "publish"}
        with pytest.raises(ValueError, match="disabled"):
            store.create_qa_question(sid, "build", identity, "ordinary", 30)
        question = store.create_qa_question(sid, "build", identity, "Review this candidate", 30,
                                            publication_approval=True)
        assert question["kind"] == "publication_approval"
        assert store.finish_qa_question(sid, question["id"], "answered", "暂不发布")
        assert not store.finish_qa_question(sid, question["id"], "answered", "确认发布")
    finally:
        store.close()


def test_missing_api_key_reports_expected_env_var(monkeypatch):
    from core.llm_factory import _build_from_raw

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("COGNITIVE_LLM", "")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        _build_from_raw({"main_llm": {"provider": "deepseek"}}, role="main")
    assert "catalog_split_warning" in service._receipt_summary({"catalog_split_warning": "请拆分 Catalog"})
