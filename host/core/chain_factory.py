"""Shared chain factory — builds the single-layer L1 orchestrator and mounts tools."""
from __future__ import annotations
import logging
from pathlib import Path


def build_default_chain(data_root: Path | None = None, auxiliary_llm=None,
                        seed: bool = False, env=None, layer_llms=None, *,
                        data_dir: Path | None = None):
    """Build L1 orchestrator chain and mount core + plugin tools."""
    from core.layers import build_chain as _build

    if data_root is None:
        data_root = Path(__file__).resolve().parent.parent

    data_dir = Path(data_dir) if data_dir is not None else data_root / "data"
    data_path = data_dir / "cognitive"
    data_path.mkdir(parents=True, exist_ok=True)

    chain = _build(auxiliary_llm=auxiliary_llm, layer_llms=layer_llms)
    _mount_tools(chain, data_dir)

    terminal_filter = None
    if env is not None:
        from core.agent_context import AgentContext
        policy = getattr(env, "tool_policy", None)
        ctx = AgentContext.from_policy(policy)
        if ctx is not None:
            for layer in _iter_layers(chain):
                if layer._agent:
                    layer._agent.set_context(ctx)
        terminal_filter = policy.get("terminal_command_filter") if policy else None
    from core.tools.terminal_tool import set_command_filter
    set_command_filter(terminal_filter)

    return chain


def _mount_tools(chain, data_dir: Path, catalog=None):
    """Register all core & plugin tools and attach LayerInjector to L1."""
    from core.tools import register_all_tools
    from core.tools.registry import ToolRegistry
    from capability.tool_capability import ToolCapability
    from capability import CapabilityRegistry
    from capability.layer_injector import LayerInjector

    registry = ToolRegistry()
    register_all_tools(registry)

    cap_registry = CapabilityRegistry()
    cap_registry.register(ToolCapability(registry))

    injector = LayerInjector(cap_registry)
    for layer in _iter_layers(chain):
        if layer._agent is not None:
            layer._agent.set_injector(injector)
            tool_names = [t["function"]["name"] for t in injector.get_tools_for_layer(layer.name)]
            logging.getLogger("chain_factory").info(
                "[%s] tools: %s", layer.name, ", ".join(tool_names) if tool_names else "(none)"
            )


def _iter_layers(root):
    """Walk the chain downward from root."""
    node = root
    while node is not None:
        yield node
        node = node._downstream
