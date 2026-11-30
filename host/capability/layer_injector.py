from __future__ import annotations
import json
import logging

from capability import CapabilityRegistry, CapabilityResult

logger = logging.getLogger(__name__)


class LayerInjector:
    """Inject capability schemas into layer Agent LLM calls and handle results.

    Live layer loops use get_tools_for_layer and execute_tool_call.
    """

    def __init__(self, registry: CapabilityRegistry):
        self._registry = registry

    # ── schema injection ────────────────────────────────────────────────

    def get_tools_for_layer(self, layer: str) -> list[dict]:
        """Return all tool schemas visible to the given layer.

        Reads per-layer schemas from the registered ToolCapability.
        """
        tools: list[dict] = []

        tool_cap = self._registry.get("tool")
        if tool_cap is not None and tool_cap.is_visible_to(layer):
            tools.extend(tool_cap.get_schemas_by_layer(layer))

        return tools

    # ── single tool call execution (for _call_llm multi-turn loop) ───

    def prepare_tool_call(self, layer: str, name: str, raw_args: str | dict):
        """Reserve a tool-specific lease before submitting an execution to the pool."""
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        tool_cap = self._registry.get("tool")
        if tool_cap is None:
            raise ValueError("tool capability unavailable")
        return tool_cap.prepare_call(layer, name, args)

    def execute_tool_call(self, layer: str, name: str,
                          raw_args: str | dict) -> CapabilityResult:
        """Execute a single tool call during _call_llm's multi-turn loop.

        Three failure branches:
          Type 4 — tool name unknown → error + available tools list
          Type 2 — invalid JSON arguments → error + retry hint
          Type 3 — execution exception → error + fallback config (retry/degrade/default)

        Args:
            layer: Calling layer.
            name: Function name from LLM tool_call.
            raw_args: JSON string or dict of function arguments.

        Returns:
            CapabilityResult with optional fallback dict on failure.
        """
        # Parse arguments
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                tool_cap = self._registry.get("tool")
                entry = tool_cap._registry.resolve_entry(name, layer) if tool_cap else None
                return CapabilityResult(
                    capability_name=name, layer=layer, success=False,
                    error=f"Invalid JSON arguments: {raw_args[:100]}",
                    data=({"error": f"Invalid JSON arguments: {raw_args[:100]}",
                           "error_code": "invalid_argument", "argument": "$"}
                          if entry and entry.validate_args else None),
                    fallback={
                        "retry": "请修正 JSON 格式后重试",
                        "default": "参数格式无效，请检查后重试",
                    },
                )
        else:
            args = raw_args

        result = self._registry.invoke("tool", layer, {"name": name, "args": args})

        # Type 3: enrich with default fallback if not already set
        if not result.success and result.fallback is None:
            return CapabilityResult(
                capability_name=result.capability_name,
                layer=result.layer,
                success=False,
                error=result.error,
                data=result.data,
                fallback={
                    "default": "该工具暂时不可用，请尝试其他可用工具或调整查询方式重试",
                },
            )

        return result
