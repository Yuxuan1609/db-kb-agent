from __future__ import annotations
import json
import yaml
from pathlib import Path

from capability import Capability, CapabilityResult
from core.checkpoint import SuspendSignal
from core.llm_client import LLMUnavailable
from core.session import get_task_context

_TOOL_CONFIG: dict | None = None
_TOOL_CONFIG_PATH = Path(__file__).parent.parent / "config" / "tools.yaml"


def _load_tool_config() -> dict:
    global _TOOL_CONFIG
    if _TOOL_CONFIG is None:
        try:
            with open(_TOOL_CONFIG_PATH, encoding="utf-8") as f:
                _TOOL_CONFIG = yaml.safe_load(f)
        except (FileNotFoundError, yaml.YAMLError) as e:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to load %s: %s. Using empty config.", _TOOL_CONFIG_PATH, e
            )
            _TOOL_CONFIG = {}
    if _TOOL_CONFIG is None:
        _TOOL_CONFIG = {}
    return _TOOL_CONFIG


def _load_fallback_config(name: str) -> dict | None:
    from core.execution_context import scene_execution
    snapshot = scene_execution()
    binding = (snapshot.binding(name) or snapshot.registered_binding(name)) if snapshot else None
    if binding:
        return json.loads(binding.fallback_json)
    cfg = _load_tool_config()
    tool = cfg.get("tools", {}).get(name)
    if tool:
        return tool.get("fallback")
    return None


def _get_tool_timeout(name: str) -> int:
    if name == "ask_user":
        from core.web_qa import settings
        qa = settings()
        if qa["enabled"]:
            return qa["timeout"]
    from core.execution_context import scene_execution
    snapshot = scene_execution()
    binding = (snapshot.binding(name) or snapshot.registered_binding(name)) if snapshot else None
    if binding and binding.timeout is not None:
        return binding.timeout
    cfg = _load_tool_config()
    default = cfg.get("default_timeout", 300)
    return cfg.get("tools", {}).get(name, {}).get("timeout", default)


def _get_allowlist() -> dict[str, set[str]]:
    cfg = _load_tool_config()
    allowlist: dict[str, set[str]] = {}
    for name, tool in cfg.get("tools", {}).items():
        for layer in tool.get("allowlist", []):
            allowlist.setdefault(layer, set()).add(name)
    return allowlist


