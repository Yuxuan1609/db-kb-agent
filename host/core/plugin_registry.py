"""Plugin Registry — unified mount point for host extensions (e.g., db_kb).

Plugins can register:
1. Tools mounted simultaneously onto `main` ToolRegistry (for L1) and `sub_registry` (for custom_subagent).
2. Dynamic prompt/context providers injected into L1 and/or SubAgent prompts.
3. FastAPI routers mounted onto the Web UI backend (for dedicated plugin UI panels).
"""
from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


@dataclass
class PluginSpec:
    name: str
    description: str = ""
    mount_tools: Callable[[Any, Any], list[str]] | None = None
    prompt_hook: Callable[[str], str] | None = None
    mount_web: Callable[[Any], None] | None = None
    tool_names: list[str] = field(default_factory=list)


_registered_plugins: dict[str, PluginSpec] = {}
_mounted_tool_names: set[str] = set()


def register_plugin(spec: PluginSpec) -> None:
    """Register a plugin specification with the host runtime."""
    _registered_plugins[spec.name] = spec


def get_registered_plugins() -> dict[str, PluginSpec]:
    return dict(_registered_plugins)


def get_plugin_tool_names() -> set[str]:
    """Return tool names registered by all mounted plugins (visible to L1 and SubAgent)."""
    return set(_mounted_tool_names)


def load_configured_plugins() -> None:
    """Import plugins listed under `plugins:` in config.yaml."""
    from core.config_loader import get_section
    names = get_section("plugins", default=[]) or []
    for name in names:
        mod_name = name if "." in name else f"plugins.{name}"
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "setup_plugin"):
                mod.setup_plugin()
        except Exception:
            logger.exception("Failed to load plugin %s", mod_name)


def mount_plugin_tools(main_registry, sub_registry) -> set[str]:
    """Mount tools from all registered plugins into both main and sub registries."""
    load_configured_plugins()
    mounted: set[str] = set()
    for name, spec in _registered_plugins.items():
        if spec.mount_tools is None:
            continue
        try:
            names = spec.mount_tools(main_registry, sub_registry) or []
            spec.tool_names = list(names)
            mounted.update(names)
            logger.info("[plugin:%s] mounted tools: %s", name, ", ".join(names) or "(none)")
        except Exception:
            logger.exception("Failed mounting tools for plugin %s", name)
    _mounted_tool_names.update(mounted)
    return set(_mounted_tool_names)


def collect_plugin_prompt_context(session_id: str = "") -> str:
    """Collect dynamic context snippets from all active plugins."""
    parts: list[str] = []
    for name, spec in _registered_plugins.items():
        if spec.prompt_hook is None:
            continue
        try:
            text = spec.prompt_hook(session_id)
            if text and text.strip():
                parts.append(text.strip())
        except Exception:
            logger.warning("Plugin prompt_hook failed for %s", name, exc_info=True)
    return "\n\n".join(parts)


def mount_plugin_web_routes(app) -> None:
    """Mount FastAPI routes from all registered plugins."""
    load_configured_plugins()
    for name, spec in _registered_plugins.items():
        if spec.mount_web is None:
            continue
        try:
            spec.mount_web(app)
            logger.info("[plugin:%s] mounted web routes", name)
        except Exception:
            logger.exception("Failed mounting web routes for plugin %s", name)
