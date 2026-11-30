"""Version-bound structural script locations; no SQL execution or business inference."""
from __future__ import annotations

import ast
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
import hashlib
from pathlib import Path
import re

from .logical_assets import resolve_text
from .sql_structure import _Analyzer, _KEYWORDS, analyze_sql

CONSTRUCTS = ("step_outline", "write_statement", "subquery_cte", "join_relation",
              "window_dedup", "filter_where", "case_when_rule", "field_projection")
PARSER_VERSION = "script-locator/2.2"


def _identity(*parts):
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:24]


def _shift_ranges(value, offset, key=""):
    """Keep every nested original character span on the document coordinate system."""
    if isinstance(value, dict):
        return {k: _shift_ranges(v, offset, k) for k, v in value.items()}
    if isinstance(value, list):
        if key.endswith("range") and len(value) == 2 and all(type(v) is int for v in value):
            return [v + offset for v in value]
        if key.endswith("ranges"):
            return [[v + offset for v in span] for span in value]
        return [_shift_ranges(v, offset) for v in value]
    return value


def _contains(outer, inner):
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _identifiers(text):
    """SQL identifier tokens, excluding literals/comments and function names."""
    parser = _Analyzer(text, None, None, None)
    result = []
    index = 0
    while index < len(parser.tokens):
        token = parser.tokens[index]
        if token.kind in {"word", "identifier"} and token.lower not in _KEYWORDS:
            name, stop = parser.name(index, len(parser.tokens))
            if stop == len(parser.tokens) or parser.tokens[stop].value != "(":
                result.append(name)
            index = max(stop, index + 1)
        else:
            index += 1
    return list(dict.fromkeys(result))


def _line_starts(text):
    return [0] + [match.end() for match in re.finditer(r"\r\n|\r|\n", text)]


def _field_names(refs, extra=()):
    return sorted({name for ref in refs for name in (ref["column"], f'{ref["table"]}.{ref["column"]}')} | set(extra))


def _scoped_identifiers(text, span, owner, blocks):
    fragment = text[slice(*span)]
    for qid, child in blocks.items():
        if qid != owner and _contains(span, child["char_range"]):
            lo, hi = child["char_range"]
            fragment = fragment[:lo - span[0]] + " " * (hi - lo) + fragment[hi - span[0]:]
    return _identifiers(fragment)


def _lines(starts, span):
    return [bisect_right(starts, span[0]), bisect_right(starts, max(span[0], span[1] - 1))]


def _base_match(text, version_id, step, kind, focus, *, block=None, sources=(), **extra):
    span = step["char_range"]
    result = {
        "match_id": "logic_" + _identity(version_id, step["statement_id"], kind,
                                        block["query_block_id"] if block else None, focus),
        "construct_type": kind, "step_index": step["step_index"],
        "statement_id": step["statement_id"], "op_type": step["op_type"],
        "statement_char_range": list(span), "focus_char_range": list(focus),
        "write_target": step.get("write_target"),
        "read_sources": sorted(set(sources)), "target_field": None,
        "parse_basis": "parsed", "context_status": "located",
        "related_locations": [], "source_fields": [], "target_fields": [],
        "logical_summary": kind.replace("_", " "),
    }
    if block:
        result["query_block_id"] = block["query_block_id"]
        result["parent_query_block_id"] = block.get("parent_query_block_id")
    result.update(extra)
    result["excerpt"] = text[focus[0]:focus[1]][:240]
    result["preview_truncated"] = focus[1] - focus[0] > 240
    return result


