"""Host-controlled material tools: no live models and no private scheduler."""
import hashlib
import json
from pathlib import Path

import pytest

from plugins.catalog_builder import mount_tools, service


@pytest.fixture
def material_env(tmp_path, monkeypatch):
    import core.config_loader as config
    role = {"provider": "custom", "model": "deepseek-v4.1-flash", "api_key": "offline",
            "base_url": "https://ark.cn-beijing.volces.com/api/coding/v3", "thinking": True,
            "thinking_effort": "low", "subagent_max_turns": 200, "request_timeout_seconds": 180,
            "llm_retry": {"attempts": 6, "base_delay": 10, "max_delay": 60}}
    monkeypatch.setattr(config, "_config", {"catalog_generation_llm": role, "main_llm": dict(role),
        "runtime": {"task_runner_workers": 16}, "llm_assignment": {"custom_subagent": "main"}})
    monkeypatch.setattr(service, "get_paths", lambda: {"data_dir": tmp_path / "data"})
    source = tmp_path / "source"
    source.mkdir()
    (source / "job.sql").write_text("CREATE TABLE ops.a (id INT);\nCREATE TABLE ops.b (id INT);\n"
                                   "INSERT INTO ops.b SELECT id FROM ops.a;\n", encoding="utf-8")
    return source, tmp_path / "work"


def test_raw_preprocessing_and_task_pack_do_not_launch_models_or_agents(material_env, monkeypatch):
    source, work = material_env
    from core.tools.sub_registry import SubAgent
    forbidden = lambda *a, **k: pytest.fail("Pre-shard must not construct a model or run an agent")
    monkeypatch.setattr("core.llm_factory.build_llm_client", forbidden)
    monkeypatch.setattr(SubAgent, "run", forbidden)
    before = hashlib.sha256((source / "job.sql").read_bytes()).hexdigest()
    result = service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False})
    assert result["status"] == "prepared" and result["core_shards"]
    assert (work / "dispatch/MASTER_TASK.md").is_file()
    assert all(Path(p).is_file() for p in result["prompt_files"].values())
    from plugins.db_kb.shard_task_pack import FrozenTasks
    frozen = FrozenTasks(work / "prepare")
    assert "document_manifest" in frozen.index and frozen.assets.pipeline_subgraphs
    assert frozen.assets.metadata["title"] == f"{source.name} 知识库"
    assert result["catalog_title"] == frozen.assets.metadata["title"]
    assert before == hashlib.sha256((source / "job.sql").read_bytes()).hexdigest()
    assert not (work / "assembled").exists()
    with pytest.raises(FileExistsError, match="inspect"):
        service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work)})


def test_two_waves_are_recommended_without_a_hidden_dispatcher(material_env, monkeypatch):
    source, work = material_env
    import plugins.db_kb.shard_task_pack as packs
    original = packs.make_pack
    def pack_with_25_slots(*args, **kwargs):
        result = original(*args, **kwargs)
        manifest_path = Path(result["pack"]) / "manifest.json"
        manifest = service._read(manifest_path)
        template = next(iter(manifest["tasks"].values()))
        manifest["tasks"] = {f"shard_{i:02}": template for i in range(25)}
        service._write(manifest_path, manifest)
        return {**result, "tasks": 25}
    monkeypatch.setattr(packs, "make_pack", pack_with_25_slots)
    # Exercise the original batch/prompt writer with synthetic task slots;
    # frozen-plan validity is covered separately by the real preparation test.
    monkeypatch.setattr(packs, "refresh_master_brief", lambda pack, batch_size:
        packs.write_master_brief(pack, service._read(Path(pack) / "manifest.json"),
                                 final_pack=pack, batch_size=batch_size))
    result = service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False})
    assert result["recommended_parallelism"] == 13 and result["capacity_sufficient"]
    assert [len(b["shard_ids"]) for b in result["recommended_batches"]] == [13, 12]


