"""Durable tool diagnostics and model-call summaries; never executable job state."""
from __future__ import annotations
import json
import logging
import time
import uuid

logger = logging.getLogger(__name__)


def encode_payload(value) -> str:
    if hasattr(value, "success") and hasattr(value, "data"):
        value = value.data if value.success else {"error": value.error, "data": value.data}
    return json.dumps(value, ensure_ascii=False, default=str)


def _save(record, *, model=False):
    try:
        from core.session import get_session_store
        if model:
            get_session_store().save_llm_record(record)
        else:
            get_session_store().save_call_record(record)
    except Exception:
        logger.exception("diagnostic save failed for %s", record["id"])


def _emit(event, record_id):
    from core.session import report_tool_progress
    from core.checkpoint import SuspendSignal
    try:
        report_tool_progress(event)
    except SuspendSignal:
        raise
    except Exception:
        logger.exception("tool diagnostic event failed for %s", record_id)


def execute_recorded(name, arguments, fn, *, tool_call_id=None, layer=None,
                     agent=None, identity=None):
    """Execute once, return the original value, and record args/result/error."""
    from core.session import get_call_context, get_task_context, call_scope
    from core.task_runner import result_error
    context = get_call_context()
    metadata = {k: v for k, v in {**context, **(identity or {})}.items()
                if k != "before_l1_request"}
    if context.get("background_task_id"):
        metadata["background_task_id"] = context["background_task_id"]
    sid, parent = get_task_context()
    record_id = (identity or {}).get("record_id") or uuid.uuid4().hex
    metadata.update({"record_id": record_id, "parent_record_id": (identity or {}).get(
        "parent_record_id", context.get("record_id")),
        "session_id": sid, "parent_task_id": parent, "name": name,
        "tool_call_id": tool_call_id or metadata.get("tool_call_id") or record_id})
    if layer:
        metadata["layer"] = layer
    if agent:
        metadata["agent"] = agent
    record = {**{k: metadata.get(k) for k in (
        "session_id", "head_id", "head_name", "parent_task_id", "layer", "agent",
        "tool_call_id", "parent_record_id", "background_task_id", "message_id", "stream_turn_id")},
        "id": record_id, "name": name, "status": "running", "started_at": time.time(),
        "finished_at": None, "arguments_json": encode_payload(arguments),
        "result_json": None, "error": ""}
    started = time.monotonic()
    _save(record)
    with call_scope(metadata):
        try:
            _emit({"phase": "start", "status": "running"}, record_id)
            result = fn()
            record["result_json"] = encode_payload(result)
            from core.checkpoint import pause_controller
            from core.execution_context import current_decision_cycle
            cycle = current_decision_cycle()
            if not (cycle and cycle.closed):
                pause_controller.check(parent)
            inspected = result
            if isinstance(result, str):
                try:
                    inspected = json.loads(result)
                except ValueError:
                    pass
            record["error"] = result_error(inspected)
            record["status"] = "error" if record["error"] else "done"
            return result
        except BaseException as exc:
            from core.checkpoint import CancelSignal, SuspendSignal
            record["error"] = str(exc)
            record["status"] = "cancelled" if isinstance(exc, CancelSignal) else (
                "paused" if isinstance(exc, SuspendSignal) else "error")
            raise
        finally:
            record["finished_at"] = time.time()
            record["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
            _save(record)
            _emit({"phase": "end", "status": record["status"]}, record_id)


def list_call_records(session_id=None, task_id=None, background_task_id=None,
                      offset=0, limit=100, *, task_ids=None):
    """Read and paginate durable sync/async tool summaries without payloads."""
    from core.session import get_session_store
    return get_session_store().page_call_records(session_id, task_id, background_task_id,
                                                 offset=offset, limit=limit, task_ids=task_ids)


def get_call_record(record_id):
    """Read one durable full record, including calls whose async owner has expired."""
    from core.session import get_session_store
    return get_session_store().get_call_record(record_id)


def execute_llm_recorded(model, fn):
    """Record one scoped logical LLM call, including retry time but no bodies/secrets."""
    from core.session import get_task_context, get_call_context
    from core.execution_context import current_layer
    from core.checkpoint import CancelSignal, SuspendSignal
    sid, task_id = get_task_context()
    # Standalone SDK consumers without an Agent task do not initialize a store.
    if not sid and not task_id:
        return fn()
    context = get_call_context()
    record = {"id": uuid.uuid4().hex, "model": model, "session_id": sid,
              "parent_task_id": task_id, "layer": current_layer() or context.get("layer"),
              "agent": context.get("agent"), "head_id": context.get("head_id"),
              "parent_record_id": context.get("record_id"),
              "background_task_id": context.get("background_task_id"),
              "status": "running", "started_at": time.time(), "finished_at": None,
              "duration_ms": None, "prompt_tokens": None, "completion_tokens": None,
              "usage_source": "unavailable", "error": ""}
    started = time.monotonic()
    _save(record, model=True)
    try:
        result = fn()
        record.update(status="done", prompt_tokens=result.prompt_tokens,
                      completion_tokens=result.completion_tokens, usage_source=result.usage_source)
        return result
    except BaseException as exc:
        record.update(status="cancelled" if isinstance(exc, CancelSignal) else (
            "paused" if isinstance(exc, SuspendSignal) else "error"), error=str(exc))
        raise
    finally:
        record.update(finished_at=time.time(), duration_ms=round((time.monotonic() - started) * 1000, 3))
        _save(record, model=True)
