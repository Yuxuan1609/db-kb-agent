"""Immutable task configuration and explicitly propagated in-process execution scope."""
from __future__ import annotations

import hashlib
import json
import copy
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from core.agent_context import AgentContext
from core.tools.registry import ToolEntry

_LAYERS = frozenset({"l1", "l2", "l3"})
_REPORTS = frozenset({"l1_report", "l2_report", "l3_report"})
_WRITES = frozenset({
    "record_learning", "modify_item_quality", "kb_delete", "kb_modify", "kb_fill_gap",
    "create_domain", "deprecate_domain", "merge_domain", "modify_item_domain",
    "create_l1_rule", "modify_l1_rule", "deprecate_l1_rule",
    "create_l2_card", "modify_l2_card", "deprecate_l2_card",
    "create_l3_skill", "modify_l3_skill", "deprecate_l3_skill",
})


def normalize_layer(layer: str | None) -> str | None:
    return "l1" if layer == "l0_5_1" else layer


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class PromptFragment:
    id: str
    layer: str
    anchor: str
    content: str


@dataclass(frozen=True)
class ToolBinding:
    entry: ToolEntry
    allowed_layers: tuple[str, ...] = ("l1", "l2", "l3")
    version: str = "1"
    timeout: float | None = None
    fallback: dict | None = None


@dataclass(frozen=True)
class ExecutionProfile:
    id: str = "default"
    version: str = "1"
    prompts: tuple[PromptFragment, ...] = ()
    existing_tools: tuple[str, ...] = ()
    tool_policy: dict | None = None
    learning_enabled: bool = True


def decision_cycle_policy(snapshot) -> dict | None:
    """Read the optional, generic action-return boundary from a frozen policy."""
    return snapshot.tool_policy.get("decision_cycle") if snapshot else None


