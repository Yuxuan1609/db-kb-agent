"""Session-scoped Web questions; ordinary chat is never consumed as an answer."""
from __future__ import annotations

import time

from core.checkpoint import CancelSignal, SuspendSignal, pause_controller
from core.session import get_call_context, get_session_store, get_task_context


def settings() -> dict:
    """Return enabled QA settings only inside a Web task's call scope."""
    sid, _ = get_task_context()
    if not sid or not get_call_context().get("web_qa"):
        return {"enabled": False, "timeout": 300}
    try:
        return get_session_store().get_qa_config(sid)
    except KeyError:
        return {"enabled": False, "timeout": 300}


def enabled() -> bool:
    return settings()["enabled"]


def ask(question: str, timeout: float | None = None, *, publication_approval: bool = False) -> dict:
    """Persist a question, wait cooperatively, and return only its own answer."""
    from core.task_runner import validate_timeout
    if not (get_call_context().get("web_qa") if publication_approval else enabled()):
        return {"error": "Web ask_user is disabled for this session"}
    sid, task_id = get_task_context()
    identity = get_call_context()
    if not task_id or not identity.get("tool_call_id") or not identity.get("layer"):
        return {"error": "ask_user requires a Web task and tool-call identity"}
    cap = validate_timeout(settings()["timeout"] if timeout is None else timeout)
    store = get_session_store()
    pause_controller.check(task_id)
    row = store.create_qa_question(sid, task_id, identity, question, cap, publication_approval=publication_approval)
    question_id = row["id"]
    deadline = time.monotonic() + cap
    try:
        while True:
            pause_controller.check(task_id)
            row = store.get_qa_question(sid, question_id)
            if row is None:
                return {"error": "QA session/question deleted", "question_id": question_id}
            if row["status"] != "pending":
                if row["status"] == "answered":
                    return {"response": row["answer"], "question_id": question_id}
                return {"error": f"QA {row['status']}", "question_id": question_id}
            if time.monotonic() >= deadline:
                store.finish_qa_question(sid, question_id, "timed_out")
                continue
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    except CancelSignal:
        store.finish_qa_question(sid, question_id, "cancelled")
        raise
    except SuspendSignal:
        store.finish_qa_question(sid, question_id, "paused")
        raise
    except TimeoutError:
        store.finish_qa_question(sid, question_id, "timed_out")
        raise
    except BaseException:
        store.finish_qa_question(sid, question_id, "interrupted")
        raise
