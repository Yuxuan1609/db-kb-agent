"""Stable public entry points for versioned higher-order Catalog queries."""
from __future__ import annotations

# Private re-exports keep proof adapters importable during the v2 transition.
from .query_trace import _exact_view, _trace_rows


def _execute_v2(tool, assets, arguments, *, internal=None):
    from .query_contracts import QueryError, error_result, normalize
    try:
        query = normalize(tool, assets, arguments)
        if tool == "db_kb_search":
            from .asset_search import run
        elif tool == "db_kb_inspect_script":
            from .script_locator import run
        else:
            from .lineage_context import run
        return run(assets, **query, **(internal or {}))
    except (QueryError, ValueError, KeyError, OSError, TimeoutError) as exc:
        cap = arguments.get("max_output_chars", 12000)
        if type(cap) is not int or not 2000 <= cap <= 48000:
            cap = 12000
        return error_result(exc, cap)


def search(assets, query=None, **arguments):
    if query is not None:
        arguments["query"] = query
    return _execute_v2("db_kb_search", assets, arguments)


def inspect_script(assets, script_id=None, **arguments):
    if script_id is not None:
        arguments["script_id"] = script_id
    return _execute_v2("db_kb_inspect_script", assets, arguments)


def get_lineage_context(assets, target=None, **arguments):
    from .query_contracts import QueryError, error_result
    if target is not None:
        arguments["target"] = target
    internal = {key: arguments.pop(key) for key in
                ("max_nodes", "max_edges", "max_paths", "max_states", "max_internal_records")
                if key in arguments}
    if any(type(value) is not int or value < 1 for value in internal.values()):
        return error_result(QueryError("invalid_arguments", "Internal graph budgets must be positive integers"))
    return _execute_v2("db_kb_get_lineage_context", assets, arguments, internal=internal)