class DecisionCycleState:
    """Shared single-action lease captured by every layer and managed worker."""

    def __init__(self, policy: dict, cycle_id: str | None = None):
        self.policy = copy.deepcopy(policy)
        self.id = cycle_id or uuid.uuid4().hex
        self._lock = threading.RLock()
        self._state = {"id": self.id, "status": "open"}
        if self.node_mode:
            self._state.update(mode="node", phase="running", actions=[])

    @property
    def node_mode(self) -> bool:
        return self.policy.get("mode") == "node"

    @property
    def action_pending(self) -> bool:
        with self._lock:
            return self.node_mode and self._state["status"] == "returned" and self._state.get("phase") == "running"

    @property
    def reporting(self) -> bool:
        with self._lock:
            return self.node_mode and self._state.get("phase") == "reporting"

    def matches(self, name: str, arguments) -> bool:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (ValueError, TypeError):
                return False
        return (name == self.policy["tool"] and isinstance(arguments, dict)
                and all(arguments.get(k) == v for k, v in self.policy.get("arguments", {}).items()))

    @property
    def closed(self) -> bool:
        with self._lock:
            return (self._state.get("phase") in {"completed", "stopped"} if self.node_mode
                    else self._state["status"] == "returned")

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._state)

    def update_query_context(self, value: dict) -> None:
        """Persist compact budget metadata so same-cycle fallback cannot reopen queries."""
        with self._lock:
            if self._state.get('query_context') != value:
                self._state['query_context'] = copy.deepcopy(value)
                self._persist()

    def restore(self, state: dict | None) -> None:
        """Bind persisted identity; unresolved/returned actions cannot be replayed."""
        if not state:
            return
        if state.get("id") != self.id:
            raise ValueError("decision cycle identity differs from persisted task")
        with self._lock:
            self._state = copy.deepcopy(state)

    def _persist(self) -> None:
        from core.session import get_task_context, get_session_store
        sid, task_id = get_task_context()
        if not sid or not task_id:
            return
        store = get_session_store()
        with store._write_lock:
            row = store.get_task(task_id)
            if not row:
                return
            observation = json.loads(row.get("obs_json") or "{}")
            observation.setdefault("state", {})["decision_cycle"] = copy.deepcopy(self._state)
            if not store.update_task(task_id, obs_json=json.dumps(observation, ensure_ascii=False)):
                raise RuntimeError("decision cycle persistence rejected")

    def claim(self, name: str, arguments: dict) -> bool:
        """Persist intent before one actual handler can run, including nested calls."""
        if not self.matches(name, arguments):
            return False
        with self._lock:
            if self._state["status"] != "open" or (self.node_mode and self._state.get("phase") != "running"):
                return False
            from core.session import get_call_context
            self._state.update(status="in_flight", tool=name, arguments=copy.deepcopy(arguments),
                               tool_record_id=get_call_context().get("record_id"))
            if self.node_mode:
                self._state["action_id"] = self.id + ":" + str(len(self._state["actions"]) + 1)
                self._state.pop("result", None)
            self._persist()
            return True

    def finish(self, result) -> None:
        """Close even on explicit rejection; no later action belongs to this cycle."""
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                pass
        with self._lock:
            self._state.update(status="returned", result=copy.deepcopy(result))
            if self.node_mode:
                action = {key: copy.deepcopy(self._state[key]) for key in (
                    "action_id", "status", "tool", "arguments", "tool_record_id", "result") if key in self._state}
                action["id"] = action.pop("action_id")
                if not any(item["id"] == action["id"] for item in self._state["actions"]):
                    self._state["actions"].append(action)
            self._persist()

    def acknowledge_action(self) -> dict:
        """Rearm only after the durable tool message and boundary checks completed."""
        with self._lock:
            if not self.action_pending:
                raise ValueError("node action is not ready to acknowledge")
            result = copy.deepcopy(self._state.get("result"))
            self._state["status"] = "open"
            query = self._state.get("query_context")
            if query is not None:
                query.update(original_bytes=0, soft=False, generation=len(self._state["actions"]))
            self._persist()
            return result

    def record_automatic_actions(self, actions) -> None:
        """Persist scene action receipts once, including a resumed boundary check."""
        if not actions:
            return
        with self._lock:
            saved = self._state.setdefault('automatic_actions', [])
            known = {item['tool_record_id'] for item in saved}
            for action in actions:
                identity = action.get('tool_record_id')
                if not identity:
                    raise ValueError('automatic action receipt requires a durable tool record')
                if identity not in known:
                    saved.append(copy.deepcopy(action))
                    known.add(identity)
            self._persist()

    def request_report(self, *, reason: str, facts: dict, node_id=None, node_material=None) -> None:
        with self._lock:
            if not self.node_mode or self._state["status"] == "in_flight":
                raise ValueError("cannot report an unresolved action")
            self._state.update(phase="reporting", boundary_reason=reason, final_facts=copy.deepcopy(facts))
            if node_id is not None:
                self._state["node_id"] = node_id
            if node_material is not None:
                self._state["node_material"] = copy.deepcopy(node_material)
            self._persist()

    def finish_report(self, report: dict, *, metadata=None) -> None:
        with self._lock:
            if not self.reporting:
                raise ValueError("node is not in reporting phase")
            self._state.update(phase="completed", report=copy.deepcopy(report))
            if metadata is not None:
                self._state['report_metadata'] = copy.deepcopy(metadata)
            self._persist()

    def stop(self, reason: str) -> None:
        with self._lock:
            self._state.update(phase="stopped", node_stop_reason=reason)
            self._persist()

    def loop_result(self) -> dict:
        state = self.snapshot()
        arguments = state.get("arguments", {})
        reply = (json.dumps(state["report"], ensure_ascii=False) if state.get("report") is not None
                 else str(arguments.get("command") or state.get("tool") or "decision cycle finished"))
        return {"done": True, "reply": reply, "result": reply,
                "decision_cycle": state, "_raw": reply}


@dataclass(frozen=True)
class _FrozenTool:
    name: str
    schema_json: str
    handler: Callable = field(repr=False, compare=False)
    allowed_layers: tuple[str, ...] = ()
    version: str = "1"
    timeout: float | None = None
    fallback_json: str = "null"
    tool_spec: str = "primary"
    semantic_description: str = ""
    sync: bool = True
    force_sync: bool = False
    execution: str = "auto"
    toolset: str = "experiment"
    check_fn: Callable | None = field(default=None, repr=False, compare=False)
    prepare_fn: Callable | None = field(default=None, repr=False, compare=False)
    validate_args: bool = False

    def entry(self) -> ToolEntry:
        return ToolEntry(self.name, json.loads(self.schema_json), self.handler,
                         self.tool_spec, self.semantic_description, self.sync,
                         self.force_sync, self.execution, self.check_fn, self.toolset,
                         self.prepare_fn, self.validate_args)

    def to_dict(self) -> dict:
        return {"name": self.name, "schema": json.loads(self.schema_json),
                "allowed_layers": list(self.allowed_layers), "version": self.version,
                "timeout": self.timeout, "fallback": json.loads(self.fallback_json),
                "tool_spec": self.tool_spec, "semantic_description": self.semantic_description,
                "sync": self.sync, "force_sync": self.force_sync, "execution": self.execution,
                "toolset": self.toolset, "has_check": self.check_fn is not None,
                "has_prepare": self.prepare_fn is not None, "validate_args": self.validate_args}