def test_only_two_phase_tools_are_dual_mounted_and_invalid_calls_have_no_side_effect(material_env):
    from core.tools.registry import ToolRegistry, resolve_execution
    main, sub = ToolRegistry("catalog-v2-main"), ToolRegistry("catalog-v2-sub")
    assert set(mount_tools(main, sub)) == {"catalog_builder", "catalog_finalize"}
    for registry in (main, sub):
        assert not {"catalog_build", "catalog_build_status", "catalog_build_cancel"} & set(registry._entries)
    assert resolve_execution(main.base_entry("catalog_builder"), {}) == "batch"
    assert resolve_execution(main.base_entry("catalog_builder"), {"sync": False}) == "async"
    error = json.loads(main.dispatch("catalog_builder", {"source_dir": 1}))
    assert error["error_code"] == "invalid_argument"
    assert not material_env[1].exists()


def test_profile_is_frozen_and_unknown_generation_role_does_not_silently_fallback(material_env, monkeypatch):
    source, work = material_env
    alignment = work.parent / "alignment.json"
    alignment.write_text(json.dumps({"version": "schema-alignment-1", "groups": []}), encoding="utf-8")
    profile = work.parent / "profile.json"
    profile.write_text(json.dumps({"format": "catalog-preparation-profile/1",
        "preparation": {"schema_alignment": alignment.name}}), encoding="utf-8")
    service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work),
                             "preparation_profile": str(profile), "load_guidance": False})
    alignment.write_text("{}", encoding="utf-8")
    frozen = service._read(work / "inputs.json")
    assert frozen["preparation_options"]["schema_alignment"]["version"] == "schema-alignment-1"
    from plugins.catalog_builder.settings import generation_role
    with pytest.raises(ValueError, match="not configured"):
        generation_role("unknown")


def test_guidance_uses_existing_session_snippet_loader_and_preserves_user_edits(material_env, monkeypatch):
    from core.session import SessionStore
    import core.session as sessions
    from core.prompt_snippets import get_session_snippets, clear_session
    from core.layers.l0_5_1.manager import _read_enabled_snippets
    home = material_env[1].parent / "home"
    store = SessionStore(home.parent / "sessions.db")
    session = store.create_session("workflow", home_directory=str(home))
    monkeypatch.setattr(sessions, "_store", store)
    monkeypatch.setattr(sessions, "get_task_context", lambda: (session["id"], None))
    try:
        result = service._guidance(True)
        assert result["enabled"] and get_session_snippets(session["id"])[result["name"]]["enabled"]
        assert "custom_subagent" in _read_enabled_snippets(session["id"], "system")
        Path(result["path"]).write_text("User's workflow guidance", encoding="utf-8")
        service._guidance(True)
        assert _read_enabled_snippets(session["id"], "system") == "User's workflow guidance"
    finally:
        clear_session(session["id"])


def test_host_generation_role_selects_provider_without_output_caps(material_env):
    from core.llm_factory import build_llm_client
    from plugins.catalog_builder.settings import model_profile
    client = build_llm_client(role="catalog_generation")
    params = client.build_request_params([{"role": "user", "content": "offline"}])
    assert params["model"] == "deepseek-v4.1-flash" and params["reasoning_effort"] == "low"
    assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"} & params.keys()
    assert client._retry_attempts == 6 and client._client.timeout.read == 180
    assert "api_key" not in json.dumps(model_profile())


def test_macro_pipeline_requirement_is_reported_without_algorithm_fallback(material_env):
    source, work = material_env
    (source / "job.sql").write_text("CREATE TABLE ops.a (id INT);", encoding="utf-8")
    with pytest.raises(ValueError, match="requires a frozen macro graph projection"):
        service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "load_guidance": False})
    assert not (work / "dispatch").exists()


@pytest.mark.parametrize("title", ["", "  ", None, 42])
def test_invalid_display_title_is_rejected_before_creating_workspace(material_env, title):
    source, work = material_env
    with pytest.raises(ValueError, match="catalog_title"):
        service.prepare_catalog({"source_dir": str(source), "workspace_dir": str(work), "catalog_title": title})
    assert not work.exists()
