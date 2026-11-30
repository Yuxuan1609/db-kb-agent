"""Round tree — records L1→L2→L3 decision chain per round."""
from __future__ import annotations
import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class DecisionNode:
    layer: str            # "l0_5_1" | "l2" | "l3"
    query: str            # query/task received
    result: str           # decision result
    reasoning: str        # why
    children: list[DecisionNode] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "layer": self.layer,
            "query": self.query[:10000],
            "result": self.result[:10000],
            "reasoning": self.reasoning[:10000],
            "children": [c.to_dict() for c in self.children],
        }


class RoundHistory:
    def __init__(self, max_rounds: int = 5):
        self._queue: deque[DecisionNode] = deque(maxlen=max_rounds)
        self._lock = threading.Lock()

    def push(self, l1_node: DecisionNode) -> None:
        with self._lock:
            self._queue.append(l1_node)

    def snapshot(self, count: int | None = None) -> list[DecisionNode]:
        with self._lock:
            items = list(self._queue)
        if count is not None:
            items = items[-count:]
        return items

    def all_as_dict(self) -> list[dict]:
        return [n.to_dict() for n in self.snapshot()]

    def __len__(self) -> int:
        with self._lock:
            return len(self._queue)


# Keyed histories — per-session decision trees (isolated execution state)
_histories: dict[str, "RoundHistory"] = {}
_histories_lock = threading.Lock()


def _current_key() -> str:
    from core.session import get_task_context
    session_id, _ = get_task_context()
    return session_id or "global"


def get_round_history(key: str | None = None) -> RoundHistory:
    """Get RoundHistory for key. None = current thread's session (or "global")."""
    if key is None:
        key = _current_key()
    with _histories_lock:
        h = _histories.get(key)
        if h is None:
            h = RoundHistory()
            _histories[key] = h
        return h


def reset_round_history(key: str | None = None) -> None:
    """Reset one key's history. None = current thread's session (or "global")."""
    if key is None:
        key = _current_key()
    with _histories_lock:
        _histories[key] = RoundHistory()


def peek_round_history(key: str | None = None) -> RoundHistory | None:
    """Read an existing history without allocating one for a viewer/learning snapshot."""
    key = _current_key() if key is None else key
    with _histories_lock:
        return _histories.get(key)


def discard_round_history(key: str) -> None:
    """Release a deleted session's history rather than replacing it with an empty entry."""
    with _histories_lock:
        _histories.pop(key, None)


# ── Thread-local node stack for RoundTree construction ──

_current_node_stack = threading.local()


def current_node() -> DecisionNode | None:
    stack = getattr(_current_node_stack, "stack", None)
    return stack[-1] if stack else None


def push_node(node: DecisionNode) -> None:
    stack = getattr(_current_node_stack, "stack", None)
    if stack is None:
        stack = []
        _current_node_stack.stack = stack
    stack.append(node)


def pop_node() -> DecisionNode | None:
    stack = getattr(_current_node_stack, "stack", None)
    if not stack:
        return None
    return stack.pop()


def get_node_stack() -> list | None:
    """Return this thread's node stack (same list object), or None if unbound."""
    return getattr(_current_node_stack, "stack", None)


def bind_node_stack(stack: list | None) -> None:
    """Point this thread at `stack` (same object; None unbinds). Does not copy or pop."""
    _current_node_stack.stack = stack
