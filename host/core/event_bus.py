"""In-process per-task event queues — streaming UI updates side channel.

NOT part of the LayerMessage inter-layer system (A2 unchanged).
Events are transient (memory only); task status survives restart via DB.
Closed queues and their token statistics have bounded retention; active queues
remain until closed or their source session is deleted.

wait_for(): Condition-based blocking read — replaces sleep-polling in SSE /
drain paths. publish()/close_queue() wake all waiters (notify_all — multiple
SSE clients may wait on the same task).
"""
from __future__ import annotations
import threading
import time
from collections import deque

_queues: dict[str, dict] = {}
_lock = threading.Lock()
_cond = threading.Condition(_lock)
_expiry_timer: threading.Timer | None = None
_timer_deadline: float | None = None
_timer_generation = 0


def _retention_policy() -> tuple[float, int, int]:
    from core.config_loader import get_section
    import math
    config = get_section("runtime", "event_retention", default={}) or {}
    if not isinstance(config, dict):
        config = {}
    values = []
    for key, default in (("seconds", 1800), ("max_tasks", 100), ("max_events", 100000)):
        try:
            value = float(config.get(key, default))
            if not math.isfinite(value) or value <= 0:
                raise ValueError
        except (TypeError, ValueError):
            value = default
        values.append(value)
    return values[0], max(1, int(values[1])), max(1, int(values[2]))


def _discard_locked(task_ids) -> None:
    from core.token_stats import discard_usage
    for task_id in task_ids:
        _queues.pop(task_id, None)
        discard_usage(task_id)
    _cond.notify_all()


def _expire(generation: int) -> None:
    global _expiry_timer, _timer_deadline
    with _cond:
        if generation != _timer_generation:
            return
        _expiry_timer, _timer_deadline = None, None
        _prune_locked()


def _prune_locked() -> None:
    """Apply limits only to closed queues, then arm one daemon expiry timer."""
    global _expiry_timer, _timer_deadline, _timer_generation
    ttl, max_tasks, max_events = _retention_policy()
    closed = sorted(((tid, q) for tid, q in _queues.items() if q["closed"]),
                    key=lambda item: item[1]["closed_at"])
    total = sum(len(q["events"]) for _, q in closed)
    remaining = len(closed)
    now = time.monotonic()
    removed = []
    for tid, q in closed:
        if q["closed_at"] + ttl > now and remaining <= max_tasks and total <= max_events:
            break
        removed.append(tid)
        total -= len(q["events"])
        remaining -= 1
    if removed:
        _discard_locked(removed)
    kept = closed[len(removed):]
    deadline = kept[0][1]["closed_at"] + ttl if kept else None
    if deadline == _timer_deadline:
        return
    if _expiry_timer is not None:
        _expiry_timer.cancel()
    _timer_generation += 1
    _expiry_timer, _timer_deadline = None, deadline
    if deadline is not None:
        _expiry_timer = threading.Timer(max(0.01, deadline - time.monotonic()),
                                       _expire, args=(_timer_generation,))
        _expiry_timer.daemon = True
        _expiry_timer.start()


def discard_session(session_id: str, task_ids=()) -> None:
    """Drop a deleted session's queues/statistics, including queued tasks without DB rows."""
    with _cond:
        owned = set(task_ids) | {tid for tid, q in _queues.items()
                                 if q.get("session_id") == session_id}
        _discard_locked(owned)
        _prune_locked()


def open_queue(task_id: str, maxlen: int = 8192, session_id: str | None = None) -> None:
    """Create queue for task. No-op if already exists (events preserved)."""
    with _lock:
        _prune_locked()
        if task_id not in _queues:
            _queues[task_id] = {
                "events": deque(maxlen=maxlen), "seq": 0, "closed": False,
                "closed_at": None, "session_id": session_id}


def publish(task_id: str | None, type: str, data: dict) -> None:
    """Append event. Silent no-op when queue missing/closed or task_id None."""
    if not task_id:
        return
    with _cond:
        q = _queues.get(task_id)
        if q is None or q["closed"]:
            return
        q["seq"] += 1
        q["events"].append(
            {"seq": q["seq"], "type": type, "data": data, "ts": time.time()})
        _cond.notify_all()


def read(task_id: str, since_seq: int = 0) -> list[dict]:
    """Read events with seq > since_seq, including retained closed queues."""
    with _lock:
        _prune_locked()
        q = _queues.get(task_id)
        if q is None:
            return []
        return [e for e in q["events"] if e["seq"] > since_seq]


def wait_for(task_id: str, since_seq: int = 0,
             timeout: float = 25.0) -> tuple[list[dict], bool]:
    """Block until new events arrive, queue closes, or timeout.

    Returns (events, closed). Missing queue → ([], True). New events are
    returned immediately even on closed queues (final drain)."""
    deadline = time.time() + timeout
    with _cond:
        while True:
            _prune_locked()
            q = _queues.get(task_id)
            if q is None:
                return [], True
            events = [e for e in q["events"] if e["seq"] > since_seq]
            if events:
                return events, q["closed"]
            if q["closed"]:
                return [], True
            remaining = deadline - time.time()
            if remaining <= 0:
                return [], False
            _cond.wait(remaining)


def has_queue(task_id: str) -> bool:
    """事件队列是否存在（含保留期内已关闭队列）。"""
    with _lock:
        _prune_locked()
        return task_id in _queues


def close_queue(task_id: str) -> None:
    """Stop accepting events and start bounded replay retention. Wake waiters."""
    with _cond:
        q = _queues.get(task_id)
        if q is not None:
            if not q["closed"]:
                q["closed"] = True
                q["closed_at"] = time.monotonic()
            _prune_locked()
            _cond.notify_all()
