"""Generic async task management tools: check_task, collect_tasks."""
from __future__ import annotations
import json


def register_async_tools(registry):
    registry.register("check_task", {
        "type": "function",
        "function": {
            "name": "check_task",
            "description": "Immediately inspect an async task in the current session. Returns {task: {...}} with target status/error and a short result_summary, not the complete result. Use collect_tasks with task_ids for completed results; do not repeat check_task expecting more result text. Does not wait for completion or create a background query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "要查询的异步任务 ID"},
                },
                "required": ["task_id"],
            },
        },
    }, _check_task_handler, toolset="core", sync=True, execution="main")

    registry.register("collect_tasks", {
        "type": "function",
        "function": {
            "name": "collect_tasks",
            "description": "Omit task_ids to discover current-session task summaries. Provide IDs to read completed final results, without internal execution steps or progress events. Custom subagents return their final content and available agent_id/finish_reason; ordinary tools retain their business results. Nonblocking and repeatable across heads/parent tasks; reading a result does not restart its task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of task IDs to collect",
                    },
                },
                "required": [],
            },
        },
    }, _collect_tasks_handler, toolset="core", sync=True, execution="main")


def _public_task_result(tool_name: str, result):
    """Project only custom-subagent final results; never strip ordinary tool data."""
    if tool_name != "custom_subagent":
        return result
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except ValueError:
            return result
        return json.dumps(_public_task_result(tool_name, parsed), ensure_ascii=False)
    if not isinstance(result, dict):
        return result
    if "success" in result and "data" in result:
        return {**result, "data": _public_task_result(tool_name, result["data"])}
    return {key: result[key] for key in ("content", "agent_id", "finish_reason", "turns", "role", "error",
                                       "error_code", "argument", "fallback") if key in result}


def _task_summary(result):
    """Build the existing 300-character summary, explicitly identifying a preview."""
    if result is None:
        return None, False
    if isinstance(result, dict) and "success" in result and "data" in result:
        result = result["data"]
    if isinstance(result, dict) and "content" in result:
        text = str(result["content"])
    else:
        text = json.dumps(result, ensure_ascii=False)
    return text[:300], len(text) > 300


def _collected_task(task: dict, *, summary: bool = False) -> dict:
    """Build a model-facing task view without mutating runner diagnostics/history."""
    view = {key: task.get(key) for key in ("task_id", "tool_name", "status", "error", "persistence_error")}
    metadata = task.get("metadata") or {}
    view["metadata"] = {key: metadata[key] for key in (
        "session_id", "head_id", "head_name", "parent_task_id", "layer", "agent", "tool_call_id") if key in metadata}
    result = _public_task_result(task["tool_name"], task.get("result"))
    if summary:
        text, truncated = _task_summary(result)
        view.update(progress=task.get("progress", 0), result_summary=text,
                    result_summary_truncated=truncated)
        if truncated:
            view = {"notice": "【仅为任务结果摘要】用 collect_tasks(task_ids=[本任务ID])领取最终结果；"
                              "重复不带ID的列表查询不会返回更多正文，不要重新启动已执行任务。", **view}
    else:
        view["result"] = result
    return view


def _check_task_handler(args: dict | None = None, **kwargs) -> str:
    task_id = (args or {}).get("task_id", "")
    if not task_id:
        return json.dumps({"error": "task_id required"})
    from core.task_runner import get_shared_runner
    task = get_shared_runner().check(task_id)
    from core.session import get_task_context, get_session_store
    sid = get_task_context()[0]
    if (task is None or not sid or task.metadata.get("session_id") != sid
            or task.metadata.get("source_session_deleted")
            or get_session_store().get_session(sid) is None):
        return json.dumps({"error": f"Task not found: {task_id}"})
    result_summary, truncated = _task_summary(_public_task_result(task.tool_name, task.result))
    return json.dumps({"task": {
        **({"notice": "【仅为结果摘要】用 collect_tasks(task_ids=[本任务ID])领取最终结果，"
                       "重复 check_task 不会返回更多正文。"} if truncated else {}),
        "task_id": task.task_id,
        "tool_name": task.tool_name,
        "status": task.status,
        "progress": task.progress,
        "result_summary": result_summary,
        "result_summary_truncated": truncated,
        "metadata": task.metadata,
        "error": task.error,
        "persistence_error": task.persistence_error,
    }})


def _collect_tasks_handler(args: dict | None = None, **kwargs) -> str:
    args = args or {}
    from core.task_runner import get_shared_runner
    from core.task_runner import ACTIVE
    from core.session import get_task_context, get_session_store
    sid = get_task_context()[0]
    if not sid or get_session_store().get_session(sid) is None:
        return json.dumps({"tasks": [], "results": [], "pending": []})
    runner = get_shared_runner()
    visible = {t.task_id: t for t in runner.list_tasks(session_id=sid)}
    ids = args.get("task_ids")
    if ids is None:
        summaries = [_collected_task(vars(t), summary=True) for t in visible.values()]
        return json.dumps({"tasks": summaries, "results": [],
                           "pending": [tid for tid, t in visible.items() if t.status in ACTIVE]}, ensure_ascii=False)
    selected = [tid for tid in ids if tid in visible]
    return json.dumps({"results": [_collected_task(task) for task in runner.collect(selected)],
                       "pending": [tid for tid in selected if visible[tid].status in ACTIVE],
                       "unavailable": [tid for tid in ids if tid not in visible]}, ensure_ascii=False)
