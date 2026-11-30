"""Checkpoint primitives — suspend signal, pause flags, step keys.

Imported by tool handlers, layer base and LLM client wrappers. Execution
configuration is resolved lazily inside make_step_key to avoid import cycles.
"""
from __future__ import annotations
import hashlib
import threading
import time
from contextlib import contextmanager

_execution = threading.local()


@contextmanager
def execution_scope(timeout=None, cancel_check=None, detached=False, abort_event=None):
    """Thread-local deadlines and cancel checks; detached work ignores its parent flags."""
    previous = getattr(_execution, "scope", None)
    deadline = time.monotonic() + timeout if timeout is not None else None
    if previous and previous[0] is not None:
        deadline = min(deadline, previous[0]) if deadline is not None else previous[0]
    _execution.scope = (deadline, cancel_check or (previous[1] if previous else None),
                        detached or bool(previous and previous[2]),
                        abort_event if abort_event is not None else
                        (previous[3] if previous and not detached else None))
    try:
        yield
    finally:
        _execution.scope = previous


class SuspendSignal(Exception):
    """Raised at step boundaries when a pause has been requested for the task.

    Must propagate all the way to the task boundary (task_service) —
    tool dispatch / capability wrappers must re-raise, never swallow.
    """


class CancelSignal(SuspendSignal):
    """Permanent cancellation; propagates through the same control boundaries."""


class AbortSignal(SuspendSignal):
    """Stop waiting for synchronous calls and follow the normal pause path."""


def make_step_key(tool_name: str, query_text: str, role: str = "") -> str:
    """Deterministic sub-query key, including the frozen execution configuration."""
    from core.execution_context import current_execution, current_decision_cycle
    scope = current_execution()
    suffix = f"\x00{scope.digest}" if scope is not None else ""
    cycle = current_decision_cycle()
    if cycle is not None and cycle.node_mode:
        # A node task spans many decisions. Identical wording after an action
        # must not return a downstream answer for the old visible state, while
        # resuming the same decision still reuses its checkpoint.
        suffix += f"\x00{cycle.id}\x00{len(cycle.snapshot().get('actions', []))}"
    return hashlib.sha1(
        f"{tool_name}\x00{query_text}\x00{role}{suffix}".encode("utf-8")).hexdigest()


class PauseController:
    """In-memory per-task pause flags."""

    def __init__(self):
        self._flags: set[str] = set()
        self._cancelled: set[str] = set()
        self._abort_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def set(self, task_id: str) -> None:
        with self._lock:
            self._flags.add(task_id)

    def check(self, task_id: str | None) -> None:
        """Raise SuspendSignal if pause requested for task_id. No-op for None."""
        scope = getattr(_execution, "scope", None)
        if scope:
            deadline, check, detached, _ = scope
            if check:
                check()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("tool execution timeout")
            if detached:
                return
        if not task_id:
            return
        with self._lock:
            if task_id in self._cancelled:
                raise CancelSignal(f"task {task_id}: cancelled")
            event = (scope[3] if scope and scope[3] is not None else
                     self._abort_events.get(task_id))
            if event is not None and event.is_set():
                raise AbortSignal(f"task {task_id}: wait aborted")
            flagged = task_id in self._flags
        if flagged:
            raise SuspendSignal(f"task {task_id}: pause requested")

    def clear(self, task_id: str) -> None:
        with self._lock:
            self._flags.discard(task_id)
            self._cancelled.discard(task_id)
            # Workers retain their captured Event after the top task has paused.
            self._abort_events.pop(task_id, None)

    def abort_event(self, task_id: str | None) -> threading.Event | None:
        """Capture a task's abort latch; detached work ignores parent aborts."""
        scope = getattr(_execution, "scope", None)
        if scope:
            if scope[2]:
                return None
            if scope[3] is not None:
                return scope[3]
        if not task_id:
            return None
        with self._lock:
            return self._abort_events.setdefault(task_id, threading.Event())

    def abort(self, task_id: str) -> None:
        """Request pause plus immediate abandonment of synchronous waits."""
        with self._lock:
            self._flags.add(task_id)
            self._abort_events.setdefault(task_id, threading.Event()).set()

    def cancel(self, task_id: str) -> None:
        """Request permanent cancellation, taking precedence over pause."""
        with self._lock:
            self._cancelled.add(task_id)

    def is_set(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._flags


pause_controller = PauseController()
