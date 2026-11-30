"""Unified thread execution with temporary async results and cooperative cancellation."""
from __future__ import annotations
import copy
import json
import logging
import math
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)
ACTIVE = {"queued", "running", "cancelling"}
TERMINAL = {"done", "error", "cancelled", "timed_out", "interrupted"}


@dataclass
class TaskState:
    task_id: str
    tool_name: str
    status: str
    created_at: float = field(default_factory=time.time)
    result: Any = None
    error: str = ""
    progress: float = 0.0
    metadata: dict = field(default_factory=dict)
    cancelled: bool = False
    started_at: float | None = None
    finished_at: float | None = None
    timeout: float | None = None
    deadline: float | None = None
    cancel_reason: str = ""
    persistence_error: str = ""


def _jsonable_result(result):
    if hasattr(result, "success") and hasattr(result, "data"):
        result = {"success": bool(result.success), "data": result.data,
                  "error": getattr(result, "error", "") or ""}
    return json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False))


def result_error(result) -> str:
    """Recognize tool error envelopes, including CapabilityResult.data."""
    if hasattr(result, "success"):
        return str(result.error or "tool failed") if not result.success else result_error(result.data)
    if isinstance(result, dict):
        if result.get("error"):
            return str(result["error"])
        if result.get("success") is False:
            return "tool failed"
        if result.get("status") == "error":
            return str(result.get("reason") or "tool failed")
        if result.get("returncode", 0) != 0:
            return str(result.get("stderr") or f"process exited with code {result['returncode']}")
    return ""