def _sql_analysis(text, version_id):
    lexer = _Analyzer(text, None, version_id, None)
    if not lexer.tokens:
        return {"parse_status": "complete", "step_count": 0, "statements": [],
                "logical_matches": [], "diagnostics": []}
    # The existing lexer knows strings, comments and nested delimiters; never split(';').
    statements = []
    known_columns, ddl_locations = {}, {}
    diagnostics, matches = [], []
    for number, (begin, end) in enumerate(lexer.split(0, len(lexer.tokens), ";"), 1):
        if begin >= end:
            continue
        lo, hi = lexer.span(begin, end)
        segment = text[lo:hi]
        statement_id = "stmt_" + _identity(version_id, lo, hi, hashlib.sha256(segment.encode("utf-8")).hexdigest())
        parsed = _shift_ranges(analyze_sql(segment, source_version_id=version_id,
                                           unit_id=statement_id, target_columns=known_columns), lo)
        words = [t.lower for t in lexer.tokens[begin:end]]
        operation = words[0].upper()
        writes, lifecycle = parsed["writes"], parsed["lifecycle"]
        op_type = writes[0]["op_type"] if writes else (
            lifecycle[0]["op_type"] if lifecycle else "SELECT" if parsed["query_blocks"] else "UNKNOWN")
        step = {"step_index": number, "statement_id": statement_id,
                "char_range": [lo, hi], "op_type": op_type,
                "write_target": writes[0]["physical_target"] if writes else
                                lifecycle[0]["physical_target"] if lifecycle else None,
                "parse_status": parsed["status"]}
        statements.append(step)
        diagnostics.extend({**d, "statement_id": statement_id} for d in parsed["diagnostics"])
        blocks = {b["query_block_id"]: b for b in parsed["query_blocks"]}
        consumers = defaultdict(list)
        for block in blocks.values():
            for source in block["sources"]:
                for qid in source.get("query_block_ids", []):
                    consumers[qid].append((block, source))
        for qid, block in blocks.items():
            parents = consumers[qid]
            block["parent_query_block_id"] = min(
                (b for b, _ in parents), key=lambda b: b["char_range"][1] - b["char_range"][0]
            )["query_block_id"] if parents else None

        def physical_reads(block, visited=None):
            visited = set(visited or ())
            qid = block["query_block_id"]
            if qid in visited:
                return set()
            visited.add(qid)
            result = set()
            for source in block["sources"]:
                if source["kind"] == "physical":
                    result.add(source["table"])
                for child in source.get("query_block_ids", []):
                    if child in blocks:
                        result.update(physical_reads(blocks[child], visited))
            for child in block.get("dependency_query_block_ids", []):
                if child in blocks:
                    result.update(physical_reads(blocks[child], visited))
            return result

        def reachable_fields(root_ids):
            pending, seen, refs = list(root_ids), set(), []
            while pending:
                qid = pending.pop()
                if qid in seen or qid not in blocks:
                    continue
                seen.add(qid)
                block = blocks[qid]
                refs.extend(ref for part in [*block["outputs"], *block["clauses"], *block["joins"]]
                            for ref in part.get("sources", []))
                pending.extend(block.get("dependency_query_block_ids", []))
            return _field_names(refs)

        cte_ids = {qid for cte in parsed.get("cte_definitions", []) for qid in cte["query_block_ids"]}
        primary_ids = {qid for write in writes for qid in write.get("query_block_ids", [])}
        if not writes:
            dependent = {qid for block in blocks.values() for qid in block.get("dependency_query_block_ids", [])}
            primary_ids = set(blocks) - dependent - cte_ids
        all_reads = set().union(*(physical_reads(blocks[qid]) for qid in primary_ids if qid in blocks)) if primary_ids else set()
        all_source_fields = sorted(set(reachable_fields(primary_ids)) | {
            name for write in writes if write.get("predicate")
            for name in _field_names(write["predicate"]["sources"])})
        all_target_fields = sorted({f["column"] for f in parsed["field_candidates"]
                                    if f["origin"] in {"sql_projected", "ddl_declared"}})
        outline = _base_match(text, version_id, step, "step_outline", [lo, hi],
                              sources=all_reads, source_fields=all_source_fields,
                              target_fields=all_target_fields,
                              logical_summary=f'{op_type} {step.get("write_target") or ""}'.strip())
        if parsed["status"] == "unsupported" or op_type == "UNKNOWN":
            outline["parse_basis"] = "lexical_candidate"
            outline["context_status"] = "unresolved"
        matches.append(outline)
        for write in writes:
            matches.append(_base_match(
                text, version_id, step, "write_statement", write["char_range"],
                sources=write["physical_reads"], write_target=write["physical_target"],
                source_fields=reachable_fields(write["query_block_ids"]), target_fields=write["target_columns"],
                logical_summary=f'{write["op_type"]} {write["physical_target"]}'))
            if write.get("predicate"):
                predicate = write["predicate"]
                matches.append(_base_match(text, version_id, step, "filter_where", predicate["char_range"],
                    sources=write["physical_reads"], write_target=write["physical_target"], clause_kind="where",
                    field_role="filter", source_fields=_field_names(predicate["sources"],
                                                                   _identifiers(text[slice(*predicate["char_range"])]))))
        for event in lifecycle:
            if not any(w["char_range"] == event["char_range"] for w in writes):
                matches.append(_base_match(text, version_id, step, "write_statement",
                                           event["char_range"], write_target=event["physical_target"],
                                           logical_summary=f'{event["op_type"]} {event["physical_target"]}'))

        roots = {qid for write in writes if write["op_type"] != "DELETE" for qid in write.get("query_block_ids", [])}
        if not roots and step["op_type"] != "DELETE":
            roots = {qid for qid in blocks if qid not in consumers and qid not in cte_ids}
        for block in blocks.values():
            qid = block["query_block_id"]
            reads = physical_reads(block)
            owning_write = next((w for w in writes if w["op_type"] != "DELETE" and qid in w.get("query_block_ids", [])), None)
            if qid in cte_ids or qid not in roots:
                matches.append(_base_match(text, version_id, step, "subquery_cte",
                                           block["char_range"], block=block, sources=reads,
                                           source_fields=sorted({s["column"] for o in block["outputs"] for s in o["sources"]}),
                                           target_fields=[o["output_name"] for o in block["outputs"] if o["output_name"]],
                                           logical_summary="CTE definition" if qid in cte_ids else "Nested query"))
            for clause in block["clauses"]:
                if clause["kind"] not in {"where", "having", "qualify"}:
                    continue
                focus = clause["char_range"]
                matches.append(_base_match(
                    text, version_id, step, "filter_where", focus, block=block, sources=reads,
                    clause_kind=clause["kind"], field_role="filter",
                    source_fields=_field_names(clause["sources"], _identifiers(text[slice(*focus)])),
                    logical_summary=f'{clause["kind"].upper()} in query {qid}'))
                if clause["kind"] == "qualify":
                    clause_lexer = _Analyzer(text[slice(*focus)], None, version_id, None)
                    reverse_pairs = {end: begin for begin, end in clause_lexer.pairs.items()}
                    for index, token in enumerate(clause_lexer.tokens):
                        if token.lower != "over" or index + 1 not in clause_lexer.pairs:
                            continue
                        point = focus[0] + token.start
                        if any(child_id != qid and child["char_range"][0] <= point < child["char_range"][1]
                               for child_id, child in blocks.items()):
                            continue
                        begin = reverse_pairs.get(index - 1, index)
                        if begin > 0 and clause_lexer.tokens[begin - 1].kind in {"word", "identifier"}:
                            begin -= 1
                        local_span = clause_lexer.span(begin, clause_lexer.pairs[index + 1] + 1)
                        window_span = [focus[0] + value for value in local_span]
                        matches.append(_base_match(text, version_id, step, "window_dedup", window_span,
                            block=block, sources=reads, dedup_status="filtered_window", field_role="window",
                            qualify_inline=True, source_fields=_field_names(clause["sources"]),
                            related_locations=[{"relation": "qualify_filter", "char_range": focus,
                                                "query_block_id": qid, "applicability": "same_query"}],
                            logical_summary="Window expression is directly consumed by QUALIFY"))
            for join in block["joins"]:
                matches.append(_base_match(text, version_id, step, "join_relation",
                                           join["char_range"], block=block, sources=reads,
                                           field_role="join",
                                           source_fields=_field_names(join.get("sources", []),
                                                                     _identifiers(text[slice(*join["char_range"])])),
                                           join_kind=" ".join(join["kind"]),
                                           logical_summary=" ".join(join["kind"]).upper()))
            for output in block["outputs"]:
                ordinal = output["ordinal"]
                alias = output["output_name"]
                target, binding = alias, "projection_alias"
                related = []
                if owning_write:
                    columns = owning_write["target_columns"]
                    target = columns[ordinal - 1] if len(columns) == len(block["outputs"]) else None
                    binding = ("explicit_insert_columns" if owning_write["target_columns_explicit"]
                               else "same_version_ddl" if owning_write["physical_target"] in ddl_locations
                               else "ctas_output" if owning_write["op_type"] == "CREATE_TABLE" and target
                               else "unbound_projection")
                    if binding == "same_version_ddl":
                        related.append({"relation": "applicable_ddl", "char_range":
                                        ddl_locations[owning_write["physical_target"]],
                                        "applicability": "same_version_same_fqn"})
                fields = _field_names(output["sources"], _identifiers(output["expression"]))
                aliases = list(dict.fromkeys(v for v in [target, alias] if v))
                if owning_write and target:
                    aliases.append(f'{owning_write["physical_target"]}.{target}')
                common = dict(target_field=target, projection_alias=alias, ordinal=ordinal,
                              binding_kind=binding, field_role="projection",
                              source_fields=fields, target_fields=aliases,
                              related_locations=related)
                focus = output.get("full_char_range", output["char_range"])
                matches.append(_base_match(text, version_id, step, "field_projection",
                                           focus, block=block, sources=reads, **common))
                own_windows = [w for w in block["windows"] if _contains(output["char_range"], w["char_range"])]
                for window in own_windows:
                    locations, context_locations, pending, visited = [], [], [(qid, alias)], set()
                    for clause in block["clauses"]:
                        if clause["kind"] in {"where", "having"}:
                            context_locations.append({"relation": "input_filter", "char_range": clause["char_range"],
                                                      "query_block_id": qid, "applicability": "before_window_in_same_query"})
                    # Follow actual source/output bindings, not interval containment alone.
                    while pending:
                        current_qid, current_alias = pending.pop(0)
                        if not current_alias or (current_qid, current_alias) in visited:
                            continue
                        visited.add((current_qid, current_alias))
                        current_block = blocks[current_qid]
                        for clause in current_block["clauses"]:
                            if clause["kind"] == "qualify" and current_alias in _scoped_identifiers(
                                text, clause["char_range"], current_qid, blocks
                            ):
                                locations.append({"relation": "qualify_filter",
                                                  "char_range": clause["char_range"],
                                                  "query_block_id": current_qid,
                                                  "applicability": "same_query"})
                        for parent, source in consumers[current_qid]:
                            qualifier = source.get("alias") or source.get("name")
                            for parent_output in parent["outputs"]:
                                if any(_contains(parent_output["char_range"], w["char_range"]) for w in parent["windows"]):
                                    context_locations.append({"relation": "downstream_window",
                                        "char_range": parent_output.get("full_char_range", parent_output["char_range"]),
                                        "query_block_id": parent["query_block_id"],
                                        "applicability": "same_consumer_query"})
                            for clause in parent["clauses"]:
                                if clause["kind"] not in {"where", "having", "qualify"}:
                                    continue
                                names = _scoped_identifiers(text, clause["char_range"], parent["query_block_id"], blocks)
                                bound = any(name == f"{qualifier}.{current_alias}" or
                                            name == current_alias and len(parent["sources"]) == 1
                                            for name in names)
                                if bound:
                                    locations.append({"relation": "outer_filter",
                                                      "char_range": clause["char_range"],
                                                      "query_block_id": parent["query_block_id"],
                                                      "applicability": "bound_consumer"})
                            for join in parent["joins"]:
                                if set(join["kind"]) & {"left", "right", "full", "outer", "anti", "cross"}:
                                    continue
                                names = _scoped_identifiers(text, join["char_range"], parent["query_block_id"], blocks)
                                if f"{qualifier}.{current_alias}" in names:
                                    locations.append({"relation": "join_filter", "char_range": join["char_range"],
                                                      "query_block_id": parent["query_block_id"],
                                                      "applicability": "inner_or_semi_join_consumer"})
                            for projected in parent["outputs"]:
                                expr = projected["expression"].strip().casefold()
                                if expr in {f"{qualifier}.{current_alias}", current_alias} and (
                                    "." in expr or len(parent["sources"]) == 1
                                ):
                                    pending.append((parent["query_block_id"], projected["output_name"]))
                                elif expr in {"*", f"{qualifier}.*"}:
                                    pending.append((parent["query_block_id"], current_alias))
                    related_window = {**common, "related_locations": related + locations + context_locations,
                                      "field_role": "window",
                                      "window_char_range": window["char_range"],
                                      "dedup_status": "filtered_window" if locations else "numbering_only",
                                      "logical_summary": "Window output has a bound consuming filter" if locations
                                                         else "Window output is numbered; no bound filter located"}
                    matches.append(_base_match(text, version_id, step, "window_dedup",
                                               focus, block=block, sources=reads, **related_window))
                for group in parsed["literal_groups"]:
                    if group["kind"] != "ordered_case_rules" or not _contains(output["char_range"], group["char_range"]):
                        continue
                    # Only innermost output owns a CASE; outer subquery projection must not duplicate it.
                    smaller = any(other["query_block_id"] != qid and
                                  _contains(other["char_range"], group["char_range"]) and
                                  _contains(block["char_range"], other["char_range"])
                                  for other in blocks.values())
                    if not smaller:
                        matches.append(_base_match(text, version_id, step, "case_when_rule",
                                                   group["char_range"], block=block, sources=reads,
                                                   rule_branch_ranges=group["item_ranges"], **common))
            if block.get("distinct"):
                matches.append(_base_match(text, version_id, step, "window_dedup",
                                           block["projection_range"], block=block, sources=reads,
                                           dedup_status="distinct_scope",
                                           source_fields=sorted({s["column"] for o in block["outputs"] for s in o["sources"]}),
                                           logical_summary="DISTINCT applies to this query's full projection"))
        for group in parsed["literal_groups"]:
            if group["kind"] != "ordered_case_rules" or any(
                row["construct_type"] == "case_when_rule" and row["focus_char_range"] == group["char_range"]
                for row in matches
            ):
                continue
            scope_candidates = [b for b in blocks.values() if _contains(b["char_range"], group["char_range"])]
            block = min(scope_candidates, key=lambda b: b["char_range"][1] - b["char_range"][0]) if scope_candidates else None
            matches.append(_base_match(text, version_id, step, "case_when_rule", group["char_range"],
                block=block, sources=physical_reads(block) if block else all_reads,
                field_role="filter_or_expression", rule_branch_ranges=group["item_ranges"],
                source_fields=_identifiers(text[slice(*group["char_range"])])))
        # Advance physical schema knowledge only after the current statement was analyzed.
        # DROP and ALTER invalidate it; schema-changing unknown ALTER cannot retain stale order.
        if operation in {"DROP", "ALTER", "RENAME"}:
            index = begin + 1
            while index < end and lexer.tokens[index].lower in {"table", "view", "if", "exists", "only"}:
                index += 1
            name, _ = lexer.name(index, end)
            known_columns.pop(name, None)
            ddl_locations.pop(name, None)
        for write in writes:
            if write["op_type"] == "CREATE_TABLE":
                name, columns = write["physical_target"], write["target_columns"]
                conditional = any(words[i:i + 3] == ["if", "not", "exists"] for i in range(len(words) - 2))
                if conditional:
                    if name not in known_columns:
                        diagnostics.append({"code": "conditional_create_schema_unverified", "char_range": write["char_range"]})
                    continue
                known_columns.pop(name, None)
                ddl_locations.pop(name, None)
                if columns and all(columns) and not any(
                    d["code"] in {"invalid_column_list", "unsupported_create_body", "partition_binding_requires_schema"}
                    for d in parsed["diagnostics"]
                ):
                    known_columns[name] = list(columns)
                    ddl_locations[name] = write["char_range"]
    if not statements and text.strip():
        statements.append({"step_index": 1, "statement_id": "stmt_" + _identity(version_id, 0, len(text), text),
                           "char_range": [0, len(text)], "op_type": "UNKNOWN", "parse_status": "unsupported"})
        diagnostics.append({"code": "unsupported_script", "char_range": [0, len(text)]})
    for d in lexer.result["diagnostics"]:
        diagnostics.append(d)
    for index, token in enumerate(lexer.tokens):
        if token.lower != "create":
            continue
        following = index + 1
        if [t.lower for t in lexer.tokens[following:following + 2]] == ["or", "replace"]:
            following += 2
        if following < len(lexer.tokens) and lexer.tokens[following].lower in {"function", "procedure"}:
            diagnostics.append({"code": "routine_control_flow_unresolved", "char_range": [0, len(text)]})
            for row in matches:
                row.update(parse_basis="lexical_candidate", context_status="routine_control_flow_unresolved")
            break
    # lexical boundaries may have been corrupt even if an isolated fragment was recoverable.
    status = "complete" if statements and not diagnostics else "partial" if matches else "unsupported"
    return {"parse_status": status, "step_count": len(statements),
            "statements": statements, "logical_matches": matches, "diagnostics": diagnostics}


