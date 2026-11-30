"""Per-task token usage statistics — recorded by LayerAgent._call_llm.

只保留当前 prompt 情况：最近一次 LLM 调用的 prompt/completion tokens +
历史单次最大输入（max_input，对照 context_limit 用）。不做累计/分层聚合。

Usage numbers come from API responses when available, otherwise from
llm_client's generic estimation (see llm_client.estimate_tokens).
"""
from __future__ import annotations

import threading

_lock = threading.Lock()
_usage: dict[str, dict] = {}


def _new_entry() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "max_input": 0, "total_prompt_tokens": 0, "total_completion_tokens": 0, "calls": 0}


def record_usage(task_id: str | None,
                 prompt_tokens: int, completion_tokens: int,
                 session_id: str | None = None) -> None:
    """Record one LLM call's usage under task_id (None → "global").

    覆盖式：只保留最近一次调用；max_input 取历史峰值。
    """
    # 防御：统计是非关键路径，容忍非 int（如测试 mock）按 0 记
    if not isinstance(prompt_tokens, int):
        prompt_tokens = 0
    if not isinstance(completion_tokens, int):
        completion_tokens = 0
    key = task_id or "global"
    from contextlib import nullcontext
    from core.session import get_session_store, get_call_context
    from core import event_bus
    store = get_session_store() if session_id else None
    # TaskService marks Web execution in call_scope; detached calls inherit it.
    # Lock order matches deletion: session -> events -> usage. Holding the event
    # lock through the write prevents a late background result reviving eviction.
    web_task = bool(task_id and get_call_context().get("web_qa"))
    with (store._write_lock if store else nullcontext()):
        if store and store.get_session(session_id) is None:
            return
        with (event_bus._cond if web_task else nullcontext()):
            if web_task:
                event_bus._prune_locked()
                if task_id not in event_bus._queues:
                    return
            with _lock:
                entry = _usage.setdefault(key, _new_entry())
                entry["prompt_tokens"] = prompt_tokens
                entry["completion_tokens"] = completion_tokens
                entry["max_input"] = max(entry["max_input"], prompt_tokens)
                entry["total_prompt_tokens"] = entry.get("total_prompt_tokens", 0) + prompt_tokens
                entry["total_completion_tokens"] = entry.get("total_completion_tokens", 0) + completion_tokens
                entry["calls"] = entry.get("calls", 0) + 1
                snapshot = dict(entry)
            if web_task:
                q = event_bus._queues.get(task_id)
                if q is not None and not q["closed"]:
                    import time
                    from core.execution_context import current_layer
                    q["seq"] += 1
                    q["events"].append({
                        "seq": q["seq"],
                        "type": "usage",
                        "data": {**snapshot, "layer": current_layer() or "l1"},
                        "ts": time.time(),
                    })
                    event_bus._cond.notify_all()


def get_usage(task_id: str | None) -> dict:
    """Return a copy of the usage entry for task_id (None → "global")."""
    key = task_id or "global"
    with _lock:
        return dict(_usage.get(key) or _new_entry())


def reset_usage() -> None:
    """Clear all usage data (test support)."""
    with _lock:
        _usage.clear()


def discard_usage(task_id: str) -> None:
    """Release one task's transient statistics when its replay/session expires."""
    with _lock:
        _usage.pop(task_id, None)


def has_usage(task_id: str | None) -> bool:
    """Whether real or estimated usage was recorded (missing is not measured zero)."""
    with _lock:
        return (task_id or "global") in _usage