@dataclass(frozen=True)
class ExecutionSnapshot:
    profile_id: str
    profile_version: str
    prompts: tuple[PromptFragment, ...]
    existing_tools: tuple[str, ...]
    policy_json: str
    learning_enabled: bool
    tools: tuple[_FrozenTool, ...]
    episode_id: str | None
    home: str | None
    digest: str
    terminal_command_filter: Callable | None = field(default=None, repr=False, compare=False)
    registered_tools: tuple[_FrozenTool, ...] = ()

    @property
    def tool_policy(self) -> dict:
        """Return a detached policy copy; callers cannot mutate the frozen snapshot."""
        return json.loads(self.policy_json)

    def to_dict(self) -> dict:
        return {"profile_id": self.profile_id, "profile_version": self.profile_version,
                "prompts": [dict(vars(p)) for p in self.prompts],
                "existing_tools": list(self.existing_tools), "tool_policy": self.tool_policy,
                "learning_enabled": self.learning_enabled, "tools": [t.to_dict() for t in self.tools],
                "registered_tools": [t.to_dict() for t in self.registered_tools],
                "episode_id": self.episode_id, "home": self.home, "digest": self.digest}

    def binding(self, name: str) -> _FrozenTool | None:
        return next((t for t in self.tools if t.name == name), None)

    def registered_binding(self, name: str) -> _FrozenTool | None:
        return next((t for t in self.registered_tools if t.name == name), None)

    def permits(self, name: str) -> bool:
        policy = self.tool_policy
        allowed = policy.get("allowed")
        return ((allowed is None or name in allowed) and name not in policy.get("denied", [])
                and (self.learning_enabled or name not in _WRITES))


