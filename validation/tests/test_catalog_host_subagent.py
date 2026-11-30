"""Standard host subagent role/limits and report return path, without API calls."""
import json

import pytest

from test_catalog_builder import material_env


@pytest.mark.parametrize("explicit_turns,expected", [(None, 200), (37, 37)])
def test_standard_custom_subagent_uses_named_role_and_returns_complete_known_issue_report(
        material_env, monkeypatch, explicit_turns, expected):
    import core.tools.custom_subagent as host
    calls = []
    report = "Report start. " + "Evidence detail. " * 80 + "KNOWN ERROR: source business rule needs review."
    class Agent:
        def __init__(self, name, client):
            assert name == "custom"
        def run(self, *args, **kwargs):
            calls.append(kwargs)
            return {"content": report, "tool_results": [], "turns": 7, "finish_reason": "max_turns"}
    roles = []
    monkeypatch.setattr("core.tools.sub_registry.SubAgent", Agent)
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda **kwargs: roles.append(kwargs["role"]) or object())
    args = {"query": "Process the assigned shard", "role": "catalog_generation"}
    if explicit_turns is not None:
        args["max_turns"] = explicit_turns
    result = json.loads(host._custom_subagent_handler(args))
    assert calls[0]["max_turns"] == expected and roles == ["catalog_generation"]
    from core.tools.async_tools import _public_task_result
    collected = _public_task_result("custom_subagent", result)
    assert collected["content"] == report and collected["finish_reason"] == "max_turns"
    assert collected["role"] == "catalog_generation" and collected["turns"] == 7


def test_tool_timeouts_and_host_capacity_match_two_wave_plan():
    from core.config_loader import read_config_file
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    tools = read_config_file(root / "config/tools.yaml")["tools"]
    assert all(tools[name]["timeout"] == 2400 for name in ("custom_subagent", "catalog_builder", "catalog_finalize"))
    assert not {"catalog_build", "catalog_build_status", "catalog_build_cancel"} & set(tools)
    assert read_config_file(root / "config.yaml")["runtime"]["task_runner_workers"] >= 13
