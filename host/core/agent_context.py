"""AgentContext — per-environment tool allow/deny filter."""
from __future__ import annotations
import threading
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


_visible_context = ContextVar("agent_visible_context", default=None)


def freeze_visible_context(messages: list[dict], layer: str) -> str:
    """Freeze the caller's model-view messages before any sibling tools execute."""
    from core.session import get_task_context
    session_id, task_id = get_task_context()
    body = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return json.dumps({"source": {"session_id": session_id, "task_id": task_id,
        "layer": layer, "kind": "agent_visible_messages", "message_count": len(messages),
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()},
        "data": {"messages": messages}}, ensure_ascii=False, allow_nan=False)


@contextmanager
def bind_visible_context(snapshot: str | None):
    """Bind an immutable dispatch snapshot in this worker, then restore its scope."""
    token = _visible_context.set(snapshot)
    try:
        yield
    finally:
        _visible_context.reset(token)


def current_visible_context() -> dict | None:
    """Return an owned copy of the calling Agent's frozen visible context."""
    snapshot = _visible_context.get()
    return json.loads(snapshot) if snapshot is not None else None


@dataclass
class AgentContext:
    """Per-environment tool filter. Receives pre-filtered tool schemas and
    applies allow/deny policy. Deny always wins; allowed=None is unrestricted.

    Constructed from Environment.tool_policy() when available.
    Sub-agents (kb_fill_gap etc.) define their own tools independently.
    """
    allowed_tools: set[str] | None = None
    denied_tools: set[str] = field(default_factory=set)
    # Per-step call counters (thread-safe). Reset at top-level execution entry.
    _call_counters: dict[str, int] = field(default_factory=dict)
    _counter_lock: threading.Lock = field(default_factory=threading.Lock)
    # Per-step call limits: tool_name → max calls per step
    call_limits: dict[str, int] = field(default_factory=dict)
    # Shared call groups: group_name → (max_calls, [tool_names])
    # Tools in a group share a single counter.
    call_groups: dict[str, tuple[int, list[str]]] = field(default_factory=dict)
    # Command filter for terminal tool: function(command_str) -> filtered_str
    # Set by environments that need to intercept/reroute shell commands.
    terminal_command_filter: object = None

    @classmethod
    def from_policy(cls, policy: dict | None) -> AgentContext | None:
        """Create from env tool_policy dict or None."""
        if policy is None:
            return None
        allowed = set(policy["allowed"]) if policy.get("allowed") is not None else None
        denied = set(policy.get("denied", []))
        call_limits = dict(policy.get("call_limits", {}))
        for name, limit in call_limits.items():
            if not isinstance(name, str) or isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError("call limits must map tool names to nonnegative integers")
        call_groups = {}
        for gname, gdef in policy.get("call_groups", {}).items():
            if not isinstance(gdef, dict) or "max" not in gdef or "tools" not in gdef:
                raise ValueError("call groups require max and tools")
            maximum = gdef["max"]
            if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 0:
                raise ValueError("call group max must be a nonnegative integer")
            call_groups[gname] = (maximum, list(gdef["tools"]))
        terminal_filter = policy.get("terminal_command_filter")
        if allowed is None and not denied and not call_limits and not call_groups and not terminal_filter:
            return None
        return cls(allowed_tools=allowed, denied_tools=denied,
                   call_limits=call_limits, call_groups=call_groups,
                   terminal_command_filter=terminal_filter)

    def resolve(self, tools: list[dict]) -> list[dict]:
        """Filter tool schemas by allow/deny policy.
        tools: list of OpenAI tool schemas (each with `function.name`).
        Returns filtered list.
        """
        if not tools:
            return tools
        return [t for t in tools if self.permits(t["function"]["name"])]

    def permits(self, tool_name: str) -> bool:
        """Deny always wins; None and an empty allow set have distinct meanings."""
        return ((self.allowed_tools is None or tool_name in self.allowed_tools)
                and tool_name not in self.denied_tools)

    def check_call_limit(self, tool_name: str) -> bool:
        """Check if tool can still be called this step. Returns True if allowed.
        Increments counter. Called from base.py tool dispatch.
        """
        # Check shared group limit first
        for gname, (max_calls, tools) in self.call_groups.items():
            if tool_name in tools:
                with self._counter_lock:
                    count = self._call_counters.get(gname, 0)
                    if count >= max_calls:
                        return False
                    self._call_counters[gname] = count + 1
                    return True
        # Check individual limit
        if tool_name not in self.call_limits:
            return True
        with self._counter_lock:
            count = self._call_counters.get(tool_name, 0)
            limit = self.call_limits[tool_name]
            if count >= limit:
                return False
            self._call_counters[tool_name] = count + 1
            return True

    def reset_call_counters(self) -> None:
        """Reset per-step counters via reset_chain_call_counters at top-level entry."""
        with self._counter_lock:
            self._call_counters.clear()


def reset_chain_call_counters(layer_root) -> None:
    """Reset each distinct AgentContext once for a new top-level execution.

    Executor and Web task entry own this boundary, never individual LLM turns
    or downward calls. Shared contexts retain a shared budget within that step.
    """
    seen = set()
    node = layer_root
    while node is not None:
        ctx = getattr(getattr(node, "_agent", None), "_context", None)
        if isinstance(ctx, AgentContext) and id(ctx) not in seen:
            ctx.reset_call_counters()
            seen.add(id(ctx))
        node = getattr(node, "_downstream", None)
