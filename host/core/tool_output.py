"""Model-facing history previews; original tool results remain unchanged in storage."""
from __future__ import annotations

import json

_KIND = "tool_result_history_omission"
_METADATA = {
    "path", "url", "status", "success", "error", "error_code", "returncode",
    "offset", "limit", "next_offset", "total_lines", "returned_lines", "start_line",
    "end_line", "count", "truncated", "byte_limit_reached", "line_number", "is_match",
    "task_id", "tool_name", "agent_id", "finish_reason", "notice", "persistence_error",
    "line_truncated", "text_truncated", "output_paths", "output_chars",
    "session_id", "head_id", "head_name", "parent_task_id", "tool_call_id",
}


def _encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _preview(value, head: int, tail: int):
    """Keep JSON containers and small metadata while shortening bulky values."""
    if len(_encoded(value)) <= head + tail:
        return value
    if isinstance(value, str):
        if len(value) <= head + tail:
            return value
        return (value[:head] + f"\n[上下文已省略 {len(value) - head - tail} 字符]\n"
                + (value[-tail:] if tail else ""))
    if isinstance(value, dict):
        bodies = [key for key in value if key not in _METADATA]
        if not bodies:
            return value
        return {key: item if key in _METADATA else
                _preview(item, head // len(bodies), tail // len(bodies))
                for key, item in value.items()}
    if isinstance(value, list):
        if len(value) == 1:
            return [_preview(value[0], head, tail)]
        kept = {}
        for indices, budget, from_head in ((range(len(value)), head, True),
                                          (range(len(value) - 1, -1, -1), tail, False)):
            for index in indices:
                if index in kept or budget <= 0:
                    break
                size = len(_encoded(value[index])) + 2
                if size <= budget:
                    kept[index] = value[index]
                    budget -= size
                else:
                    kept[index] = _preview(value[index], budget if from_head else 0,
                                           0 if from_head else budget)
                    break
        return [kept[index] for index in sorted(kept)]
    return value


def _recovery_hint(tool_name: str) -> str:
    if tool_name == "read_file":
        return ("仅需缺失内容时，用更小 limit 和对应行 offset 读取缺失范围；"
                "next_offset 仍是原返回的下一页起点，不是本次省略部分的起点。")
    if tool_name == "grep":
        return "缩小 path/include/pattern 范围，或按已有匹配路径和行号用 read_file 定位读取。"
    if tool_name == "web_fetch":
        return ("用对应字符 offset 获取所需片段；next_offset 仍是原分页起点。"
                "若 byte_limit_reached=true，下载上限外的内容不能靠重复原请求找回。")
    if tool_name in {"terminal", "write_file", "edit"}:
        return ("先核对保留的状态、returncode 和 error；需要更多证据时只读检查目标文件或已保存日志。"
                "不要为了找回省略输出重跑可能有副作用的原命令或写入。")
    if tool_name in {"collect_tasks", "check_task", "custom_subagent"}:
        return ("按具体 task_id/agent_id 定位已有结果；仅需某部分时缩小查询范围，"
                "不要为了找回省略内容重新启动已执行的子代理。")
    return "仅在确实需要缺失信息时定位读取该部分，避免原参数重复调用，尤其不要重复有副作用的操作。"


def truncate_tool_result(content: str, cfg: dict, tool_name: str = "") -> str:
    """Return an idempotent JSON history preview, preserving status and paging metadata."""
    from core.llm_client import estimate_tokens

    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        value = content
    if (isinstance(value, dict) and isinstance(value.get("context_truncation"), dict)
            and value["context_truncation"].get("kind") == _KIND):
        return content
    estimated = estimate_tokens(content)
    if estimated <= int(cfg.get("threshold_tokens", 2000)):
        return content
    head = max(0, int(cfg.get("head_tokens", 1000))) * 3
    tail = max(0, int(cfg.get("tail_tokens", 800))) * 3
    preview = _preview(value, head, tail)
    if tool_name == "terminal" and isinstance(preview, dict) and isinstance(preview.get("error"), str):
        # Older nonzero exits can duplicate all of stderr in the error field.
        preview = {**preview, "error": _preview(preview["error"], head, tail)}
    if preview == value:
        return content
    notice = {
        "kind": _KIND,
        "notice": ("【历史工具结果已截断】这里只省略了已返回结果的部分历史内容，"
                   "不表示工具新近执行失败，也不表示原结果只有这些。"
                   "保留片段不连续，不能当作完整内容。相同参数通常只会得到相同结果。"
                   + _recovery_hint(tool_name)),
        "tool_name": tool_name,
        "original_estimated_tokens": estimated,
    }
    if isinstance(preview, dict) and "context_truncation" not in preview:
        return _encoded({"context_truncation": notice, **preview})
    return _encoded({"context_truncation": notice, "result": preview})
