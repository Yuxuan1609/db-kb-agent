"""The mounted terminal keeps small replies intact and exposes bulky output through logs."""
import json
from pathlib import Path

import pytest

from core.tools import file_tools, terminal_tool
from core.tools.registry import ToolRegistry


@pytest.mark.parametrize("returncode", [0, 17])
def test_large_terminal_output_survives_the_first_and_later_model_views(tmp_path, monkeypatch, returncode):
    from core.tool_output import truncate_tool_result

    registry = ToolRegistry("terminal-test")
    terminal_tool.register_terminal_tool(registry)
    file_tools.register_read_file(registry)
    monkeypatch.setattr(file_tools, "_root_for_paths", tmp_path)
    stdout = "heading\n" + "表目录\n" * 70_000 + "stdout-end"
    stderr = "error-start\n" + "x" * 22_000 + "stderr-end"
    raw = {"returncode": returncode, "stdout": stdout, "stderr": stderr}
    monkeypatch.setattr(terminal_tool, "run_terminal", lambda *args: raw)
    payload = registry.dispatch("terminal", {"command": "fixture"})
    result = json.loads(payload)
    assert len(payload) < 15_000
    assert result["returncode"] == returncode and result["truncated"]
    assert result["output_chars"] == {"stdout": len(stdout), "stderr": len(stderr)}
    assert result["stdout"].startswith("heading") and result["stdout"].endswith("stdout-end")
    if returncode:
        assert result["error_code"] == "execution_failed" and "stderr-end" in result["error"]
    later = json.loads(truncate_tool_result(payload, {"threshold_tokens": 1}, "terminal"))
    assert later["output_paths"] == result["output_paths"]
    for stream in ("stdout", "stderr"):
        path = Path(result["output_paths"][stream])
        assert path.is_relative_to(tmp_path) and path.read_bytes().decode("utf-8") == raw[stream]
    page = json.loads(registry.dispatch("read_file", {"path": result["output_paths"]["stdout"], "offset": 2, "limit": 1}))
    assert "表目录" in page["content"]


def test_small_terminal_output_and_spill_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(file_tools, "_root_for_paths", tmp_path)
    small = {"stdout": "ok", "stderr": "", "returncode": 0}
    assert terminal_tool._terminal_receipt(small) == small
    (tmp_path / ".cognitive").write_text("occupied")
    failed = terminal_tool._terminal_receipt({**small, "stdout": "a" * 100_000})
    assert failed["returncode"] == 0 and failed["persistence_error"] and failed["output_paths"] == {}
    assert len(failed["stdout"]) < 9000

def test_recent_legacy_terminal_history_has_a_bounded_model_view_and_raw_storage():
    from core.layers.tool_loop import _truncate_aged_tool_results
    from core.task_service import TaskService

    stderr = "diagnostic line\n" * 20_000
    content = json.dumps({"returncode": 1, "error": stderr, "stderr": stderr, "stdout": ""})
    call = {"id": "t", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
    rows = [{"role": "assistant", "content": "", "extra": json.dumps({"tool_calls": [call]}), "task_id": "latest"},
            {"role": "tool", "content": content, "extra": json.dumps({"tool_call_id": "t"}), "task_id": "latest"}]
    for part in (TaskService._build_history_messages(rows), [
        {"role": "assistant", "tool_calls": [call]}, {"role": "tool", "tool_call_id": "t", "content": content}]):
        _truncate_aged_tool_results(part, [], 0, {})
        view = json.loads(part[-1]["content"])
        assert view["returncode"] == 1 and view["context_truncation"]["tool_name"] == "terminal"
        assert len(part[-1]["content"]) < 20_000
    assert rows[-1]["content"] == content
