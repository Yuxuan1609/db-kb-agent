# core/monitor.py
"""Monitor — aggregates trace data sources for frontend display.

Pure query module — does NOT modify any state. All data sourced from:
- SessionStore (session/task metadata)
- per-layer log files (logs/interaction/{ts}/*.log)
- RoundTree.snapshot() (decision tree)
- TaskRunner.status() (running task stats)
"""
from __future__ import annotations
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def snapshot(session_id: str | None = None, chain=None,
             pending_dir: str | None = None) -> dict:
    """Return agent status snapshot as JSON-serializable dict."""
    return {
        "tasks": _task_list(session_id),
        "sessions": _session_summary(),
    }


def task_list(session_id: str, parent_task_id: str | None = None) -> list[dict]:
    """List durable main tasks plus current temporary runner projections."""
    from core.session import get_session_store
    from core.task_runner import get_shared_runner
    return get_session_store().list_tasks(session_id, parent_task_id) + [
        _runner_projection(t) for t in get_shared_runner().list_tasks(
            session_id=session_id, parent_task_id=parent_task_id)]


def task_detail(task_id: str) -> dict | None:
    """Single main-task row or temporary runner projection."""
    from core.session import get_session_store
    from core.task_runner import get_shared_runner
    task = get_shared_runner().check(task_id)
    return _runner_projection(task) if task else get_session_store().get_task(task_id)


def _runner_projection(task):
    from datetime import datetime, timezone
    import json
    return {
        "id": task.task_id,
        "session_id": task.metadata.get("session_id"),
        "type": "async",
        "parent_task_id": task.metadata.get("parent_task_id"),
        "tool_name": task.tool_name,
        "status": task.status,
        "progress": task.progress,
        "result_summary": str(task.result)[:500] if task.result is not None else task.error,
        "created_at": datetime.fromtimestamp(task.created_at, timezone.utc).isoformat(),
        "progress_events_json": json.dumps(task.metadata.get("progress_events", [])),
        "temporary": True,
    }


def log_tail(log_dir: str, layer: str, lines: int = 50) -> str:
    """Read tail of a per-layer log file.

    layer: "l0_5_1" | "executor"
    """
    path = Path(log_dir) / f"{layer}.log"
    if not path.exists():
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            all_lines = f.readlines()
    except OSError:
        logger.exception("Cannot read log file: %s", path)
        return ""
    return "".join(all_lines[-lines:])


def decision_tree(session_id: str | None = None) -> list:
    """RoundTree snapshot for a session. None = current thread context."""
    from core.round_tree import peek_round_history
    history = peek_round_history(session_id)
    return history.snapshot() if history is not None else []


def _task_list(session_id: str | None) -> list[dict]:
    if session_id is None:
        return []
    return task_list(session_id)


def _session_summary() -> dict:
    """Active session count + latest session info."""
    from core.session import get_session_store
    sessions = get_session_store().list_sessions(include_closed=False)
    return {
        "count": len(sessions),
        "latest": sessions[0] if sessions else None,
    }
