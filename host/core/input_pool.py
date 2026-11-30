"""InputPool — unified pending-input pool for L1 interaction path.

WebUI (and future input sources) enqueue inputs; a fixed pool of dispatcher
workers executes them. Per-session strict serial; optional admission groups
serialize a shared runtime before preparation starts. Independent groups can
run in parallel up to `workers`.

Queued (not yet started) items can be edited / revoked. Learning triggers
(record_learning auto_learning) do NOT go through this pool.
"""
from __future__ import annotations
import logging
import threading
import time
import uuid
from collections import deque
from typing import Callable

logger = logging.getLogger(__name__)


class InputPool:
    def __init__(self, workers: int = 4):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._queues: dict[str, deque[str]] = {}      # session_id → input_ids
        self._items: dict[str, dict] = {}              # input_id → item
        self._running_sessions: set[str] = set()
        self._handlers: dict[str, Callable[[dict], None]] = {}
        self._groups: dict[str, str | None] = {}
        self._running_groups: set[str] = set()
        self._shutdown = False
        self._threads = [
            threading.Thread(target=self._worker_loop,
                             name=f"input-pool-{i}", daemon=True)
            for i in range(workers)
        ]
        for t in self._threads:
            t.start()

    # ── producer API ──
    def register_handler(self, kind: str, fn: Callable[[dict], None],
                         *, serial_group: str | None = None) -> None:
        with self._lock:
            self._handlers[kind] = fn
            self._groups[kind] = serial_group

    def submit(self, session_id: str, kind: str, content: str,
               task_id: str, payload: dict | None = None) -> str:
        with self._cond:
            if self._shutdown:
                raise RuntimeError("input pool is shut down")
            if kind not in self._handlers:
                raise ValueError(f"no handler registered for kind '{kind}'")
            input_id = uuid.uuid4().hex[:12]
            self._items[input_id] = {
                "input_id": input_id, "session_id": session_id, "kind": kind,
                "content": content, "task_id": task_id,
                "payload": payload or {}, "status": "queued",
                "enqueued_at": time.time(),
                "serial_group": self._groups[kind],
            }
            self._queues.setdefault(session_id, deque()).append(input_id)
            self._cond.notify_all()
            return input_id

    def revoke(self, input_id: str) -> bool:
        """Remove a queued item. False if running/unknown."""
        with self._cond:
            item = self._items.get(input_id)
            if item is None or item["status"] != "queued":
                return False
            self._queues[item["session_id"]].remove(input_id)
            del self._items[input_id]
            self._cond.notify_all()
            return True

    def edit(self, input_id: str, content: str,
             payload: dict | None = None) -> bool:
        """Edit content (and optionally payload) of a queued item.
        False if running/unknown."""
        with self._lock:
            item = self._items.get(input_id)
            if item is None or item["status"] != "queued":
                return False
            item["content"] = content
            if payload is not None:
                item["payload"] = payload
            return True

    def list_queued(self, session_id: str | None = None) -> list[dict]:
        with self._lock:
            out = []
            for iid, item in self._items.items():
                if item["status"] != "queued":
                    continue
                if session_id is not None and item["session_id"] != session_id:
                    continue
                out.append(dict(item))
            out.sort(key=lambda x: x["enqueued_at"])
            return out

    # ── worker internals ──
    def _next_item(self) -> dict | None:
        """First executable item per idle session; deferred inputs await adoption."""
        eligible = []
        for session_id, q in self._queues.items():
            if session_id in self._running_sessions or not q:
                continue
            iid = next((candidate for candidate in q
                        if not self._items[candidate]["payload"].get("defer_execution")), None)
            if iid is None:
                continue
            item = self._items[iid]
            group = item["serial_group"]
            if group and group in self._running_groups:
                continue
            eligible.append(item)
        if not eligible:
            return None
        item = min(eligible, key=lambda it: it["enqueued_at"])
        self._queues[item["session_id"]].remove(item["input_id"])
        item["status"] = "running"
        self._running_sessions.add(item["session_id"])
        if item["serial_group"]:
            self._running_groups.add(item["serial_group"])
        return item

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._shutdown:
                    item = self._next_item()
                    if item is not None:
                        break
                    self._cond.wait()
                else:
                    return
            handler = self._handlers.get(item["kind"])
            try:
                if handler is not None:
                    handler(item)
            except Exception:
                logger.exception("input pool handler failed (task %s)",
                                 item["task_id"])
            finally:
                with self._cond:
                    self._running_sessions.discard(item["session_id"])
                    self._running_groups.discard(item["serial_group"])
                    self._items.pop(item["input_id"], None)
                    self._cond.notify_all()

    def wait_tasks(self, task_ids, timeout: float | None = None) -> bool:
        """Wait for handler exit, including after a terminal status was published."""
        ids = set(task_ids)
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while any(it["task_id"] in ids for it in self._items.values()):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def shutdown(self, wait: bool = True) -> None:
        with self._cond:
            self._shutdown = True
            self._cond.notify_all()
        if wait:
            for t in self._threads:
                t.join(timeout=5)


_pool: InputPool | None = None
_pool_lock = threading.Lock()


def get_input_pool() -> InputPool:
    """Global singleton input pool (workers from config runtime.input_pool_workers)."""
    global _pool
    with _pool_lock:
        if _pool is None:
            from core.config_loader import get_section
            n = get_section("runtime", default={}).get("input_pool_workers", 4)
            _pool = InputPool(workers=int(n))
        return _pool


def _reset_input_pool() -> None:
    """Testing only."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=False)
        _pool = None
