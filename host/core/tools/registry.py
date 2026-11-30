from __future__ import annotations
import json
import threading
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable

from core.checkpoint import SuspendSignal
from core.llm_client import LLMUnavailable

_active_call = ContextVar("prepared_tool_call", default=None)


class PreparedCall:
    """In-process execution lease; finish exactly once after actual task exit."""

    def __init__(self, state=None, on_finish=None):
        self.state = state
        self._on_finish = on_finish
        self._lock = threading.Lock()
        self._finished = False
        self.key = None

    @contextmanager
    def bind(self):
        token = _active_call.set(self)
        try:
            yield self
        finally:
            _active_call.reset(token)

    def finish(self, success: bool):
        with self._lock:
            if self._finished:
                return
            self._finished = True
        if self._on_finish:
            try:
                self._on_finish(success)
            except Exception:
                logging.getLogger(__name__).exception("tool lease release failed")


@dataclass
class ToolEntry:
    name: str
    schema: dict
    handler: Callable
    tool_spec: str = "primary"
    semantic_description: str = ""
    sync: bool = True
    force_sync: bool = False
    execution: str = "auto"
    check_fn: Callable | None = None
    toolset: str = "core"
    prepare_fn: Callable | None = None
    validate_args: bool = False


class ToolRegistry:
    """Thread-safe named tool registry. ToolRegistry() is "main"; ToolRegistry("sub") is isolated."""
    _instances: dict[str, ToolRegistry] = {}
    _lock = threading.RLock()

    def __new__(cls, name: str = "main"):
        if name not in cls._instances:
            with cls._lock:
                if name not in cls._instances:
                    inst = super().__new__(cls)
                    inst._entries = {}
                    inst._enabled_secondary = {}
                    inst._name = name
                    cls._instances[name] = inst
        return cls._instances[name]

    def __init__(self, name: str = "main"):
        self._name = name

    def _session_key(self) -> str:
        from core.session import get_task_context
        session_id, _ = get_task_context()
        if session_id:
            return session_id
        return f"_thread:{threading.get_ident()}"

    def enable_secondary(self, names: list[str]) -> int:
        """Add secondary tool names to current session's enabled set.

        Returns count of names that correspond to actually-registered secondary tools.
        """
        key = self._session_key()
        with self._lock:
            valid = {entry.name for entry in self.effective_entries() if entry.tool_spec == "secondary"}
            wanted = set(names) & valid
            enabled = self._enabled_secondary.setdefault(key, set())
            enabled |= wanted
            return len(wanted)

    def clear_secondary(self) -> None:
        """Clear current session's enabled secondary set."""
        key = self._session_key()
        with self._lock:
            s = self._enabled_secondary.get(key)
            if s is not None:
                s.clear()

    def clear_secondary_session(self, session_id: str) -> None:
        """Clear a specific session's enabled secondary set (session close)."""
        with self._lock:
            s = self._enabled_secondary.pop(session_id, None)
            if s is not None:
                s.clear()

    def register(self, name: str, schema: dict, handler: Callable,
                 check_fn: Callable | None = None, toolset: str = "core",
                 override: bool = False, sync: bool = True,
                 force_sync: bool = False,
                 execution: str = "auto",
                 tool_spec: str = "primary",
                 semantic_description: str = "", prepare_fn: Callable | None = None,
                 validate_args: bool = False):
        if validate_args:
            from core.tools.contracts import contract_schema
            schema = contract_schema(schema)
        with self._lock:
            existing = self._entries.get(name)
            if existing and existing.toolset != toolset and not override:
                raise ValueError(
                    f"Tool '{name}' already registered from toolset "
                    f"'{existing.toolset}' (attempted from '{toolset}')"
                )
            tool = ToolEntry(
                name=name, schema=schema, handler=handler,
                sync=sync, force_sync=force_sync, execution=execution,
                check_fn=check_fn, toolset=toolset,
                tool_spec=tool_spec,
                semantic_description=semantic_description,
                prepare_fn=prepare_fn,
                validate_args=validate_args,
            )
            self._entries[name] = tool

    def get_definitions(self, requested: set[str] | None = None) -> list[dict]:
        key = self._session_key()
        with self._lock:
            enabled = set(self._enabled_secondary.get(key, ()))
            entries = self.effective_entries()
            if requested is not None:
                entries = [e for e in entries if e.name in requested]
            return [
                e.schema for e in entries
                if not (e.tool_spec == "secondary" and e.name not in enabled)
            ]

    def base_entry(self, name: str) -> ToolEntry | None:
        """Read a registered definition without consulting a task scope."""
        with self._lock:
            return self._entries.get(name)

    def resolve_entry(self, name: str, layer: str | None = None) -> ToolEntry | None:
        """Resolve one effective definition; sub registries never expose scene bindings."""
        from core.execution_context import current_execution, scene_execution, current_layer, normalize_layer, _WRITES
        snapshot = current_execution()
        if snapshot and not snapshot.learning_enabled and name in _WRITES:
            return None
        snapshot = scene_execution() if self._name == "main" else None
        if snapshot and not snapshot.permits(name):
            return None
        binding = snapshot.binding(name) if snapshot else None
        if binding:
            layer = normalize_layer(layer or current_layer())
            entry = binding.entry() if layer in binding.allowed_layers else None
        elif snapshot:
            frozen = snapshot.registered_binding(name)
            entry = frozen.entry() if frozen else None
        else:
            entry = self.base_entry(name)
        return entry if entry and (entry.check_fn is None or entry.check_fn()) else None

    def effective_entries(self, layer: str | None = None) -> list[ToolEntry]:
        """Enumerate definitions through the same scope-aware resolver as dispatch."""
        from core.execution_context import scene_execution
        with self._lock:
            names = list(self._entries)
        snapshot = scene_execution() if self._name == "main" else None
        if snapshot:
            names = [t.name for t in (*snapshot.registered_tools, *snapshot.tools)]
        return [entry for name in names if (entry := self.resolve_entry(name, layer)) is not None]

    def prepare_call(self, name: str, args: dict, context: dict | None = None):
        """Validate opted-in schemas before queueing and reserve an optional lease."""
        entry = self.resolve_entry(name)
        if entry is not None and entry.validate_args:
            from core.tools.contracts import validate_arguments
            validate_arguments(entry.schema, args)
        if entry is None or entry.prepare_fn is None:
            return None
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be an object")
        from core.task_runner import validate_timeout
        validate_timeout(args.get("timeout"))
        prepared = entry.prepare_fn(args, context or {})
        prepared.key = (self._name, name, args.copy())
        return prepared

    def active_call(self, name: str, args: dict):
        prepared = _active_call.get()
        return prepared if prepared and prepared.key == (self._name, name, args) else None

    def dispatch(self, name: str, args: dict, context: dict | None = None,
                 timeout: int | None = None) -> str:
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        if cycle and cycle.closed:
            return json.dumps({"error": "Decision cycle has ended; call not executed",
                               "error_code": "decision_cycle_closed", "execution_status": "not_sent"})
        entry = self.resolve_entry(name)
        if entry is None:
            return json.dumps({"error": f"Tool '{name}' not found"})
        prepared, owned, success = self.active_call(name, args), False, False
        claimed = False
        try:
            from core.checkpoint import pause_controller
            from core.session import get_task_context
            pause_controller.check(get_task_context()[1])
            if prepared is None:
                prepared = self.prepare_call(name, args, context)
                owned = prepared is not None
            kwargs = {"args": args}
            if prepared is not None:
                kwargs["prepared_call"] = prepared
            if context is not None:
                kwargs["context"] = context
            if timeout is not None:
                kwargs["timeout"] = timeout
            if entry.validate_args:
                if "timeout" in args:
                    kwargs["timeout"] = args["timeout"]
                if "timeout" in kwargs:
                    from core.task_runner import validate_timeout
                    from core.tools.contracts import ToolArgumentError
                    try:
                        kwargs["timeout"] = validate_timeout(kwargs["timeout"])
                    except ValueError as exc:
                        raise ToolArgumentError(str(exc), argument="$.timeout") from exc
            if cycle and cycle.matches(name, args):
                claimed = cycle.claim(name, args)
                if not claimed:
                    return json.dumps({"error": "Decision cycle action already claimed; call not executed",
                                       "error_code": "decision_cycle_closed", "execution_status": "not_sent"})
            result = entry.handler(**kwargs)
            if claimed:
                cycle.finish(result)
            else:
                pause_controller.check(get_task_context()[1])
            from core.task_runner import result_error
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (ValueError, TypeError):
                parsed = result
            success = not bool(result_error(parsed))
            if entry.validate_args and not success:
                parsed = dict(parsed) if isinstance(parsed, dict) else {"error": result_error(parsed)}
                parsed.setdefault("error", result_error(parsed))
                parsed.setdefault("error_code", "execution_failed")
                return json.dumps(parsed, ensure_ascii=False)
            if isinstance(result, str):
                return result
            return json.dumps(result)
        except (SuspendSignal, LLMUnavailable):
            raise  # control exceptions must reach the task boundary
        except Exception as e:
            if entry.validate_args:
                from core.tools.contracts import error_payload
                payload = error_payload(e)
            else:
                payload = {"error": str(e)}
            if cycle and cycle.matches(name, args) and not claimed:
                claimed = cycle.claim(name, args)
            if claimed:
                cycle.finish(payload)
            return json.dumps(payload, ensure_ascii=False)
        finally:
            if owned:
                prepared.finish(success)

    def deregister(self, name: str):
        with self._lock:
            self._entries.pop(name, None)

    def clear(self):
        """Reset all entries and secondary enabled sets. For testing only."""
        with self._lock:
            self._entries.clear()
            self._enabled_secondary.clear()


def resolve_execution(entry: ToolEntry | None, raw_args: dict) -> str:
    """Resolve per-call execution policy: main | batch | async.

    execution="main"/"batch"/"async" is a hard declaration (agent sync=
    cannot override main). "auto" keeps the historical force_sync / sync
    default: sync → batch, async → async.
    """
    if entry is not None and entry.execution in ("main", "batch", "async"):
        return entry.execution
    if entry is not None and entry.force_sync:
        return "batch"
    default_sync = entry.sync if entry is not None else True
    is_sync = raw_args.get("sync", default_sync) if isinstance(raw_args, dict) else default_sync
    return "batch" if is_sync else "async"
