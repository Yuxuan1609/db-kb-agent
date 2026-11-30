"""Unified tool registration — single mount point for core tools and plugins."""
from __future__ import annotations


def register_all_tools(registry):
    """Register all core foundation tools and mounted plugin tools."""
    from core.tools.terminal_tool import register_terminal_tool
    from core.tools.web_fetch_tool import register_web_fetch
    from core.tools.file_tools import (
        register_read_file,
        register_write_file,
        register_grep,
        register_edit,
    )
    from core.tools.ask_user_tool import register_ask_user_tool
    from core.tools.async_tools import register_async_tools
    from core.tools.sysinfo_tool import register_sysinfo_tool
    from core.tools.time_tools import register_time_tools
    from core.tools.custom_subagent import register_custom_subagent
    from core.tools.sub_registry import sub_registry
    from core.plugin_registry import mount_plugin_tools

    register_terminal_tool(registry)
    register_web_fetch(registry)
    register_read_file(registry)
    register_write_file(registry)
    register_grep(registry)
    register_edit(registry)
    register_ask_user_tool(registry)
    register_async_tools(registry)
    register_sysinfo_tool(registry)
    register_time_tools(registry)
    register_custom_subagent(registry)

    # Mount plugin tools simultaneously to main registry and sub_registry
    mount_plugin_tools(registry, sub_registry)