def freeze_execution(profile: ExecutionProfile | ExecutionSnapshot | None = None, *, extra_tools=(),
                     prompt_fragments=(), episode_id=None, home=None,
                     expected_digest: str | None = None) -> ExecutionSnapshot:
    """Validate and freeze submitted configuration without registering temporary tools."""
    from core.tools.registry import ToolRegistry
    from core.task_runner import validate_timeout
    registered_tools = None
    if isinstance(profile, ExecutionSnapshot):
        base = profile
        registered_tools = base.registered_tools
        base_policy = base.tool_policy
        if base.terminal_command_filter is not None:
            base_policy["terminal_command_filter"] = base.terminal_command_filter
        profile = ExecutionProfile(base.profile_id, base.profile_version, base.prompts,
                                   base.existing_tools, base_policy, base.learning_enabled)
        extra_tools = (*[ToolBinding(t.entry(), t.allowed_layers, t.version, t.timeout,
                                    json.loads(t.fallback_json)) for t in base.tools], *extra_tools)
        episode_id = base.episode_id if episode_id is None else episode_id
        home = base.home if home is None else home
    profile = profile or ExecutionProfile()
    if not profile.id or not profile.version:
        raise ValueError("profile id and version must be nonempty")
    prompts = tuple(PromptFragment(p.id, normalize_layer(p.layer), p.anchor, p.content)
                    for p in (*profile.prompts, *prompt_fragments))
    if len({p.id for p in prompts}) != len(prompts):
        raise ValueError("duplicate prompt fragment id")
    for p in prompts:
        if not p.id or p.layer not in _LAYERS or p.anchor not in {"system", "user"} or not isinstance(p.content, str):
            raise ValueError("invalid prompt fragment")
    registry = ToolRegistry()
    if registered_tools is None:
        from capability.tool_capability import _load_tool_config
        config = _load_tool_config()
        registered_tools = []
        with registry._lock:
            entries = list(registry._entries.values())
        for entry in entries:
            setting = config.get("tools", {}).get(entry.name, {})
            registered_tools.append(_FrozenTool(
                entry.name, _json(entry.schema), entry.handler,
                tuple(setting.get("allowlist", [])), "registered",
                validate_timeout(setting.get("timeout", config.get("default_timeout", 300))),
                _json(setting.get("fallback")), entry.tool_spec, entry.semantic_description,
                entry.sync, entry.force_sync, entry.execution, entry.toolset,
                entry.check_fn, entry.prepare_fn, entry.validate_args))
        registered_tools = tuple(sorted(registered_tools, key=lambda entry: entry.name))
    existing = tuple(profile.existing_tools)
    if len(set(existing)) != len(existing):
        raise ValueError("duplicate existing tool dependency")
    for name in existing:
        if registry.base_entry(name) is None:
            raise ValueError(f"existing tool '{name}' is not registered")
    tools = []
    seen = set()
    for b in extra_tools:
        e = b.entry
        if e.name in seen or e.name in _REPORTS or registry.base_entry(e.name) is not None:
            raise ValueError(f"duplicate or reserved tool '{e.name}'")
        layers = tuple(normalize_layer(layer) for layer in b.allowed_layers)
        if not e.name or not b.version or not layers or not set(layers) <= _LAYERS:
            raise ValueError("invalid tool binding name, version or layers")
        if not callable(e.handler) or e.execution not in {"auto", "main", "batch", "async"}:
            raise ValueError("invalid tool handler or execution policy")
        schema_json = _json(e.schema)
        if json.loads(schema_json).get("function", {}).get("name") != e.name:
            raise ValueError("tool schema name does not match binding")
        tools.append(_FrozenTool(e.name, schema_json, e.handler, layers, str(b.version),
                                 validate_timeout(b.timeout), _json(b.fallback), e.tool_spec,
                                 e.semantic_description, e.sync, e.force_sync, e.execution,
                                 e.toolset, e.check_fn, e.prepare_fn, e.validate_args))
        seen.add(e.name)
    policy = dict(profile.tool_policy or {})
    terminal_filter = policy.pop("terminal_command_filter", None)
    if terminal_filter is not None and not callable(terminal_filter):
        raise ValueError("terminal_command_filter must be callable")
    if terminal_filter is not None and not policy.get("terminal_filter_version"):
        raise ValueError("terminal filter requires terminal_filter_version for recovery")
    for key in ("allowed", "denied"):
        if key in policy and policy[key] is not None:
            policy[key] = sorted(set(policy[key]))
    if policy.get("workspace_root") is not None:
        policy["workspace_root"] = str(Path(policy["workspace_root"]).resolve())
    # Validate policy now rather than at delayed worker admission.
    AgentContext.from_policy(policy)
    learning = policy.get('learning')
    if learning is not None and (not isinstance(learning, dict)
            or set(learning) != {'pending_threshold'}
            or type(learning['pending_threshold']) is not int or learning['pending_threshold'] < 1):
        raise ValueError('learning requires a positive pending_threshold')
    cycle = policy.get("decision_cycle")
    if cycle is not None:
        if (not isinstance(cycle, dict) or set(cycle) - {"tool", "arguments", "mode"}
                or not isinstance(cycle.get("tool"), str) or not cycle["tool"]
                or not isinstance(cycle.get("arguments", {}), dict)
                or cycle.get("mode", "single_action") not in {"single_action", "node"}):
            raise ValueError("decision_cycle requires a tool name and argument selector")
    from core.query_context import validate_query_policy
    validate_query_policy(policy.get('query_context'))
    if policy.get('query_context') is not None and cycle is None:
        raise ValueError('query_context requires decision_cycle')
    completion = policy.get('cycle_completion')
    if completion is not None:
        if (cycle is None or not isinstance(completion, dict) or set(completion) != {'wait_tools'}
                or not isinstance(completion['wait_tools'], list)
                or any(not isinstance(name, str) or not name for name in completion['wait_tools'])):
            raise ValueError('cycle_completion requires decision_cycle and a wait_tools name list')
        policy['cycle_completion'] = {'wait_tools': sorted(set(completion['wait_tools']))}
    home = str(Path(home).resolve()) if home is not None else None
    values = {"profile_id": str(profile.id), "profile_version": str(profile.version),
              "prompts": [vars(p) for p in prompts], "existing_tools": list(existing),
              "tool_policy": policy, "learning_enabled": bool(profile.learning_enabled),
              "tools": [t.to_dict() for t in tools],
              "registered_tools": [t.to_dict() for t in registered_tools],
              "episode_id": episode_id, "home": home}
    digest = hashlib.sha256(_json(values).encode("utf-8")).hexdigest()
    if expected_digest is not None and expected_digest != digest:
        raise ValueError("execution configuration digest mismatch; rebind the original versions")
    return ExecutionSnapshot(str(profile.id), str(profile.version), prompts, existing, _json(policy),
                             bool(profile.learning_enabled), tuple(tools), episode_id, home,
                             digest, terminal_filter, registered_tools)