class ToolCapability(Capability):
    """Wraps ToolRegistry as a Capability with per-layer access control.

    Access control granularity: per-tool per-layer.
    Config loaded from config/tools.yaml.
    """

    name = "tool"

    def __init__(self, registry, allowlist: dict[str, set[str]] | None = None):
        self._registry = registry
        self._allowlist = _get_allowlist() if allowlist is None else allowlist

    # ── Capability ABC ──────────────────────────────────────────────

    def is_visible_to(self, layer: str) -> bool:
        return bool(self.allowed_tools(layer))

    def get_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": "tool_dispatch",
                "description": (
                    "Dispatch a tool call to the registered tool. "
                    "Available tools differ by layer."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name of the tool to call",
                        },
                        "args": {
                            "type": "object",
                            "description": "Arguments to pass to the tool",
                        },
                    },
                    "required": ["name"],
                },
            },
        }

    def prepare_call(self, layer: str, name: str, args: dict):
        """Validate permission and timeout before reserving an optional tool lease."""
        if name not in self.allowed_tools(layer):
            raise ValueError(f"Tool '{name}' not allowed for layer '{layer}'")
        from core.task_runner import validate_timeout
        from core.execution_context import bind_execution_layer
        with bind_execution_layer(layer):
            entry = self._registry.resolve_entry(name)
            if entry and entry.validate_args:
                from core.tools.contracts import validate_arguments
                validate_arguments(entry.schema, args)
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            validate_timeout(args.get("timeout", _get_tool_timeout(name)))
            return self._registry.prepare_call(name, args)

    def invoke(self, layer: str, args: dict, timeout: int | None = None) -> CapabilityResult:
        tool_name = args.get("name", "")
        tool_args = args.get("args", {})

        allowed = self.allowed_tools(layer)
        if tool_name not in allowed:
            entry = self._registry.resolve_entry(tool_name, layer) or self._registry.base_entry(tool_name)
            error = f"Tool '{tool_name}' not allowed for layer '{layer}'"
            return CapabilityResult(
                capability_name="tool", layer=layer, success=False,
                error=error,
                data={"error": error, "error_code": "permission_denied"} if entry and entry.validate_args else None,
            )

        # Priority: LLM arg.timeout > dispatch timeout > config timeout
        arg_timeout = tool_args.get("timeout") if isinstance(tool_args, dict) else None
        if arg_timeout is not None:
            effective_timeout = arg_timeout
        elif timeout is not None:
            effective_timeout = timeout
        else:
            effective_timeout = _get_tool_timeout(tool_name)

        prepared, owned, success = self._registry.active_call(tool_name, tool_args), False, False
        try:
            from core.checkpoint import execution_scope, pause_controller
            from core.task_runner import validate_timeout, result_error
            effective_timeout = validate_timeout(effective_timeout)
            if prepared is None:
                prepared = self.prepare_call(layer, tool_name, tool_args)
                owned = prepared is not None
            from contextlib import nullcontext
            from core.execution_context import bind_execution_layer
            with (prepared.bind() if prepared else nullcontext()), execution_scope(timeout=effective_timeout), bind_execution_layer(layer):
                pause_controller.check(get_task_context()[1])
                raw = self._registry.dispatch(tool_name, tool_args, timeout=effective_timeout)
                from core.execution_context import current_decision_cycle
                cycle = current_decision_cycle()
                if not (cycle and cycle.closed):
                    pause_controller.check(get_task_context()[1])
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = {"raw": raw}
            else:
                parsed = raw
            error = result_error(parsed)
            success = not bool(error)
            return CapabilityResult(
                capability_name="tool", layer=layer, success=not bool(error), error=error,
                data=parsed if isinstance(parsed, dict) else {"result": parsed},
                fallback=_build_fallback(cfg) if error and (cfg := _load_fallback_config(tool_name)) else None,
            )

        except (SuspendSignal, LLMUnavailable):
            raise
        except Exception as e:
            cfg = _load_fallback_config(tool_name)
            fb = _build_fallback(cfg) if cfg else None
            entry = self._registry.resolve_entry(tool_name, layer)
            data = None
            if entry and entry.validate_args:
                from core.tools.contracts import error_payload, ToolArgumentError
                if isinstance(e, ValueError) and not isinstance(e, ToolArgumentError):
                    e = ToolArgumentError(str(e))
                data = error_payload(e)
            from core.execution_context import current_decision_cycle
            cycle = current_decision_cycle()
            if cycle and cycle.claim(tool_name, tool_args):
                data = {**(data or {"error": str(e)}), "execution_status": "not_sent"}
                cycle.finish(data)
            return CapabilityResult(
                capability_name="tool", layer=layer, success=False,
                error=str(e), fallback=fb, data=data,
            )
        finally:
            if owned:
                prepared.finish(success)

    # ── public helpers ──────────────────────────────────────────────

    def get_schemas_by_layer(self, layer: str) -> list[dict]:
        """Return per-tool OpenAI function-calling schemas for the given layer.

        Unlike get_schema() which returns a single meta-schema, this returns
        individual tool schemas for direct injection into LLM tools parameter.
        Each schema includes an optional 'timeout' parameter.
        """
        allowed = self.allowed_tools(layer)
        import copy
        from core.execution_context import bind_execution_layer
        with bind_execution_layer(layer):
            schemas = copy.deepcopy(self._registry.get_definitions(requested=allowed))
        for s in schemas:
            params = s.get("function", {}).get("parameters", {}).get("properties", {})
            if "timeout" not in params:
                name = s.get("function", {}).get("name", "")
                default_timeout = _get_tool_timeout(name)
                params["timeout"] = {
                    "type": "integer",
                    "description": f"Optional timeout in seconds (default: {default_timeout})",
                }
        return schemas

    def allowed_tools(self, layer: str) -> set[str]:
        from core.execution_context import scene_execution, normalize_layer
        from core.plugin_registry import get_plugin_tool_names
        layer = normalize_layer(layer)
        allowed = set(self._allowlist.get(layer, set()))
        if layer == "l1":
            allowed.update(get_plugin_tool_names())
        snapshot = scene_execution() if self._registry._name == "main" else None
        if snapshot:
            allowed.update(t.name for t in snapshot.tools if layer in t.allowed_layers)
        return {name for name in allowed if self._registry.resolve_entry(name, layer) is not None}


def _build_fallback(cfg: dict) -> dict:
    fb: dict = {}
    if cfg.get("max_retries", 0) > 0:
        fb["retry"] = f"可重试最多 {cfg['max_retries']} 次"
    degrades = cfg.get("degrade", [])
    if degrades:
        fb["degrade"] = degrades
    fb["default"] = "该工具暂时不可用，请尝试其他可用工具或调整查询方式重试"
    return fb
