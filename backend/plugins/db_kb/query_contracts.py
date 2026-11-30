"""Canonical higher-order query contracts, migration and bounded JSON envelopes."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import time

from core.tools.contracts import ToolArgumentError, validate_arguments
from .logical_assets import resolve_text

CONTRACT_VERSION = "db-kb-query/2"
_NAMES = {"db_kb_inspect_script": "inspect", "db_kb_search": "search",
          "db_kb_get_lineage_context": "lineage"}
_SCHEMA = json.loads(Path(__file__).with_suffix(".schema.json").read_text(encoding="utf-8"))


class QueryError(ValueError):
    def __init__(self, code, message, details=None, recovery=None):
        super().__init__(message)
        self.code, self.details, self.recovery = code, details or {}, recovery or []


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def canonical_schema(tool):
    return deepcopy(_SCHEMA["$defs"][_NAMES[tool]])


_PARAM_HINTS = {
    "db_kb_search": {
        "query": "必填检索词。支持正则OR(如'A|B')或空格分隔多子模式(如'词1 词2'，覆盖更多子模式的资产排序靠前)。",
        "query_mode": "'regex'(默认)或'literal'(整串字面匹配)。",
        "domain_ids": "限定业务域ID数组。",
        "asset_kinds": "限定资产类型：['domain','node','edge','text','script']。",
        "search_scopes": "限定部位：['identity','definition','fields','claims','body','script_code']。",
        "context_lines": "命中行前后展示的上下文行数(0-5，默认1)。",
        "max_matches_per_asset": "单资产最多展示的命中数(1-10，默认3)。",
        "asset_ref": "单资产命中续查锚点{'kind','id'}（配合match_offset）。",
    },
    "db_kb_inspect_script": {
        "scripts": "1-5个script_id或version_id列表，支持多脚本/多版本并排解析对比（优先于旧script_id）。",
        "target_node": "按目标节点ID/表名自动提取关联脚本并定位读写该表的逻辑块。",
        "construct_types": "语法构造过滤：['step_outline'(全脚本步骤大纲),'write_statement','subquery_cte','join_relation','window_dedup'(窗口/去重),'filter_where','case_when_rule','field_projection']。",
        "write_target": "按写入目标表定位逻辑块。",
        "read_source": "按FROM/JOIN读取源表定位逻辑块。",
        "target_field": "按输出/衍生目标字段名定位逻辑块。",
        "source_field": "按参与计算/过滤/关联的源字段名定位逻辑块。",
        "selector_mode": "'identifier'(默认精确标识符)或'regex'(表名/字段名正则匹配)。",
    },
    "db_kb_get_lineage_context": {
        "targets": "1-5个种子节点列表（支持node_id、FQN、短名及带YYYYMMDD/YYYYMM日期后缀的物理表名，优先于旧target）。",
        "direction": "'both'(默认上下游)、'upstream'、'downstream'或'between'(提取多种子或至to_target的连通子图与路径)。",
        "max_hops": "最大关系跳数(0-5，默认2)。",
        "to_target": "终点/对端节点；自动双向检测连通路径并在pair_results/paths内嵌exact_trace_status实证状态。",
        "field_filter": "按字段名正则匹配边上的字段映射。",
        "include_pipeline_steps": "设为true时展开temp_pipeline内部步骤索引。",
        "section": "视图：'graph'(默认局部拓扑图)、'paths'、'pairs'、'steps'或exact_trace明细。",
    },
}


def compatibility_schema(tool):
    """Admit known legacy fields so their explicit recovery adapter is reachable."""
    params = canonical_schema(tool)
    params.pop("allOf", None)
    params.pop("anyOf", None)
    props = params["properties"]
    for key, desc in _PARAM_HINTS.get(tool, {}).items():
        if key in props:
            props[key]["description"] = desc
    string = {"type": "string", "minLength": 1}
    legacy_read_note = "已废弃旧行窗口参数（调用会报legacy_read_parameters错误）；请改用read_file/grep读取原文，或用scripts/target_node+construct_types做逻辑定位。"
    if tool == "db_kb_inspect_script":
        for key in ("script_id", "text_id", "target", "version_id"):
            props[key] = {**string, "deprecated": True, "description": "兼容旧单值别名；优先使用scripts或target_node。"}
        props["keyword"] = {**string, "deprecated": True, "description": legacy_read_note}
        for key, lower, upper in (("start_line", 1, None), ("line_limit", 1, 200),
                                  ("column_offset", 0, None), ("max_chars", 1, 200000),
                                  ("offset", 0, None), ("limit", 1, 100)):
            props[key] = {"type": "integer", "minimum": lower, "deprecated": True, "description": legacy_read_note}
            if upper is not None:
                props[key]["maximum"] = upper
        params["anyOf"] = [{"required": [key]} for key in
                           ("scripts", "script_id", "text_id", "target", "target_node")]
    elif tool == "db_kb_search":
        props["domain_id"] = {**string, "deprecated": True, "description": "兼容旧单值别名；优先使用domain_ids数组。"}
        props["asset_kinds"] = {"type": "array", "items": string, "minItems": 1,
                                "description": _PARAM_HINTS["db_kb_search"]["asset_kinds"]}
    else:
        props["target"] = {**string, "deprecated": True, "description": "兼容旧单值别名；优先使用targets数组。"}
        props["section"] = {"type": "string", "enum": [
            *props["section"]["enum"], "all", "nodes", "edges", "scripts"],
            "description": _PARAM_HINTS["db_kb_get_lineage_context"]["section"]}
        params.pop("required", None)
        params["anyOf"] = [{"required": ["targets"]}, {"required": ["target"]}]
    return {"type": "function", "function": {
        "name": tool, "description": {
            "db_kb_search": "【高阶广域定位器】按正则OR或多子模式跨业务域检索资产、字段、断言与脚本代码行；全局排序后按domain分组返回命中坐标、行预览及read_query。partial时按page/matches_page.next_query续查。",
            "db_kb_inspect_script": "【高阶脚本语法逻辑定位器】支持1-5个脚本/版本或target_node并排解析SQL/Python语法结构（步骤大纲、写入、CTE/子查询、JOIN、窗口去重、WHERE过滤、CASE规则、字段投影），返回focus_lines/statement_lines/related_locations与abs_path。禁止传start_line/keyword；定位后用read_file/grep读原文。",
            "db_kb_get_lineage_context": "【高阶局部拓扑与血缘解析器】围绕1-5个种子节点（含日期后缀物理表名）融合显式边、pipeline_boundary与同脚本co_script候选，返回局部拓扑图JSON、连通paths及pair_results实证状态(exact_trace_status)。",
        }[tool], "parameters": params}}


def _validate(tool, args, compatibility=False):
    spec = compatibility_schema(tool) if compatibility else {
        "function": {"parameters": canonical_schema(tool)}}
    try:
        validate_arguments(spec, args)
    except ToolArgumentError as exc:
        raise QueryError("invalid_arguments", "Arguments do not satisfy the query contract",
                         {"argument": exc.payload.get("argument"), "reason": str(exc)[:600]}) from None


def _merge(args, new, value, equivalent=None):
    if new in args and args[new] != value and not (equivalent and equivalent(args[new], value)):
        raise QueryError("conflicting_arguments", f"Conflicting aliases for {new}")
    args.setdefault(new, value)


def requested_output_limit(arguments):
    value = arguments.get("max_output_chars", 12000) if isinstance(arguments, dict) else 12000
    return value if type(value) is int and 2000 <= value <= 48000 else 12000


def _selector_key(assets, value):
    try:
        return resolve_text(assets, value)
    except KeyError:
        return value.strip()


def _node_key(assets, value):
    from .logical_assets import resolve_node_info
    try:
        identity = resolve_node_info(assets, value)
        return identity["node_id"], identity.get("physical_name", "").casefold()
    except KeyError:
        return value.strip().casefold(), ""


def _legacy_read_recovery(assets, args):
    from .catalog_files import script_location
    candidates, queries = [], []
    selectors = args.get("scripts", [])
    for selector in selectors:
        for tid, text in sorted(assets.texts.items()):
            if text.raw.get("kind") != "script":
                continue
            for version in text.raw.get("script_versions", []):
                if selector not in {tid, version.get("version_id")}:
                    continue
                row = script_location(assets, tid, version)
                candidates.append({k: row[k] for k in ("script_id", "version_id", "abs_path")})
                if "keyword" in args:
                    query = {"tool": "grep", "arguments": {
                        "path": row["abs_path"], "pattern": args["keyword"],
                        "literal": True, "case_sensitive": False}}
                else:
                    query = {"tool": "read_file", "arguments": {
                        "path": row["abs_path"], "offset": args.get("start_line", 1),
                        "limit": args.get("line_limit", 200), "column_offset": args.get("column_offset", 0)}}
                if args.get("expected_catalog_fingerprint"):
                    query["arguments"]["expected_catalog_fingerprint"] = args["expected_catalog_fingerprint"]
                queries.append(query)
                if len(candidates) == 5:
                    return candidates, queries
    if not queries and args.get("target_node"):
        queries.append({"tool": "db_kb_inspect_script", "arguments": {"target_node": args["target_node"]}})
    return candidates, queries


def normalize(tool, assets, arguments):
    _validate(tool, arguments, compatibility=True)
    args = deepcopy(arguments)
    if tool == "db_kb_inspect_script":
        for alias in ("script_id", "text_id"):
            if alias in args:
                _merge(args, "scripts", [args.pop(alias)], lambda a, b:
                       [_selector_key(assets, x) for x in a] == [_selector_key(assets, x) for x in b])
        if "target" in args:
            _merge(args, "target_node", args.pop("target"), lambda a, b: _node_key(assets, a) == _node_key(assets, b))
        if "scripts" in args:
            selected = []
            versions = {v.get("version_id"): tid for tid, text in assets.texts.items()
                        if text.raw.get("kind") == "script" for v in text.raw.get("script_versions", [])}
            for value in args["scripts"]:
                if value not in versions:
                    try:
                        value = resolve_text(assets, value)
                    except KeyError:
                        pass  # Per-document unresolved_inputs are handled by locator.
                if value not in selected:
                    selected.append(value)
            args["scripts"] = selected
        if "version_id" in args:
            vid = args.pop("version_id")
            selectors = args.get("scripts", [])
            if len(selectors) != 1 or selectors[0] not in assets.texts:
                raise QueryError("invalid_arguments", "version_id requires one registered script_id")
            versions = assets.texts[selectors[0]].raw.get("script_versions", [])
            if vid not in {v.get("version_id") for v in versions}:
                raise QueryError("unknown_identity", "Version does not belong to this script")
            args["scripts"] = [vid]
        if set(args) & {"keyword", "start_line", "line_limit", "column_offset", "max_chars", "offset", "limit"}:
            candidates, recovery = _legacy_read_recovery(assets, args)
            raise QueryError("legacy_read_parameters", "Read source lines with read_file/grep; inspect_script now locates logic",
                             {"candidates": candidates}, recovery)
    elif tool == "db_kb_search":
        if "domain_id" in args:
            _merge(args, "domain_ids", [args.pop("domain_id")], lambda a, b: set(a) == set(b))
        if "asset_kinds" in args:
            plural = {"nodes": "node", "edges": "edge", "texts": "text", "scripts": "script",
                      "domains": "domain", "fields": "field"}
            kinds = [plural.get(k, k) for k in args["asset_kinds"]]
            if "field" in kinds:
                if set(kinds) != {"field"}:
                    raise QueryError("invalid_arguments", "Legacy field kind cannot be mixed with other kinds")
                kinds = ["node"]
                _merge(args, "search_scopes", ["fields"])
            text_kinds = {t.raw.get("kind") for t in assets.texts.values()} - {"script"}
            legacy = [kind for kind in kinds if kind in text_kinds and kind not in {"domain", "node", "edge", "text"}]
            if legacy:
                _merge(args, "text_kinds", list(dict.fromkeys(legacy)))
                kinds = ["text" if k in legacy else k for k in kinds]
            args["asset_kinds"] = list(dict.fromkeys(kinds))
    else:
        if "target" in args:
            _merge(args, "targets", [args.pop("target")], lambda a, b:
                   [_node_key(assets, x) for x in a] == [_node_key(assets, x) for x in b])
        if args.get("section") == "all":
            args["section"] = "graph"
        elif args.get("section") in {"nodes", "edges", "scripts"}:
            recovery = {**args, "section": "graph", "offset": 0}
            raise QueryError("invalid_arguments", "Legacy section used a different pagination unit; use graph or get_*",
                             recovery=[{"tool": tool, "arguments": recovery}])
    _validate(tool, args)
    for key, schema in canonical_schema(tool)["properties"].items():
        if "default" in schema and key not in args:
            args[key] = deepcopy(schema["default"])
    if tool == "db_kb_search":
        args.setdefault("limit", 1 if "asset_ref" in args else 20)
    elif tool == "db_kb_inspect_script":
        logic = {"target_node", "write_target", "read_source", "source_field", "target_field"}
        outline = args.get("construct_types") == ["step_outline"] or (
            "construct_types" not in args and not set(args) & logic)
        args.setdefault("max_matches_per_script", 100 if outline else 20)
    _validate(tool, args)
    return args


def error_result(exc, max_chars=12000):
    if not isinstance(exc, QueryError):
        if hasattr(exc, "candidates"):
            exc = QueryError("ambiguous_identity", str(exc), {"candidates": exc.candidates[:10]})
        elif type(exc).__name__ == "StaleCatalogError":
            exc = QueryError("stale_catalog", str(exc))
        elif isinstance(exc, PermissionError):
            exc = QueryError("capability_denied", str(exc))
        elif isinstance(exc, FileNotFoundError):
            exc = QueryError("source_unavailable", "A registered published source is missing")
        elif isinstance(exc, KeyError):
            exc = QueryError("unknown_identity", str(exc))
        elif isinstance(exc, (TimeoutError,)):
            exc = QueryError("timeout", str(exc))
        else:
            exc = QueryError("invalid_arguments", str(exc))
    result = {"contract_version": CONTRACT_VERSION, "status": "error",
              "error_code": exc.code, "message": str(exc)[:600],
              "details": exc.details, "recovery": exc.recovery}
    if len(dumps(result)) > max_chars:
        result.update(details={"truncated": True}, recovery=[])
    return result


class QueryContext:
    def __init__(self, assets, tool_name, query):
        from .query_snapshot import QuerySnapshot
        self.started = time.monotonic()
        self.tool, self.query = tool_name, deepcopy(query)
        self.snapshot = QuerySnapshot(assets, query.get("expected_catalog_fingerprint"))
        self.projection = self.snapshot.projection
        self.fingerprint = self.snapshot.fingerprint
        self.settings = self.snapshot.settings
        self.max_chars = query.get("max_output_chars", 12000)
        self.deadline = self.started + self.settings["total_timeout_seconds"]

    def check_time(self):
        if time.monotonic() > self.deadline:
            raise QueryError("timeout", "Query wall-clock budget exhausted; narrow the scope",
                             recovery=[{"action": "narrow_scope"}])

    def base(self):
        return {"contract_version": CONTRACT_VERSION, "status": "ok",
                "catalog_fingerprint": self.fingerprint, "query": deepcopy(self.query),
                "coverage": {"complete": True, "reasons": []},
                "partial": False, "partial_reasons": [], "diagnostics": []}

    def continuation(self, **updates):
        arguments = {**self.query, **updates, "expected_catalog_fingerprint": self.fingerprint}
        return {"tool": self.tool, "arguments": {k: v for k, v in arguments.items() if v is not None}}

    def page(self, unit, offset, limit, returned, total, **argument_updates):
        if total is not None and offset > total:
            raise QueryError("invalid_cursor", "Offset exceeds the complete result set")
        more = total is not None and offset + returned < total
        cursor = "document_offset" if unit == "documents" else "offset"
        updates = {cursor: offset + returned, **argument_updates}
        return {"unit": unit, "offset": offset, "limit": limit, "returned": returned,
                "total": total, "total_kind": "exact" if total is not None else "unknown",
                "has_more": more, "next_query": self.continuation(**updates) if more else None}

    def fits(self, result):
        return len(dumps(result)) + 384 <= self.max_chars

    def finish(self, result, primary_count=None):
        self.snapshot.verify()
        self.check_time()
        reasons = list(result.get("partial_reasons", []))
        if not result.get("coverage", {}).get("complete", True):
            reasons.append("coverage_incomplete")

        def visit(value, path=""):
            if isinstance(value, dict):
                if value.get("has_more") is True:
                    reasons.append(path or "page")
                for key, child in value.items():
                    if key not in {"query", "arguments", "next_query", "read_query", "recovery", "diagnostics"}:
                        visit(child, f"{path}.{key}" if path else key)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, f"{path}[{index}]")
        visit(result)
        result["partial_reasons"] = list(dict.fromkeys(reasons))
        result["partial"] = bool(reasons) or result.get("partial", False)
        page = result.get("page", {})
        count = primary_count if primary_count is not None else page.get("returned", 0)
        if result["partial"]:
            result["status"] = "partial"
        elif count == 0 and page.get("offset", 0) == 0 and self.query.get("match_offset", 0) == 0 and (
                primary_count is not None or page.get("total") == 0):
            result["status"] = "not_found"
        else:
            result["status"] = "ok"
        result["metrics"] = {"elapsed_ms": round((time.monotonic() - self.started) * 1000, 2),
                             "output_chars": 0, "output_bytes": 0,
                             "soft_output_bytes": self.settings["soft_output_bytes"],
                             "over_output_guideline": False}
        for _ in range(8):
            encoded = dumps(result)
            chars, size = len(encoded), len(encoded.encode("utf-8"))
            old = dict(result["metrics"])
            result["metrics"].update(output_chars=chars, output_bytes=size,
                over_output_guideline=size > self.settings["soft_output_bytes"])
            if result["metrics"] == old:
                break
        if len(dumps(result)) > self.max_chars:
            raise QueryError("response_item_too_large", "Minimal result exceeds max_output_chars",
                {"max_output_chars": self.max_chars},
                [{"action": "increase_max_output_chars_or_narrow_scope", "maximum": 48000}])
        return result
