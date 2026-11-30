"""Bind source metadata and recover only persistent top tasks/QA at startup."""
from __future__ import annotations


def install_task_tracking(store=None, runner=None) -> None:
    """Bind once without saving or recovering asynchronous executions."""
    if store is None:
        from core.session import get_session_store
        store = get_session_store()
    if runner is None:
        from core.task_runner import get_shared_runner
        runner = get_shared_runner()

    if runner._tracking_store is store:
        return
    store.mark_interrupted_on_startup()
    runner.bind_store(store)