@dataclass(frozen=True)
class ExecutionScope:
    snapshot: ExecutionSnapshot
    context: AgentContext
    scene_enabled: bool = True
    decision_cycle: DecisionCycleState | None = field(default=None, repr=False, compare=False)
    action_boundary: Callable | None = field(default=None, repr=False, compare=False)
    finish_report: Callable | None = field(default=None, repr=False, compare=False)


_scope = ContextVar("task_execution_configuration", default=None)
_layer = ContextVar("task_execution_layer", default=None)
_scene_enabled = ContextVar("task_scene_enabled", default=True)


def current_execution() -> ExecutionSnapshot | None:
    scope = _scope.get()
    return scope.snapshot if scope else None


def capture_execution() -> ExecutionScope | None:
    """Retain snapshot, handlers and shared task budget for a queued/worker call."""
    scope = _scope.get()
    return (replace(scope, scene_enabled=_scene_enabled.get())
            if scope and scope.scene_enabled != _scene_enabled.get() else scope)


@contextmanager
def bind_execution(snapshot: ExecutionSnapshot | ExecutionScope | None, *, decision_cycle_id=None,
                   action_boundary=None, finish_report=None):
    """Bind a task or captured worker scope and restore the caller in finally."""
    if isinstance(snapshot, ExecutionSnapshot):
        policy = decision_cycle_policy(snapshot)
        snapshot = ExecutionScope(snapshot, AgentContext.from_policy(snapshot.tool_policy) or AgentContext(),
                                  decision_cycle=DecisionCycleState(policy, decision_cycle_id) if policy else None,
                                  action_boundary=action_boundary, finish_report=finish_report)
    elif snapshot is not None and (action_boundary is not None or finish_report is not None):
        snapshot = replace(snapshot, action_boundary=action_boundary or snapshot.action_boundary,
                           finish_report=finish_report or snapshot.finish_report)
    token = _scope.set(snapshot)
    scene_token = _scene_enabled.set(snapshot.scene_enabled if snapshot else True)
    try:
        yield snapshot
    finally:
        _scene_enabled.reset(scene_token)
        _scope.reset(token)


@contextmanager
def bind_execution_layer(layer: str):
    token = _layer.set(normalize_layer(layer))
    try:
        yield
    finally:
        _layer.reset(token)


@contextmanager
def independent_scene():
    """Independent subagents retain data identity but omit main-chain scene policy."""
    token = _scene_enabled.set(False)
    try:
        yield
    finally:
        _scene_enabled.reset(token)


def current_layer() -> str | None:
    return _layer.get()


def current_decision_cycle() -> DecisionCycleState | None:
    """Return the root's shared boundary even inside independent scene workers."""
    scope = _scope.get()
    return scope.decision_cycle if scope else None


def scene_execution() -> ExecutionSnapshot | None:
    return current_execution() if _scene_enabled.get() else None


def effective_agent_context(default=None):
    scope = _scope.get()
    return scope.context if scope and _scene_enabled.get() else default


def append_prompt_fragments(system: str, user, layer: str):
    """Append scoped fragments once at the shared decide/model-loop boundary."""
    snapshot = scene_execution()
    if snapshot is None:
        return system, user
    selected = [p for p in snapshot.prompts if p.layer == normalize_layer(layer)]
    suffixes = {anchor: "".join(f"\n\n[场景片段 {p.id}]\n{p.content}"
                              for p in selected if p.anchor == anchor)
                for anchor in ("system", "user")}
    system += suffixes["system"]
    if isinstance(user, list):
        user = [*user, *([{"type": "text", "text": suffixes["user"]}] if suffixes["user"] else [])]
    else:
        user += suffixes["user"]
    return system, user


def execution_home() -> Path | None:
    snapshot = current_execution()
    return Path(snapshot.home) if snapshot and snapshot.home else None


def execution_workspace() -> Path | None:
    snapshot = current_execution()
    if snapshot is None:
        return None
    root = snapshot.tool_policy.get("workspace_root")
    return Path(root) if root else None


def execution_terminal_filter(default=None):
    snapshot = current_execution()
    return snapshot.terminal_command_filter if snapshot else default