def validate_timeout(timeout):
    if timeout is None:
        return None
    value = float(timeout)
    if isinstance(timeout, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a positive finite number")
    return value


class TaskRunner:
    def __init__(self, max_workers: int | None = None, *, retention_seconds=None,
                 cleanup_interval=None):
        from core.config_loader import get_section
        retention = get_section("runtime", "async_retention", default={}) or {}
        if max_workers is None:
            from core.config_loader import get_section
            max_workers = get_section('runtime', default={}).get('task_runner_workers', 8)
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, TaskState] = {}
        self._futures = {}
        self._finish_callbacks = {}
        self._execution_scopes = {}  # callable references never enter TaskState/JSON
        self._stats: dict[str, dict] = {}
        self._subscribers = []
        self._tracking_store = None
        self.retention_seconds = validate_timeout(retention_seconds if retention_seconds is not None
                                                  else retention.get("seconds", 86400))
        self.cleanup_interval = validate_timeout(cleanup_interval if cleanup_interval is not None
                                                 else retention.get("check_interval", 300))
        self._cleanup_stop = threading.Event()
        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True,
                                                name="async-result-cleanup")
        self._cleanup_thread.start()

    def bind_store(self, store) -> None:
        """Bind source lookup/event metadata only; never persist or restore async jobs."""
        with self._lock:
            if self._tracking_store is store:
                return
            if self._tracking_store is not None:
                raise RuntimeError("runner already bound to a different store")
            self._tracking_store = store

    def _cleanup_loop(self):
        while not self._cleanup_stop.wait(self.cleanup_interval):
            self.cleanup_expired()

    def cleanup_expired(self, now=None) -> list[str]:
        """Release finished in-memory tasks; durable diagnostics have session lifetime."""
        now = time.time() if now is None else now
        with self._lock:
            expired = [tid for tid, t in self._tasks.items() if t.status in TERMINAL
                       and t.finished_at is not None and now - t.finished_at >= self.retention_seconds]
            for tid in expired:
                self._tasks.pop(tid, None)
            return expired

    def submit(self, tool_name: str, fn: Callable, metadata: dict | None = None,
               timeout: float | None = None, on_done: Callable | None = None) -> str:
        """Register an in-memory queued identity; deadline starts at actual execution."""
        from core.execution_context import capture_execution
        from core.session import get_call_context, get_task_context
        from core.round_tree import get_node_stack
        config_scope = capture_execution()
        sid, parent = get_task_context()
        identity = {**get_call_context(), "session_id": sid, "parent_task_id": parent,
                    **(metadata or {})}
        stack = list(get_node_stack() or [])
        completed, completion_lock = False, threading.Lock()
        def complete(success):
            nonlocal completed
            with completion_lock:
                if completed:
                    return
                completed = True
            if on_done:
                on_done(success)
        try:
            return self._submit(tool_name, fn, metadata, timeout, complete if on_done else None)
        except BaseException:
            self._call_done(complete if on_done else None, False, config_scope=config_scope,
                            metadata=identity, stack=stack)
            raise

    def _submit(self, tool_name, fn, metadata, timeout, on_done):
        from core.execution_context import capture_execution
        config_scope = capture_execution()
        if timeout is None:
            from capability.tool_capability import _get_tool_timeout
            timeout = _get_tool_timeout(tool_name)
        from core.session import get_call_context, get_task_context
        from core.round_tree import get_node_stack
        source = get_call_context()
        sid, parent = get_task_context()
        info = {k: source[k] for k in ("head_id", "head_name", "session_name", "layer",
                                     "delegation_ids", "record_id", "web_qa") if k in source}
        info.update({"session_id": sid, "parent_task_id": parent})
        info.update(metadata or {})
        stack = list(get_node_stack() or [])
        task = TaskState(uuid.uuid4().hex[:12], tool_name, "queued",
                         metadata=copy.deepcopy(info), timeout=validate_timeout(timeout))
        submission_error = None
        with self._lock:
            self._tasks[task.task_id] = task
            self._execution_scopes[task.task_id] = config_scope
            if on_done:
                self._finish_callbacks[task.task_id] = (on_done, stack)
            self._notify(task)
            try:
                future = self._pool.submit(self._run_async, task.task_id, fn, stack)
                self._futures[task.task_id] = future
                future.add_done_callback(lambda f: self._forget_future(task.task_id))
            except Exception as exc:
                submission_error = exc
                task.status = "running"
        if submission_error is not None:
            self._finish_call(task.task_id, False)
            with self._cond:
                task.status, task.error, task.finished_at = "error", str(submission_error), time.time()
                self._execution_scopes.pop(task.task_id, None)
                self._notify(task)
                self._cond.notify_all()
            raise submission_error
        return task.task_id

    @staticmethod
    def _call_done(callback, success, *, config_scope=None, metadata=None,
                   running_task_id=None, stack=None):
        if callback:
            from core.execution_context import bind_execution, bind_execution_layer
            from core.session import (get_task_context, set_task_context, get_running_task_id,
                                      set_running_task_id, call_scope)
            from core.round_tree import get_node_stack, bind_node_stack
            identity = metadata or {}
            previous_context, previous_running = get_task_context(), get_running_task_id()
            previous_stack = get_node_stack()
            try:
                set_task_context(identity.get("session_id"), identity.get("parent_task_id"))
                set_running_task_id(running_task_id or identity.get("parent_task_id") or "")
                bind_node_stack(stack)
                with bind_execution(config_scope), bind_execution_layer(identity.get("layer")), call_scope(identity):
                    callback(success)
            except Exception:
                logger.exception("tool completion callback failed")
            finally:
                set_task_context(*previous_context)
                set_running_task_id(previous_running)
                bind_node_stack(previous_stack)

    def _finish_call(self, tid, success):
        with self._lock:
            item = self._finish_callbacks.pop(tid, None)
            task = self._tasks[tid]
            config_scope = self._execution_scopes.get(tid)
            identity = {**task.metadata, "background_task_id": tid, "name": task.tool_name}
        if item:
            callback, stack = item
            self._call_done(callback, success, config_scope=config_scope,
                            metadata=identity, running_task_id=tid, stack=stack)

    def _forget_future(self, tid):
        with self._lock:
            self._futures.pop(tid, None)

    def _run_async(self, tid, fn, stack):
        from core.execution_context import bind_execution
        from core.checkpoint import CancelSignal, execution_scope
        from core.session import set_task_context, clear_task_context, set_running_task_id, call_scope, report_tool_progress
        from core.round_tree import bind_node_stack
        with self._lock:
            task = self._tasks[tid]
            if task.status != "queued":
                return
            task.status, task.started_at = "running", time.time()
            config_scope = self._execution_scopes.get(tid)
            task.deadline = task.started_at + task.timeout if task.timeout else None
            self._notify(task)
        set_task_context(task.metadata.get("session_id"), task.metadata.get("parent_task_id"))
        set_running_task_id(tid)
        bind_node_stack(stack)
        timer = threading.Timer(task.timeout, lambda: self.cancel(tid, reason="timeout")) if task.timeout else None
        if timer:
            timer.daemon = True
            timer.start()
        result, error, outcome = None, "", "error"
        try:
            def check_cancel():
                if self.check(tid).cancelled:
                    raise CancelSignal(self.check(tid).cancel_reason)
            with bind_execution(config_scope), execution_scope(cancel_check=check_cancel, detached=True), call_scope(
                    {**task.metadata, "background_task_id": tid, "name": task.tool_name},
                    progress_sink=lambda event: self.append_progress(tid, event)):
                check_cancel()
                report_tool_progress({"phase": "start", "status": "running"})
                raw = fn()
                result, error = _jsonable_result(raw), result_error(raw)
                if task.deadline and time.time() >= task.deadline:
                    self.cancel(tid, reason="timeout")
            outcome = "error" if error else "done"
        except Exception as exc:
            error = str(exc)
        finally:
            if timer:
                timer.cancel()
            # Completion can use scoped tools or dispatch descendants. Keep the task
            # active and its captured references alive until that callback has exited.
            self._finish_call(tid, outcome == "done" and not task.cancelled)
            clear_task_context()
            set_running_task_id("")
            bind_node_stack(None)
            with self._cond:
                task.result, task.error, task.status = result, error, outcome
                if task.cancelled:
                    task.status = "timed_out" if task.cancel_reason == "timeout" else "cancelled"
                    task.error = task.cancel_reason
                task.finished_at = time.time()
                self._execution_scopes.pop(tid, None)
                if task.status == "done":
                    task.progress = 100.0
                if task.started_at is not None:
                    self._record_stat(task.tool_name, "success" if task.status == "done" else "error",
                                      task.finished_at - task.started_at)
                self._notify(task)
                self._emit_call_state(task, "end")
                self._cond.notify_all()

    def _emit_call_state(self, task, phase):
        parent = task.metadata.get("parent_task_id")
        if parent and task.metadata.get("tool_call_id") and self._tracking_store:
            from core.event_bus import publish
            data = {**{k: v for k, v in task.metadata.items() if k != "progress_events"},
                    "background_task_id": task.task_id, "name": task.tool_name,
                    "phase": phase, "status": task.status, "cancel_reason": task.cancel_reason,
                    "event_id": uuid.uuid4().hex}
            try:
                publish(parent, "sub_progress", data)
                if phase == "end":
                    publish(parent, "tool_end", data)
            except Exception as exc:
                task.persistence_error = str(exc)
                logger.exception("call state event publish failed")

    def _notify(self, task):
        for cb in list(self._subscribers):
            try:
                cb(copy.deepcopy(task))
            except Exception:
                logger.exception("subscriber callback failed")

    def subscribe(self, callback):
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback):
        with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def update_progress(self, task_id: str, progress: float) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task and task.status in ACTIVE:
                task.progress = max(0.0, min(100.0, float(progress)))
                self._notify(task)

    def append_progress(self, task_id: str, event: dict) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task and task.status in ACTIVE:
                task.metadata.setdefault("progress_events", []).append(event)
                self._notify(task)

    def check(self, task_id: str) -> TaskState | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task:
                self._refresh_source(task)
            return copy.deepcopy(task)

    def _refresh_source(self, task):
        sid = task.metadata.get("session_id")
        if self._tracking_store and sid and not self._tracking_store.get_session(sid):
            task.metadata["source_session_deleted"] = True

    def list_tasks(self, status=None, tool_name=None, session_id=None, parent_task_id=None):
        with self._lock:
            for task in self._tasks.values():
                self._refresh_source(task)
            return [copy.deepcopy(t) for t in self._tasks.values()
                    if (not status or t.status == status) and (not tool_name or t.tool_name == tool_name)
                    and (not session_id or (t.metadata.get("session_id") == session_id
                         and not t.metadata.get("source_session_deleted")))
                    and (parent_task_id is None or t.metadata.get("parent_task_id") == parent_task_id)]

    def cancel(self, task_id: str, reason: str = "cancelled") -> bool:
        queued = False
        with self._cond:
            task = self._tasks.get(task_id)
            if not task:
                return False
            if task.status in {"cancelling", "cancelled", "timed_out"}:
                return True
            if task.status not in ACTIVE:
                return False
            task.cancelled, task.cancel_reason = True, reason
            if task.status == "queued":
                queued = True
                future = self._futures.get(task_id)
                if future:
                    future.cancel()
            task.status = "cancelling"
            self._notify(task)
            self._emit_call_state(task, "progress")
            self._cond.notify_all()
        if queued:
            # Preserve immediate lease release for queued cancellation, but never
            # hold the runner lock while user completion code is executing.
            try:
                self._finish_call(task_id, False)
            finally:
                with self._cond:
                    task.status, task.finished_at = "cancelled", time.time()
                    self._execution_scopes.pop(task_id, None)
                    self._notify(task)
                    self._emit_call_state(task, "end")
                    self._cond.notify_all()
        return True

    def collect(self, task_ids: list[str], keep_history: bool = True) -> list[dict]:
        """Repeatable nonblocking reads; keep_history retained for call compatibility."""
        with self._lock:
            return [asdict(self._tasks[tid]) for tid in task_ids
                    if tid in self._tasks and self._tasks[tid].status in TERMINAL]

    def pending_tasks(self, parent_task_id=None) -> list[str]:
        return [t.task_id for t in self.list_tasks(parent_task_id=parent_task_id) if t.status in ACTIVE]

    def run_sync_batch(self, calls: list[dict], timeout: float = 300, context=None) -> list[dict]:
        """Wait for sync calls; explicit Abort abandons waiting, ordinary pause does not."""
        from core.execution_context import current_decision_cycle
        from core.session import get_call_context
        if current_decision_cycle() and not get_call_context().get("background_task_id"):
            return self._run_owned_cycle_batch(calls, timeout, context)
        from core.checkpoint import AbortSignal, SuspendSignal, execution_scope, pause_controller
        from core.llm_client import LLMUnavailable
        from core.round_tree import get_node_stack, bind_node_stack
        from core.session import get_call_context, get_task_context, call_scope
        from core.execution_context import capture_execution, bind_execution
        config_scope = capture_execution()
        stack = get_node_stack()
        call_context = get_call_context()
        context = context if context is not None else get_task_context()
        abort_event = pause_controller.abort_event(context[1])
        completion_identity = {**call_context, "session_id": context[0], "parent_task_id": context[1]}
        def complete(call, success):
            self._call_done(call.get("on_done"), success, config_scope=config_scope,
                            metadata=completion_identity, stack=stack)
        def run(call):
            from core.session import set_task_context, clear_task_context, set_running_task_id
            set_task_context(*(context or (None, None)))
            set_running_task_id((context or (None, None))[1] or "")
            bind_node_stack(stack)
            start = time.time()
            success = False
            try:
                with bind_execution(config_scope), call_scope(call_context), execution_scope(
                        timeout=call.get("timeout", timeout), abort_event=abort_event,
                        detached=abort_event is None):
                    pause_controller.check((context or (None, None))[1])
                    raw = call["exec"]()
                    pause_controller.check((context or (None, None))[1])
                error = result_error(raw)
                success = not bool(error)
                self._record_stat(call["tool"], "error" if error else "success", time.time() - start)
                return {"id": call["id"], "tool": call["tool"], "success": not bool(error),
                        "data": raw, "error": error}
            except (SuspendSignal, LLMUnavailable):
                raise
            except Exception as exc:
                self._record_stat(call["tool"], "error", time.time() - start)
                return {"id": call["id"], "tool": call["tool"], "success": False,
                        "data": {"error": str(exc)}, "error": str(exc)}
            finally:
                complete(call, success)
                clear_task_context()
                set_running_task_id("")
                bind_node_stack([])
        futures, submission_error = [], None
        for index, call in enumerate(calls):
            try:
                future = self._pool.submit(run, call)
                future.add_done_callback(lambda f, c=call: complete(c, False)
                                         if f.cancelled() else None)
                futures.append(future)
            except Exception as exc:
                submission_error = exc
                for unsubmitted in calls[index:]:
                    complete(unsubmitted, False)
                break
        results, raised = [], None
        for future in futures:
            # Poll only the Abort latch: normal pause/cancel still waits for exit.
            while True:
                if abort_event is not None and abort_event.is_set():
                    for pending in futures:
                        pending.cancel()  # callbacks release queued-call resources exactly once
                    raise AbortSignal(f"task {context[1]}: wait aborted")
                if wait((future,), timeout=0.05).done:
                    break
            try:
                results.append(future.result())
            except (SuspendSignal, LLMUnavailable) as exc:
                raised = raised or exc
            except Exception as exc:
                raised = raised or exc
        if raised:
            raise raised
        if submission_error:
            raise submission_error
        return results

    def _run_owned_cycle_batch(self, calls, timeout, context):
        """Reuse managed jobs so an aborted cycle still owns synchronous descendants."""
        from core.session import get_task_context
        from core.checkpoint import pause_controller, AbortSignal, SuspendSignal
        from core.llm_client import LLMUnavailable
        context = context if context is not None else get_task_context()
        abort_event = pause_controller.abort_event(context[1])
        submitted, values, failures = [], {}, {}
        try:
            for call in calls:
                def execute(c=call):
                    try:
                        raw = c["exec"]()
                        values[c["id"]] = raw
                        return raw
                    except BaseException as exc:
                        if isinstance(exc, (SuspendSignal, LLMUnavailable)) or not isinstance(exc, Exception):
                            failures[c["id"]] = exc
                        raise
                tid = self.submit(call["tool"], execute,
                    metadata={"session_id": context[0], "parent_task_id": context[1],
                              "tool_call_id": call["id"]},
                    timeout=call.get("timeout", timeout), on_done=call.get("on_done"))
                submitted.append((call, tid))
        except BaseException:
            for _, tid in submitted:
                self.cancel(tid, reason="batch submission failed")
            with self._cond:
                while any(self.check(tid).status in ACTIVE for _, tid in submitted):
                    self._cond.wait(0.05)
            raise
        outcomes = []
        for call, tid in submitted:
            while self.check(tid).status in ACTIVE:
                if abort_event is not None and abort_event.is_set():
                    for _, pending in submitted:
                        self.cancel(pending, reason="cycle wait aborted")
                    raise AbortSignal(f"task {context[1]}: wait aborted")
                with self._cond:
                    self._cond.wait(0.05)
            task = self.check(tid)
            outcomes.append({"id": call["id"], "tool": call["tool"], "success": task.status == "done",
                             "data": values.get(call["id"], {"error": task.error}), "error": task.error})
        if failures:
            raise next(iter(failures.values()))
        return outcomes

    def wait_idle(self, timeout=None, parent_task_id=None):
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self._cond:
            while pending := self.pending_tasks(parent_task_id):
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    return pending
                self._cond.wait(remaining)
            return []

    def wait_session(self, session_id: str, timeout=None) -> list[str]:
        """Wait for actual exit of all descendants owned by one session only.

        Ownership is retained after source session deletion and across nested
        background submission; a cancelling task remains pending until exit.
        """
        if not session_id:
            raise ValueError("session_id is required")
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self._cond:
            while pending := [task.task_id for task in self._tasks.values()
                              if task.status in ACTIVE and task.metadata.get("session_id") == session_id]:
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    return pending
                self._cond.wait(remaining)
            return []

    def wait_all(self, timeout=None):
        if self.wait_idle(timeout):
            raise TimeoutError(f"wait_all timed out after {timeout}s")

    def _record_stat(self, tool_name, outcome, elapsed):
        with self._lock:
            s = self._stats.setdefault(tool_name, {"count": 0, "success": 0, "error": 0, "total_ms": 0})
            s["count"] += 1
            s[outcome] += 1
            s["total_ms"] += elapsed * 1000

    def stats(self):
        with self._lock:
            return copy.deepcopy(self._stats)

    def status(self):
        with self._lock:
            out = {s: sum(t.status == s for t in self._tasks.values()) for s in ACTIVE | TERMINAL}
            return {**out, "total": len(self._tasks), "by_tool": self.stats()}

    def shutdown(self, wait=True):
        self._cleanup_stop.set()
        self._cleanup_thread.join(timeout=1)
        self._pool.shutdown(wait=wait)


_runner: TaskRunner | None = None
_runner_lock = threading.Lock()


def get_shared_runner() -> TaskRunner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = TaskRunner()
        return _runner