def _ast_span(node, text, starts):
    def point(line_number, byte_column):
        start = starts[line_number - 1]
        stop = starts[line_number] if line_number < len(starts) else len(text)
        line = text[start:stop]
        return start + len(line.encode("utf-8")[:byte_column].decode("utf-8"))
    return [point(node.lineno, node.col_offset), point(node.end_lineno, node.end_col_offset)]


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return _call_name(node.func)
    return ""


def _python_analysis(text, version_id):
    starts, diagnostics, matches, statements = _line_starts(text), [], [], []
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        # Recover only a syntactically complete prefix. Never invent indentation or
        # execute a repair to guess the meaning of the broken remainder.
        lines = text.splitlines(keepends=True)
        prefix_count = max(0, min(len(lines), (exc.lineno or 1) - 1))
        while prefix_count:
            prefix = "".join(lines[:prefix_count])
            try:
                parsed_prefix = ast.parse(prefix)
                if parsed_prefix.body:
                    recovered = _python_analysis(prefix, version_id)
                    remainder = [len(prefix), len(text)]
                    step = {"step_index": recovered["step_count"] + 1,
                            "statement_id": "stmt_" + _identity(version_id, *remainder, text[slice(*remainder)]),
                            "char_range": remainder, "op_type": "UNKNOWN"}
                    recovered["statements"].append(step)
                    recovered["logical_matches"].append(_base_match(
                        text, version_id, step, "step_outline", remainder,
                        parse_basis="lexical_candidate", context_status="unresolved"))
                    recovered["step_count"] += 1
                    recovered["parse_status"] = "partial"
                    recovered["diagnostics"].append({"code": "python_syntax_error", "line": exc.lineno,
                                                     "char_range": remainder, "message": str(exc.msg)})
                    return recovered
            except SyntaxError:
                pass
            prefix_count -= 1
        span = [0, len(text)]
        step = {"step_index": 1, "statement_id": "stmt_" + _identity(version_id, *span, text[slice(*span)]),
                "char_range": span, "op_type": "UNKNOWN"}
        match = _base_match(text, version_id, step, "step_outline", span,
                            parse_basis="lexical_candidate", context_status="unresolved",
                            logical_summary="Python syntax could not be parsed")
        return {"parse_status": "unsupported", "step_count": 1, "statements": [step],
                "logical_matches": [match], "diagnostics": [
                    {"code": "python_syntax_error", "line": exc.lineno, "message": str(exc.msg)}]}
    bindings = {}
    for number, node in enumerate(tree.body, 1):
        span = _ast_span(node, text, starts)
        step = {"step_index": number, "statement_id": "stmt_" + _identity(version_id, *span, text[slice(*span)]),
                "char_range": span, "op_type": type(node).__name__.upper()}
        statements.append(step)
        scope = "function_definition" if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else (
            "class_definition" if isinstance(node, ast.ClassDef) else
            "conditional_or_iterated" if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With)) else
            "top_level_statement")
        matches.append(_base_match(text, version_id, step, "step_outline", span, execution_scope=scope,
                                   logical_summary=f"{type(node).__name__}: static syntax, execution unverified"))

        def scoped_nodes(root):
            pending = [root]
            while pending:
                current = pending.pop()
                yield current
                for child in reversed(list(ast.iter_child_nodes(current))):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                        diagnostics.append({"code": "nested_python_scope_unresolved", "char_range": _ast_span(child, text, starts)})
                    else:
                        pending.append(child)

        descendants = list(scoped_nodes(node))
        container = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        saved_bindings = bindings
        if container:
            bindings = dict(bindings)
            # Python locals shadow outer names throughout the entire function,
            # including positions before their assignment. Parameters also bind locally.
            assigned = {child.id for child in descendants if isinstance(child, ast.Name)
                        and isinstance(child.ctx, (ast.Store, ast.Del))}
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assigned.update(arg.arg for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs])
                assigned.update(arg.arg for arg in (node.args.vararg, node.args.kwarg) if arg)
            for name in assigned:
                bindings.pop(name, None)
        controls = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
                    ast.AugAssign, ast.Delete)
        if isinstance(node, controls):
            for child in descendants:
                if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                    bindings.pop(child.id, None)

        def string_arg(call, position=0, keyword=None):
            value = call.args[position] if len(call.args) > position else next(
                (kw.value for kw in call.keywords if kw.arg == keyword), None)
            return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None

        def sources_for(expr):
            if isinstance(expr, ast.Name):
                return set(bindings.get(expr.id, ()))
            if isinstance(expr, ast.Attribute):
                return sources_for(expr.value)
            if not isinstance(expr, ast.Call):
                return set()
            name = _call_name(expr.func)
            if name in {"spark.table", "spark.read.table", "pd.read_csv", "pandas.read_csv",
                        "pd.read_parquet", "pandas.read_parquet"}:
                value = string_arg(expr, keyword="tableName")
                return {value} if value else set()
            result = sources_for(expr.func)
            if name.endswith(".join") and expr.args:
                result.update(sources_for(expr.args[0]))
            return result

        def assign_binding(assignment):
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            sources = sources_for(assignment.value)
            for target in targets:
                if isinstance(target, ast.Name):
                    if sources:
                        bindings[target.id] = sources
                    else:
                        bindings.pop(target.id, None)

        events = [(_ast_span(item, text, starts)[0], 0, item) for item in descendants if isinstance(item, ast.Call)]
        if container:
            events.extend((_ast_span(item, text, starts)[1], 1, item) for item in node.body
                          if isinstance(item, (ast.Assign, ast.AnnAssign)))
            for control in (item for item in descendants if isinstance(item, controls)):
                control_span = _ast_span(control, text, starts)
                names = {child.id for child in ast.walk(control) if isinstance(child, ast.Name)
                         and isinstance(child.ctx, (ast.Store, ast.Del))}
                events.extend([(control_span[0], -1, names), (control_span[1], 2, names)])
        for _, _, item in sorted(events, key=lambda event: event[:2]):
            if isinstance(item, set):
                for name in item:
                    bindings.pop(name, None)
                continue
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                assign_binding(item)
                continue
            focus = _ast_span(item, text, starts)
            name = _call_name(item.func)
            leaf = name.rsplit(".", 1)[-1]
            sources = sources_for(item)
            receiver_known = bool(sources)
            if leaf in {"sql", "execute", "executemany", "read_sql", "read_sql_query"}:
                sql = string_arg(item, keyword="sql")
                if sql is not None:
                    argument = item.args[0] if item.args else next(kw.value for kw in item.keywords if kw.arg == "sql")
                    arg_span = _ast_span(argument, text, starts)
                    literal = text[slice(*arg_span)]
                    match_quote = re.match(r"(?is)^[ru]*('''|\"\"\"|'|\")", literal)
                    mapped = False
                    if match_quote:
                        quote = match_quote[1]
                        inner = literal[match_quote.end():-len(quote)]
                        mapped = inner == sql
                    embedded = _sql_analysis(sql, version_id + ":embedded:" + str(focus[0]))
                    for logical in embedded["logical_matches"]:
                        if logical["construct_type"] == "step_outline":
                            continue
                        row = _shift_ranges(logical, arg_span[0] + match_quote.end()) if mapped else deepcopy(logical)
                        if not mapped:
                            row["focus_char_range"] = focus
                            row["statement_char_range"] = focus
                            row["related_locations"] = []
                            row.pop("window_char_range", None)
                            row.pop("rule_branch_ranges", None)
                            row["context_status"] = "embedded_mapping_unavailable"
                        row["embedded_statement_id"] = row["statement_id"]
                        row.update(statement_id=step["statement_id"], statement_char_range=span,
                                   step_index=number, execution_scope=scope, embedded_sql=True)
                        matches.append(row)
                    if not mapped:
                        diagnostics.append({"code": "embedded_mapping_unavailable", "char_range": focus})
                    diagnostics.extend({**d, "char_range": focus, "code": "embedded_" + d["code"]}
                                       for d in embedded["diagnostics"])
                    continue
                diagnostics.append({"code": "dynamic_embedded_sql", "char_range": focus})
                matches.append(_base_match(text, version_id, step, "write_statement", focus,
                                           parse_basis="lexical_candidate", context_status="unresolved",
                                           execution_scope=scope, logical_summary=f"Dynamic {name} call"))
            kind = None
            extra = {"execution_scope": scope}
            if leaf in {"saveAsTable", "insertInto", "to_sql"}:
                kind = "write_statement"
                extra["write_target"] = string_arg(item, keyword="name")
                if not extra["write_target"] or not receiver_known:
                    extra.update(parse_basis="lexical_candidate", context_status="unresolved")
            elif leaf in {"filter", "where", "query"}:
                kind = "filter_where"
                value = string_arg(item)
                extra["source_fields"] = _identifiers(value) if value is not None else [
                    sub.args[0].value for sub in ast.walk(item)
                    if isinstance(sub, ast.Call) and _call_name(sub.func).rsplit(".", 1)[-1] == "col"
                    and sub.args and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str)]
            elif leaf in {"select", "selectExpr", "withColumn", "withColumnRenamed"}:
                kind = "field_projection"
                values = [arg.value for arg in item.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
                extra.update(target_fields=values, source_fields=values,
                             target_field=values[0] if leaf.startswith("withColumn") and values else None)
            elif leaf == "join":
                kind = "join_relation"
                extra["source_fields"] = [arg.value for arg in item.args[1:]
                                          if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            elif leaf in {"dropDuplicates", "distinct"}:
                kind = "window_dedup"
                extra["dedup_status"] = "distinct_scope"
            if kind:
                if not receiver_known:
                    extra.update(parse_basis="lexical_candidate", context_status="unresolved")
                    diagnostics.append({"code": "python_receiver_unbound", "char_range": focus})
                matches.append(_base_match(text, version_id, step, kind, focus, sources=sources, **extra))
        # Only unconditional, direct assignments become bindings for later top-level calls.
        if container:
            bindings = saved_bindings
            bindings.pop(node.name, None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            assign_binding(node)
        elif isinstance(node, controls):
            for descendant in ast.walk(node):
                if isinstance(descendant, ast.Name) and isinstance(descendant.ctx, (ast.Store, ast.Del)):
                    bindings.pop(descendant.id, None)
    return {"parse_status": "partial" if diagnostics else "complete", "step_count": len(statements),
            "statements": statements, "logical_matches": matches, "diagnostics": diagnostics}


def analyze_script(content, language, version_id):
    """Pure deterministic analysis used by runtime and independent business fixtures."""
    if language.casefold() in {"py", "python"}:
        result = _python_analysis(content, version_id)
    elif language.casefold() in {"sql", "hive", "hivesql", "spark_sql", "sparksql", "postgresql", "mysql", "tsql", "plsql"}:
        result = _sql_analysis(content, version_id)
    else:
        result = {"parse_status": "unsupported", "step_count": 0, "statements": [],
                  "logical_matches": [], "diagnostics": [{"code": "unsupported_language", "language": language}]}
    starts = _line_starts(content)
    seen, rows = set(), []
    for row in result["logical_matches"]:
        if row["match_id"] in seen:
            continue
        seen.add(row["match_id"])
        row["statement_lines"] = _lines(starts, row["statement_char_range"])
        row["focus_lines"] = _lines(starts, row["focus_char_range"])
        for location in row["related_locations"]:
            location["line_range"] = _lines(starts, location["char_range"])
        rows.append(row)
    result["logical_matches"] = sorted(rows, key=lambda row: (
        row["step_index"], row["focus_char_range"], CONSTRUCTS.index(row["construct_type"])))
    return result


def _versions(assets):
    result = {}
    for tid, record in sorted(assets.texts.items()):
        if record.raw.get("kind") == "script":
            for version in sorted(record.raw.get("script_versions", []), key=lambda v: v["version_id"]):
                result[version["version_id"]] = (tid, version)
    return result


def _linked_scripts(ctx, node_id):
    projection = ctx.projection
    targets = projection._node_targets(node_id)
    adjacent = (set(projection.incoming[node_id]) | set(projection.outgoing[node_id]) |
                set(projection.associations[node_id]))
    targets.extend(("edge", eid) for eid in adjacent)
    targets.extend(("transformation", projection.assets.edges[eid].raw.get("transformation_id")) for eid in adjacent)
    ids = {row["text_id"] for row in projection._linked(targets) if row["kind"] == "script"}
    ids.update(projection.assets.nodes[node_id].raw.get("sql_script_refs") or [])
    for graph in projection.assets.pipeline_subgraphs.values():
        if node_id == graph.get("pipeline_node_id") or any(
            row.get("external_node_id") == node_id for row in graph.get("boundaries", [])
        ):
            for record in graph.get("records", {}).values():
                source_version = record.get("source_version_id")
                ids.update(tid for tid, asset in projection.assets.texts.items()
                           if asset.raw.get("kind") == "script" and any(
                               version.get("source_version_id") == source_version
                               for version in asset.raw.get("script_versions", [])))
    return ids


def _selection(ctx):
    from .logical_assets import resolve_node_info
    from .query_contracts import QueryError
    versions, selected, unresolved = _versions(ctx.projection.assets), [], []
    scripts = ctx.query.get("scripts")
    anchor = None
    if ctx.query.get("target_node"):
        anchor = resolve_node_info(ctx.projection.assets, ctx.query["target_node"], allow_time_variant=True)
    if scripts:
        for value in scripts:
            if value in versions:
                selected.append(versions[value])
                continue
            try:
                tid = resolve_text(ctx.projection.assets, value)
                if ctx.projection.assets.texts[tid].raw.get("kind") != "script":
                    raise KeyError(value)
                selected.extend((tid, version) for _, (owner, version) in versions.items() if owner == tid)
            except (KeyError, ValueError) as exc:
                unresolved.append({"input": value, "error_code": "unknown_identity", "message": str(exc)[:160]})
        if "match_offset" in ctx.query and (len(scripts) != 1 or scripts[0] not in versions):
            raise QueryError("invalid_cursor", "match_offset requires one explicit registered version_id")
    else:
        ids = _linked_scripts(ctx, anchor["node_id"])
        selected = [(tid, version) for tid, version in versions.values() if tid in ids]
        selected.sort(key=lambda value: (value[0], value[1]["version_id"]))
    seen, dedup = set(), []
    for tid, version in selected:
        if version["version_id"] not in seen:
            seen.add(version["version_id"])
            dedup.append((tid, version))
    if unresolved and not dedup:
        raise QueryError("unknown_identity", "No registered script selector resolved", details={"unresolved_inputs": unresolved})
    return dedup, anchor, unresolved


def _filter_matches(ctx, analysis, anchor):
    from .query_contracts import QueryError
    conditions = {name: ctx.query[name] for name in ("write_target", "read_source", "target_field", "source_field")
                  if name in ctx.query}
    has_logic = bool(conditions or anchor)
    constructs = ctx.query.get("construct_types") or list(CONSTRUCTS[1:] if has_logic else CONSTRUCTS[:1])
    rows = [deepcopy(row) for row in analysis["logical_matches"] if row["construct_type"] in constructs]
    mode = ctx.query.get("selector_mode", "identifier")
    values_by_dimension = {
        "write_target": lambda row: [row["write_target"]] if row.get("write_target") else [],
        "read_source": lambda row: row["read_sources"],
        "target_field": lambda row: row["target_fields"],
        "source_field": lambda row: row["source_fields"],
    }
    names = sorted({name for row in rows for getter in values_by_dimension.values()
                    for name in getter(row) if name})
    regex_hits, regex_diagnostics = defaultdict(set), []
    if mode == "regex" and conditions:
        from .query_pattern_worker import prepare_patterns, match_rows, PatternTimeout
        patterns = []
        for dimension, value in conditions.items():
            pattern = prepare_patterns(value, split=False)[0]
            pattern["pattern_id"] = dimension
            patterns.append(pattern)
            if pattern["compile_fallback"]:
                regex_diagnostics.append({"code": "regex_literal_fallback", "scope": dimension,
                                          "message": "Invalid regular expression treated literally"})
        try:
            for hit in match_rows(patterns, names, timeout=max(0.01, min(
                ctx.settings["regex_timeout_seconds"], ctx.deadline - __import__("time").monotonic()))):
                regex_hits[hit["pattern_id"]].add(names[hit["row_index"]])
        except PatternTimeout as exc:
            raise QueryError("timeout", "Structured selector matching exceeded its time allowance") from exc

    def identifier_match(wanted, available, dimension=None):
        wanted = wanted.casefold()
        exact = [name for name in available if name.casefold() == wanted]
        if exact:
            return True
        if "." in wanted:
            return False
        # Scope is the current statement/query, never the complete multi-statement document.
        candidates = {name.casefold() for name in available if name.rsplit(".", 1)[-1].casefold() == wanted}
        if len(candidates) > 1 and dimension:
            diagnostic = {"code": "ambiguous_selector", "scope": dimension,
                          "message": f"Short identifier {wanted!r} has multiple scoped bindings",
                          "candidates": sorted(candidates)[:5]}
            if diagnostic not in regex_diagnostics:
                regex_diagnostics.append(diagnostic)
        return len(candidates) == 1

    anchor_names = set()
    if anchor:
        raw = ctx.projection.assets.nodes[anchor["node_id"]].raw
        obj = raw.get("object", {})
        if anchor.get("physical_name"):
            anchor_names.add(anchor["physical_name"])
        else:
            canonical = obj.get("fully_qualified_name") or (
                f"{obj['schema']}.{obj['name']}" if obj.get("schema") and obj.get("name") else obj.get("name"))
            if canonical:
                anchor_names.add(canonical)
            anchor_names.update(v["fully_qualified_name"] for v in obj.get("physical_variants", [])
                                if isinstance(v, dict) and v.get("fully_qualified_name"))
    anchor_cache = {}

    def anchor_match(available):
        from .logical_assets import resolve_node_info
        if any(identifier_match(name, available) for name in anchor_names):
            return True
        if anchor.get("identity_scope") == "physical":
            return False
        for name in available:
            if name not in anchor_cache:
                try:
                    anchor_cache[name] = resolve_node_info(ctx.projection.assets, name,
                                                          allow_time_variant=True)["node_id"] == anchor["node_id"]
                except (KeyError, ValueError):
                    anchor_cache[name] = False
            if anchor_cache[name]:
                return True
        return False

    full, partial = [], []
    for row in rows:
        matched, unmatched = [], []
        for dimension, wanted in conditions.items():
            available = values_by_dimension[dimension](row)
            success = bool(set(available) & regex_hits[dimension]) if mode == "regex" else identifier_match(wanted, available, dimension)
            (matched if success else unmatched).append(dimension)
        if anchor:
            available = ([row["write_target"]] if row.get("write_target") else []) + row["read_sources"]
            success = anchor_match(available)
            (matched if success else unmatched).append("target_node")
        row.update(condition_match="partial" if unmatched else "all",
                   partial_condition_match=bool(unmatched), matched_conditions=matched, unmatched_conditions=unmatched)
        if not unmatched:
            full.append(row)
        elif matched and ctx.query.get("allow_partial_matches", True):
            # Auto anchor alone cannot recall unrelated tables.
            if conditions:
                partial.append(row)
    selected = full if full else partial
    if constructs != ["step_outline"]:
        selected.sort(key=lambda row: (-len(row["matched_conditions"]), row["step_index"],
                                       row["focus_char_range"], CONSTRUCTS.index(row["construct_type"])))
    return selected, regex_diagnostics


def _read_query(ctx, metadata, lines):
    return {"tool": "read_file", "arguments": {
        "path": metadata["abs_path"], "offset": lines[0],
        "limit": min(2000, max(1, lines[1] - lines[0] + 1)),
        "expected_catalog_fingerprint": ctx.fingerprint}}


def _decorate(ctx, metadata, row, content):
    row = deepcopy(row)
    lo, hi = row["focus_char_range"]
    focus_text = content[lo:hi]
    preview_start = 0
    if len(focus_text) > 240:
        for key in ("target_field", "source_field", "write_target", "read_source"):
            wanted = ctx.query.get(key)
            if not wanted or ctx.query.get("selector_mode", "identifier") == "regex":
                continue
            found = re.search(r"(?<![\w$])" + re.escape(wanted.rsplit(".", 1)[-1]) + r"(?![\w$])", focus_text, re.I)
            if found:
                preview_start = max(0, found.start() - 60)
                break
    row["excerpt"] = focus_text[preview_start:preview_start + 240]
    row["excerpt_char_range"] = [lo + preview_start, min(hi, lo + preview_start + 240)]
    row["preview_truncated"] = preview_start > 0 or preview_start + 240 < len(focus_text)
    row["read_query"] = _read_query(ctx, metadata, row["statement_lines"])
    row["version_id"] = metadata["version_id"]
    for location in row["related_locations"]:
        if "version_id" not in location:
            location.update(version_id=metadata["version_id"], abs_path=metadata["abs_path"],
                            read_query=_read_query(ctx, metadata, location["line_range"]))
    for key in ("read_sources", "source_fields", "target_fields", "rule_branch_ranges"):
        if key in row and len(row[key]) > 20:
            row.setdefault("list_counts", {})[key] = len(row[key])
            row[key] = row[key][:20]
            row["list_truncated"] = True
    if len(row["related_locations"]) > 8:
        row.setdefault("list_counts", {})["related_locations"] = len(row["related_locations"])
        # Preserve foreign-document entry points before same-statement context:
        # the latter can always be recovered by the complete statement read_query.
        row["related_locations"].sort(key=lambda location: location.get("version_id") == metadata["version_id"])
        row["related_locations"] = row["related_locations"][:8]
        row["list_truncated"] = True
    row["logical_summary"] = row["logical_summary"][:160]
    return row




def _ddl_index(content, version_id):
    lexer = _Analyzer(content, None, version_id, "ddl-candidates")
    result = []
    for begin, end in lexer.split(0, len(lexer.tokens), ";"):
        if begin >= end or lexer.tokens[begin].lower != "create":
            continue
        lo, hi = lexer.span(begin, end)
        parsed = analyze_sql(content[lo:hi], source_version_id=version_id,
                             unit_id=f"ddl-candidate:{version_id}:{lo}")
        for write in parsed["writes"]:
            if write["op_type"] == "CREATE_TABLE" and write["target_columns_explicit"] and write["target_columns"]:
                result.append({"physical_target": write["physical_target"],
                               "column_count": len(write["target_columns"]),
                               "char_range": [lo + write["char_range"][0], lo + write["char_range"][1]]})
    return result


def _cross_version_ddl_candidates(ctx, matches, current_version, explicit_candidates):
    """Discover registered DDL locations; shared table linkage is NOT applicability proof."""
    from .logical_assets import resolve_node_info
    targets = sorted({row["write_target"] for row in matches
                      if row.get("binding_kind") == "unbound_projection" and row.get("write_target")})
    if not targets:
        return
    by_target, candidate_ids = {}, {tid for tid, _ in explicit_candidates}
    for target in targets:
        try:
            info = resolve_node_info(ctx.projection.assets, target, allow_time_variant=False)
            node_id = info["node_id"]
        except (KeyError, ValueError):
            node_id = None
        by_target[target] = {"node_id": node_id, "locations": []}
        if node_id:
            candidate_ids.update(row["text_id"] for row in ctx.projection._linked(
                ctx.projection._node_targets(node_id)) if row["kind"] == "script")
            candidate_ids.update(ctx.projection.assets.nodes[node_id].raw.get("sql_script_refs", []))
    for vid, (tid, version) in _versions(ctx.projection.assets).items():
        if tid not in candidate_ids or vid == current_version:
            continue
        language = version.get("language") or Path(version.get("code_path", "")).suffix.lstrip(".")
        if language.casefold() not in {"sql", "hive", "hivesql", "sparksql", "spark_sql", "mysql", "postgresql", "plsql", "tsql"}:
            continue
        ctx.check_time()
        metadata, content, _ = ctx.snapshot.read_script(tid, version)
        index = ctx.snapshot.cached_analysis(
            "ddl-candidate-index/1", vid, metadata["content_sha256"], lambda: _ddl_index(content, vid))
        starts = _line_starts(content)
        for ddl in index:
            if ddl["physical_target"] in by_target:
                lines = _lines(starts, ddl["char_range"])
                by_target[ddl["physical_target"]]["locations"].append({
                    "relation": "ddl_candidate", "applicability": "unverified_other_version",
                    "version_id": vid, "script_id": tid, "abs_path": metadata["abs_path"],
                    "char_range": ddl["char_range"], "line_range": lines,
                    "column_count": ddl["column_count"], "read_query": _read_query(ctx, metadata, lines)})
    for row in matches:
        target = row.get("write_target")
        if row.get("binding_kind") != "unbound_projection" or target not in by_target:
            continue
        locations = by_target[target]["locations"]
        row["related_locations"].extend(deepcopy(locations[:2]))
        row["ddl_candidate_count"] = len(locations)
        row["ddl_candidate_scope"] = "explicit_and_node_linked_registered_versions"
        if len(locations) > 2:
            row["list_truncated"] = True
            if by_target[target]["node_id"]:
                row["ddl_candidates_query"] = ctx.continuation(
                    scripts=None, target_node=by_target[target]["node_id"],
                    construct_types=["write_statement"], write_target=target, read_source=None,
                    source_field=None, target_field=None, document_offset=0, match_offset=None,
                    max_matches_per_script=20)
            else:
                row["ddl_candidates_query"] = ctx.continuation(
                    construct_types=["write_statement"], write_target=target, read_source=None,
                    source_field=None, target_field=None, document_offset=0, match_offset=None,
                    max_matches_per_script=20)


def run(assets, **query):
    """Canonical v2 entry; normalization and admission are owned by query_contracts."""
    from .query_contracts import QueryContext, QueryError
    ctx = QueryContext(assets, "db_kb_inspect_script", query)
    candidates, anchor, unresolved = _selection(ctx)
    offset = query.get("document_offset", 0)
    if offset > len(candidates):
        raise QueryError("invalid_cursor", "document_offset exceeds the registered version set")
    out = ctx.base()
    out.update(documents={}, unresolved_inputs=unresolved)
    match_offset = query.get("match_offset", 0)
    has_logic = bool(anchor or any(key in query for key in
                                  ("write_target", "read_source", "target_field", "source_field")))
    constructs = query.get("construct_types") or list(CONSTRUCTS[1:] if has_logic else CONSTRUCTS[:1])
    limit = query.get("max_matches_per_script", 100 if constructs == ["step_outline"] else 20)
    doc_cache = {}
    for tid, version in candidates[offset:offset + 5]:
        ctx.check_time()
        metadata, content, encoding = ctx.snapshot.read_script(tid, version)
        language = version.get("language") or Path(metadata["code_path"]).suffix.lstrip(".")
        analyzed = ctx.snapshot.cached_analysis(
            PARSER_VERSION + ":" + language, version["version_id"], metadata["content_sha256"],
            lambda: analyze_script(content, language, version["version_id"]))
        ctx.check_time()
        try:
            matches, regex_diagnostics = _filter_matches(ctx, analyzed, anchor)
            _cross_version_ddl_candidates(ctx, matches, version["version_id"], candidates)
        except QueryError as exc:
            if exc.code != "timeout":
                raise
            # A matcher phase timeout is local to this document; a total deadline
            # still aborts at check_time rather than mixing unfinished snapshots.
            ctx.check_time()
            matches, regex_diagnostics = [], []
            analyzed = {**analyzed, "parse_status": "error", "diagnostics": [
                *analyzed["diagnostics"], {"code": "document_timeout", "message": str(exc)}]}
        if match_offset > len(matches):
            raise QueryError("invalid_cursor", "match_offset exceeds this version's logical matches")
        document = {key: metadata[key] for key in (
            "script_id", "version_id", "source_version_id", "document_id", "code_path", "abs_path", "content_sha256"
        ) if key in metadata}
        document.update(language=language, encoding=encoding, total_lines=len(content.splitlines()),
                        parse_status=analyzed["parse_status"], step_count=analyzed["step_count"],
                        logical_matches=[], logical_match_count=len(matches),
                        diagnostic_count=len(analyzed["diagnostics"]) + len(regex_diagnostics))
        doc_cache[version["version_id"]] = (document, matches, analyzed, content)
        document["matches_page"] = ctx.page("logical_matches", match_offset, limit, 0, len(matches))
        if matches[match_offset:]:
            document["matches_page"]["next_query"] = ctx.continuation(
                scripts=[version["version_id"]], document_offset=0, match_offset=match_offset)
        trial = deepcopy(out)
        trial["documents"][version["version_id"]] = document
        trial["page"] = ctx.page("documents", offset, 5, len(trial["documents"]), len(candidates))
        if not ctx.fits(trial):
            if not out["documents"]:
                raise QueryError("response_item_too_large", "Version metadata does not fit the requested output budget",
                                 recovery=[{"tool": ctx.tool, "arguments": {**query, "max_output_chars": 48000}}])
            break
        out = trial
        important = [d for d in analyzed["diagnostics"] if d["code"] == "document_timeout"]
        for diagnostic in (important + analyzed["diagnostics"][:5] + regex_diagnostics):
            brief = {"scope": version["version_id"],
                                       "code": diagnostic["code"],
                                       "message": str(diagnostic.get("detail") or diagnostic.get("message") or diagnostic["code"])[:160],
                                       **({"char_range": diagnostic["char_range"]} if "char_range" in diagnostic else {})}
            out["diagnostics"].append(brief)
            if not ctx.fits(out):
                out["diagnostics"].pop()
                break
        if analyzed["parse_status"] != "complete":
            out["coverage"]["complete"] = False
            out["coverage"]["reasons"].append(f"parse_{analyzed['parse_status']}:{version['version_id']}")
            out["documents"][version["version_id"]]["recovery_queries"] = [
                _read_query(ctx, metadata, [1, min(200, max(1, len(content.splitlines())))])]
        if any(d["code"] == "ambiguous_selector" for d in regex_diagnostics):
            out["coverage"]["complete"] = False
            out["coverage"]["reasons"].append(f"ambiguous_selector:{version['version_id']}")
    # Fair round-robin across the selected prefix; never skip an oversized logical item.
    stopped = set()
    while True:
        progressed = False
        for vid, document in out["documents"].items():
            if vid in stopped:
                continue
            metadata, matches, _, content = doc_cache[vid]
            returned = len(document["logical_matches"])
            index = match_offset + returned
            if returned >= limit or index >= len(matches):
                stopped.add(vid)
                continue
            row = _decorate(ctx, metadata, matches[index], content)
            document["logical_matches"].append(row)
            document["matches_page"] = ctx.page("logical_matches", match_offset, limit, returned + 1, len(matches))
            if index + 1 < len(matches):
                document["matches_page"]["next_query"] = ctx.continuation(
                    scripts=[vid], document_offset=0, match_offset=index + 1)
            if ctx.fits(out):
                progressed = True
            else:
                document["logical_matches"].pop()
                document["matches_page"] = ctx.page("logical_matches", match_offset, limit, returned, len(matches))
                document["matches_page"]["next_query"] = ctx.continuation(
                    scripts=[vid], document_offset=0, match_offset=index)
                stopped.add(vid)
        if not progressed:
            break
    out["page"] = ctx.page("documents", offset, 5, len(out["documents"]), len(candidates))
    if unresolved:
        out["coverage"]["complete"] = False
        out["coverage"]["reasons"].append("unresolved_inputs")
    def final_reasons():
        out["partial_reasons"] = [f"documents.{vid}.matches_page" for vid, doc in out["documents"].items()
                                  if doc["matches_page"]["has_more"]]
        if out["page"]["has_more"]:
            out["partial_reasons"].append("page")
        if not out["coverage"]["complete"]:
            out["partial_reasons"].append("coverage_incomplete")

    final_reasons()
    while not ctx.fits(out):
        nonempty = [(vid, doc) for vid, doc in out["documents"].items() if doc["logical_matches"]]
        if nonempty:
            vid, doc = max(nonempty, key=lambda pair: len(pair[1]["logical_matches"]))
            doc["logical_matches"].pop()
            returned = len(doc["logical_matches"])
            doc["matches_page"] = ctx.page("logical_matches", match_offset, limit, returned, doc["logical_match_count"])
            doc["matches_page"]["next_query"] = ctx.continuation(
                scripts=[vid], document_offset=0, match_offset=match_offset + returned)
        elif len(out["documents"]) > 1:
            out["documents"].pop(next(reversed(out["documents"])))
            out["page"] = ctx.page("documents", offset, 5, len(out["documents"]), len(candidates))
        else:
            raise QueryError("response_item_too_large", "Minimal inspection result does not fit the requested budget",
                             recovery=[{"tool": ctx.tool, "arguments": {**query, "max_output_chars": 48000}}])
        final_reasons()
    # A single version cursor must either advance or return an actionable size error.
    if len(out["documents"]) == 1:
        doc = next(iter(out["documents"].values()))
        if doc["matches_page"]["has_more"] and not doc["logical_matches"]:
            raise QueryError("response_item_too_large", "One logical match exceeds the requested output budget",
                             recovery=[{"tool": "db_kb_inspect_script",
                                        "arguments": {**query, "max_output_chars": 48000}}])
    return ctx.finish(out, primary_count=sum(len(doc["logical_matches"]) for doc in out["documents"].values()))
