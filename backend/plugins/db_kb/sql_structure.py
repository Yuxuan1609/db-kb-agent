"""Conservative SQL structure and field evidence with original character offsets.

This module never executes SQL. Its small lexer preserves Unicode source spans,
and its query scopes distinguish physical inputs from CTE/derived output names.
Unsupported constructs produce diagnostics rather than invented target fields.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

from .processing_contracts import stable_id


VERSION = "sql-structure/1"
_TOKEN = re.compile(
    r"(?P<space>\s+)|(?P<comment>--[^\r\n]*|/\*[\s\S]*?\*/)"
    r"|(?P<string>'(?:''|\\[\s\S]|[^'])*')"
    r'|(?P<identifier>"(?:""|[^"])*"|`(?:``|[^`])*`)'
    r"|(?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"|(?P<word>[^\W\d]\w*)|(?P<symbol><=|>=|<>|!=|\|\||::|.)", re.UNICODE)
_KEYWORDS = set("""
    select distinct all from join inner outer left right full cross on using where
    group by having qualify order asc desc nulls first last limit offset fetch
    union intersect except as and or not is null true false case when then else
    end in between like ilike rlike regexp exists over partition rows range
    current row unbounded preceding following cast try_cast date timestamp interval
    int integer bigint smallint decimal numeric float double real varchar char
    string boolean bool text coalesce nullif with recursive into table overwrite
    create replace temporary temp view values insert lateral semi anti year month
    day hour minute second week quarter dow epoch precision varying timestamp_ntz
    nullsafe ignore respect time zone current_date current_timestamp current_time
    drop truncate alter rename delete if constraint primary foreign key references
""".split())
_CLAUSES = {"where", "group", "having", "qualify", "order", "limit", "offset", "fetch"}
_JOIN_WORDS = {"join", "inner", "outer", "left", "right", "full", "cross", "semi", "anti"}


@dataclass(frozen=True)
class _Token:
    value: str
    kind: str
    start: int
    end: int

    @property
    def lower(self):
        return self.value.casefold()

    @property
    def identifier(self):
        if self.kind == "identifier":
            quote = self.value[0]
            return self.value[1:-1].replace(quote * 2, quote).casefold()
        return self.value.casefold()


def _unique(items):
    result = []
    seen = set()
    for item in items:
        key = repr(item)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _merge_ranges(ranges):
    result = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1]:
            result[-1][1] = max(end, result[-1][1])
        else:
            result.append([start, end])
    return result


class _Analyzer:
    def __init__(self, text, known_columns, source_version_id, unit_id):
        self.text = text
        self.tokens = [_Token(m[0], m.lastgroup, m.start(), m.end())
                       for m in _TOKEN.finditer(text) if m.lastgroup not in {"space", "comment"}]
        self.known_columns = {name.casefold(): list(columns) for name, columns in (known_columns or {}).items()}
        self.result = {"schema_version": VERSION, "status": "complete", "diagnostics": [],
                       "source_version_id": source_version_id, "unit_id": unit_id,
                       "query_blocks": [], "cte_definitions": [], "writes": [], "observed_fields": [],
                       "field_candidates": [], "field_mappings": [], "literal_groups": [],
                       "lifecycle": [],
                       "required_ranges": [], "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
        self.pairs = {}
        self.query_children = []
        opened = []
        for index, token in enumerate(self.tokens):
            if token.value == "(":
                opened.append(index)
            elif token.value == ")":
                if opened:
                    self.pairs[opened.pop()] = index
                else:
                    self.warn("unbalanced_parenthesis", index, index + 1)
        for index in opened:
            self.warn("unbalanced_parenthesis", index, len(self.tokens))
        for index, token in enumerate(self.tokens):
            if token.kind == "symbol" and token.value in {"'", '"', "`", "$", "{"}:
                self.warn("opaque_or_unterminated_syntax", index, index + 1)
            if token.value == "/" and index + 1 < len(self.tokens) and self.tokens[index + 1].value == "*":
                self.warn("unterminated_comment", index, len(self.tokens))

    def span(self, start, end):
        if start >= end:
            point = self.tokens[start].start if start < len(self.tokens) else len(self.text)
            return [point, point]
        return [self.tokens[start].start, self.tokens[end - 1].end]

    def raw(self, start, end):
        lo, hi = self.span(start, end)
        return self.text[lo:hi]

    def warn(self, code, start, end, detail=None):
        self.result["status"] = "partial"
        self.result["diagnostics"].append({"code": code, "char_range": self.span(start, end),
                                           "detail": detail or code.replace("_", " ")})

    def top(self, start, end):
        while start < end:
            yield start
            start = self.pairs.get(start, start) + 1

    def split(self, start, end, delimiter=","):
        begin = start
        for index in self.top(start, end):
            if self.tokens[index].lower == delimiter:
                yield begin, index
                begin = index + 1
        if begin < end:
            yield begin, end

    def name(self, start, end):
        if start >= end or self.tokens[start].kind not in {"word", "identifier"}:
            return None, start
        parts = [self.tokens[start].identifier]
        stop = start + 1
        while stop + 1 < end and self.tokens[stop].value == "." and (
                self.tokens[stop + 1].kind in {"word", "identifier"} or self.tokens[stop + 1].value == "*"):
            parts.append(self.tokens[stop + 1].identifier)
            stop += 2
        return ".".join(parts), stop

    def column_names(self, start, end):
        columns = []
        for begin, finish in self.split(start, end):
            if finish != begin + 1 or self.tokens[begin].kind not in {"word", "identifier"}:
                self.warn("invalid_column_list", begin, finish)
                return None
            columns.append(self.tokens[begin].identifier)
        if not columns or len(set(columns)) != len(columns):
            self.warn("invalid_column_list", start, end)
            return None
        return columns

    def strip_parentheses(self, start, end):
        while start < end and self.tokens[start].value == "(" and self.pairs.get(start) == end - 1:
            start, end = start + 1, end - 1
        return start, end

    def with_clause(self, start, end, inherited):
        ctes = dict(inherited)
        if start >= end or self.tokens[start].lower != "with":
            return start, ctes
        index = start + 1
        if index < end and self.tokens[index].lower == "recursive":
            self.warn("recursive_cte", start, end)
            index += 1
        while index < end:
            name, stop = self.name(index, end)
            if not name:
                self.warn("invalid_cte", index, end)
                return end, ctes
            columns = None
            if stop in self.pairs:
                close = self.pairs[stop]
                columns = self.column_names(stop + 1, close) or []
                stop = close + 1
            if stop + 1 >= end or self.tokens[stop].lower != "as" or stop + 1 not in self.pairs:
                self.warn("invalid_cte", index, end)
                return end, ctes
            begin, finish = stop + 2, self.pairs[stop + 1]
            # Register a placeholder so recursive references cannot become physical tables.
            ctes[name] = {"kind": "cte", "name": name, "outputs": [], "query_block_ids": []}
            relation = self.query(begin, finish, {}, ctes)
            if columns is not None:
                if len(columns) != len(relation["outputs"]):
                    self.warn("cte_column_count", index, finish)
                else:
                    relation["outputs"] = [{**row, "output_name": col}
                                           for row, col in zip(relation["outputs"], columns)]
            ctes[name] = {**relation, "kind": "cte", "name": name}
            self.result["cte_definitions"].append({
                "name": name, "char_range": self.span(index, finish + 1),
                "definition_range": self.span(begin, finish),
                "query_block_ids": list(relation["query_block_ids"]),
                "output_names": [row["output_name"] for row in relation["outputs"]],
            })
            index = finish + 1
            if index >= end or self.tokens[index].value != ",":
                return index, ctes
            index += 1
        return index, ctes

    def query(self, start, end, parent_scope, ctes):
        start, end = self.strip_parentheses(start, end)
        start, ctes = self.with_clause(start, end, ctes)
        branches = []
        begin = start
        for index in self.top(start, end):
            if self.tokens[index].lower in {"union", "intersect", "except"}:
                if self.tokens[index].lower != "union":
                    self.warn("set_operator_semantics", index, index + 1)
                branches.append((begin, index))
                begin = index + 1
                if begin < end and self.tokens[begin].lower in {"all", "distinct"}:
                    begin += 1
        branches.append((begin, end))
        parsed = [self.select(a, b, parent_scope, ctes) for a, b in branches]
        outputs = list(parsed[0]["outputs"])
        if any(len(part["outputs"]) != len(outputs) for part in parsed):
            self.warn("set_column_count", start, end)
            outputs = []
        elif len(parsed) > 1:
            outputs = [{**row, "sources": _unique([source for branch in parsed
                                                    for source in branch["outputs"][index]["sources"]]),
                        "branches": [branch["outputs"][index] for branch in parsed]}
                       for index, row in enumerate(outputs)]
        return {"kind": "derived", "outputs": outputs,
                "query_block_ids": [qid for part in parsed for qid in part["query_block_ids"]]}

    def read_relation(self, start, end, scope, ctes):
        if start in self.pairs:
            close = self.pairs[start]
            relation = self.query(start + 1, close, scope, ctes)
            stop, name = close + 1, None
        else:
            name, stop = self.name(start, end)
            if not name:
                self.warn("unresolved_source", start, min(start + 1, end))
                return None, start + 1
            if stop in self.pairs:
                self.warn("table_function", start, self.pairs[stop] + 1)
                relation = {"kind": "unknown", "name": name, "outputs": []}
                stop = self.pairs[stop] + 1
            elif name in ctes:
                relation = dict(ctes[name])
            else:
                relation = {"kind": "physical", "table": name, "name": name}
        alias = None
        if stop < end and self.tokens[stop].lower == "as":
            stop += 1
            if stop < end:
                alias, stop = self.tokens[stop].identifier, stop + 1
        elif stop < end and self.tokens[stop].kind in {"word", "identifier"} and self.tokens[stop].lower not in _KEYWORDS:
            alias, stop = self.tokens[stop].identifier, stop + 1
        relation.update(alias=alias or (name.rsplit(".", 1)[-1] if name else None), char_range=self.span(start, stop))
        return relation, stop

    def sources(self, start, end, parent_scope, ctes):
        scope, relations, joins = dict(parent_scope), [], []
        scope["__local_sources__"] = relations
        index = start
        pending_join = None
        while index < end:
            word = self.tokens[index].lower
            if word in _JOIN_WORDS or word == ",":
                if word != ",":
                    if pending_join and "right_alias" in pending_join:
                        joins.append(pending_join)
                        pending_join = None
                    pending_join = pending_join or {"kind": [], "char_range": self.span(index, index + 1)}
                    pending_join["kind"].append(word)
                index += 1
                continue
            if word in {"on", "using"}:
                stop = next((i for i in self.top(index + 1, end) if self.tokens[i].lower in _JOIN_WORDS or self.tokens[i].value == ","), end)
                condition = pending_join or {"kind": ["join"]}
                condition.update(condition_kind=word, char_range=self.span(index, stop))
                condition["sources"] = self.references(index + 1, stop, scope, ctes)
                condition["keys"] = self.join_keys(index + 1, stop, scope)
                if word == "using":
                    self.warn("using_columns_require_binding", index, stop)
                joins.append(condition)
                pending_join = None
                index = stop
                continue
            relation, stop = self.read_relation(index, end, scope, ctes)
            if relation:
                relations.append(relation)
                if pending_join:
                    pending_join["right_alias"] = relation["alias"]
                if relation["alias"]:
                    scope[relation["alias"]] = relation
                if relation.get("table"):
                    scope[relation["table"]] = relation
            index = max(stop, index + 1)
        if pending_join:
            joins.append(pending_join)
        return scope, relations, joins

    def join_keys(self, start, end, scope):
        keys = []
        for index in range(start + 1, end - 1):
            if self.tokens[index].value != "=":
                continue
            left = index - 1
            while left - 2 >= start and self.tokens[left - 1].value == ".":
                left -= 2
            left_name, left_end = self.name(left, index)
            right_name, right_end = self.name(index + 1, end)
            if not left_name or left_end != index or not right_name:
                continue
            # Expressions around the identifiers need a separate mapping rule.
            if left > start and self.tokens[left - 1].value in {"+", "-", "*", "/", "(", "::"}:
                continue
            if right_end < end and self.tokens[right_end].value in {"+", "-", "*", "/", "(", "::"}:
                continue
            a = self.resolve(left_name, left, index, scope)
            b = self.resolve(right_name, index + 1, right_end, scope)
            if len(a) == len(b) == 1:
                keys.append({"left": a[0], "right": b[0], "char_range": self.span(left, right_end)})
        return keys

    def resolve(self, name, start, end, scope):
        if name.endswith(".*") or name == "*":
            self.warn("unexpanded_star", start, end)
            return []
        qualifier, _, column = name.rpartition(".")
        if qualifier:
            relation = scope.get(qualifier)
        else:
            local = scope.get("__local_sources__")
            relations = {id(row): row for row in (local if local is not None else scope.values())}
            relation = next(iter(relations.values())) if len(relations) == 1 else None
            column = name
        if not relation:
            self.warn("unresolved_column", start, end, name)
            return []
        if relation["kind"] == "physical":
            source = {"table": relation["table"], "column": column, "char_range": self.span(start, end)}
            self.result["observed_fields"].append(source)
            return [source]
        matches = [row for row in relation.get("outputs", []) if row["output_name"] == column]
        if len(matches) != 1:
            self.warn("unresolved_derived_column", start, end, name)
            return []
        return matches[0]["sources"]

    def references(self, start, end, scope, ctes, output_aliases=None):
        result = []
        index = start
        while index < end:
            token = self.tokens[index]
            if token.value == "(" and index in self.pairs:
                close = self.pairs[index]
                first = index + 1
                if first < close and self.tokens[first].lower in {"select", "with"}:
                    subquery = self.query(first, close, scope, ctes)
                    if self.query_children:
                        self.query_children[-1].extend(subquery["query_block_ids"])
                    result.extend(source for row in subquery["outputs"] for source in row["sources"])
                    index = close + 1
                    continue
            if token.kind not in {"word", "identifier"} or token.lower in _KEYWORDS:
                index += 1
                continue
            name, stop = self.name(index, end)
            function = stop < end and self.tokens[stop].value == "("
            cast_type = index > start and self.tokens[index - 1].lower in {"as", "::"}
            if not function and not cast_type:
                if output_aliases and name in output_aliases:
                    result.extend(output_aliases[name])
                else:
                    result.extend(self.resolve(name, index, stop, scope))
            index = stop
        return _unique(result)

    def select(self, start, end, parent_scope, ctes):
        start, end = self.strip_parentheses(start, end)
        if start >= end or self.tokens[start].lower != "select":
            self.warn("unsupported_query", start, end)
            return {"outputs": [], "query_block_ids": []}
        reference_children = []
        self.query_children.append(reference_children)
        indices = list(self.top(start + 1, end))
        trailing = next((i for i in indices if self.tokens[i].kind == "word"
                         and self.tokens[i].lower in {"drop", "truncate", "create", "insert", "alter", "rename"}
                         and self.tokens[i - 1].value != "."), None)
        if trailing is not None:
            self.warn("multiple_statements_without_delimiter", trailing, end)
            self.fallback_lifecycle(trailing, end)
            end = trailing
            indices = [i for i in indices if i < end]
        from_index = next((i for i in indices if self.tokens[i].lower == "from"), end)
        clause_indices = [i for i in indices if self.tokens[i].lower in _CLAUSES]
        source_end = next((i for i in clause_indices if i > from_index), end)
        scope, sources, joins = self.sources(from_index + 1, source_end, parent_scope, ctes) if from_index < end else (dict(parent_scope), [], [])
        projection_end = min([from_index, *clause_indices, end])
        projection_start = start + 1
        if projection_start < projection_end and self.tokens[projection_start].lower in {"all", "distinct"}:
            projection_start += 1
        outputs = []
        for begin, finish in self.split(projection_start, projection_end):
            alias = None
            top = list(self.top(begin, finish))
            aliases = [i for i in top if self.tokens[i].lower == "as"]
            expr_end = finish
            if aliases and aliases[-1] + 2 == finish:
                expr_end = aliases[-1]
                alias = self.tokens[finish - 1].identifier
            elif finish - begin > 1 and self.tokens[finish - 1].kind in {"word", "identifier"} and (
                    self.tokens[finish - 1].lower not in _KEYWORDS and self.tokens[finish - 2].value not in {".", "+", "-", "*", "/", "%", "=", "<", ">", "||", "::"}):
                alias, expr_end = self.tokens[finish - 1].identifier, finish - 1
            name, name_end = self.name(begin, expr_end)
            if alias is None and name and name_end == expr_end and not name.endswith(".*"):
                alias = name.rsplit(".", 1)[-1]
            if self.raw(begin, expr_end) == "*":
                self.warn("unexpanded_star", begin, expr_end)
            refs = self.references(begin, expr_end, scope, ctes)
            outputs.append({"output_name": alias, "sources": refs, "char_range": self.span(begin, expr_end),
                            "full_char_range": self.span(begin, finish),
                            "alias_range": self.span(finish - 1, finish) if expr_end < finish else None,
                            "ordinal": len(outputs) + 1,
                            "expression": self.raw(begin, expr_end)})
        aliases = {o["output_name"]: o["sources"] for o in outputs if o["output_name"]}
        clauses = []
        for index, begin in enumerate(clause_indices):
            finish = clause_indices[index + 1] if index + 1 < len(clause_indices) else end
            clauses.append({"kind": self.tokens[begin].lower, "char_range": self.span(begin, finish),
                            "sources": self.references(begin + 1, finish, scope, ctes, aliases)})
        windows = []
        for index in range(projection_start, projection_end):
            if self.tokens[index].lower == "over" and index + 1 in self.pairs:
                windows.append({"char_range": self.span(index, self.pairs[index + 1] + 1)})
        block = {"query_block_id": stable_id("query", [self.result["unit_id"], self.result["text_sha256"], self.span(start, end)]),
                 "char_range": self.span(start, end), "sources": sources, "outputs": outputs,
                 "joins": joins, "clauses": clauses, "windows": windows,
                 "dependency_query_block_ids": list(dict.fromkeys([
                     *reference_children, *(qid for source in sources for qid in source.get("query_block_ids", []))])),
                 "distinct": start + 1 < end and self.tokens[start + 1].lower == "distinct",
                 "projection_range": self.span(start, projection_end),
                 "from_range": self.span(from_index, source_end) if from_index < end else None}
        self.result["query_blocks"].append(block)
        self.query_children.pop()
        return {"outputs": outputs, "query_block_ids": [block["query_block_id"]]}

    def declaration(self, start, end, table):
        columns = []
        for begin, finish in self.split(start, end):
            if self.tokens[begin].lower in {"primary", "foreign", "constraint", "unique", "check", "key"}:
                continue
            name, stop = self.name(begin, finish)
            if not name or stop == finish:
                self.warn("invalid_column_declaration", begin, finish)
                continue
            type_end = next((i for i in self.top(stop, finish) if self.tokens[i].lower in {
                "not", "null", "default", "primary", "unique", "comment", "references", "check"}), finish)
            columns.append(name)
            self.result["field_candidates"].append({"table": table, "column": name, "origin": "ddl_declared",
                                                     "data_type": self.raw(stop, type_end), "char_range": self.span(begin, finish)})
        return columns

    def values(self, start, end, target, columns):
        rows = []
        widths = set()
        for begin, finish in self.split(start + 1, end):
            if begin in self.pairs and self.pairs[begin] == finish - 1:
                rows.append(self.span(begin, finish))
                widths.add(len(list(self.split(begin + 1, finish - 1))))
            else:
                self.warn("unsupported_values_row", begin, finish)
        span = self.span(start, end)
        self.result["literal_groups"].append({"kind": "initialization_values", "table": target,
                                               "columns": columns, "row_count": len(rows), "item_ranges": rows,
                                               "char_range": span, "sha256": hashlib.sha256(self.text[span[0]:span[1]].encode("utf-8")).hexdigest()})
        if len(widths) != 1 or (columns and widths != {len(columns)}):
            self.warn("values_column_count", start, end)

    def fallback_lifecycle(self, start, end):
        """Locate explicit object boundaries without claiming branch execution.

        This deliberately ignores quoted SQL strings. Events discovered inside
        routines or otherwise unsupported syntax are candidate barriers, never
        unconditional execution facts.
        """
        for index in range(start, end):
            op = self.tokens[index].lower
            if op not in {"drop", "truncate", "alter", "rename"}:
                continue
            target_start = index + 1
            if target_start >= end or self.tokens[target_start].lower not in {"table", "view"}:
                continue
            target_start += 1
            while target_start < end and self.tokens[target_start].lower in {"if", "exists", "only"}:
                target_start += 1
            target, stop = self.name(target_start, end)
            if not target or (stop < end and self.tokens[stop].value in {"$", "{", "."}):
                continue
            event = {"op_type": op.upper(), "physical_target": target,
                     "conditional": True, "partial": True, "control_flow": "unresolved"}
            if op in {"alter", "rename"}:
                if stop < end and self.tokens[stop].lower == "rename":
                    stop += 1
                if stop >= end or self.tokens[stop].lower != "to":
                    continue
                new_name, next_stop = self.name(stop + 1, end)
                if not new_name or (next_stop < end and self.tokens[next_stop].value in {"$", "{", "."}):
                    continue
                event.update(op_type="RENAME", new_name=new_name)
                stop = next_stop
            event["char_range"] = self.span(index, stop)
            self.result["lifecycle"].append(event)

    def delete(self, start, end, ctes):
        """Bind a single DELETE target; unsupported multi-table forms stay partial."""
        if start + 2 >= end or self.tokens[start + 1].lower != 'from':
            self.warn('unsupported_delete', start, end)
            return
        relation, stop = self.read_relation(start + 2, end, {}, ctes)
        if not relation or relation.get('kind') != 'physical':
            self.warn('unresolved_delete_target', start + 2, end)
            return
        target = relation['table']
        if ctes:
            self.warn('delete_cte_requires_binding', start, end)
        if stop < end and self.tokens[stop].lower != 'where':
            self.warn('unsupported_delete_clause', stop, end)
        query_start = len(self.result['query_blocks'])
        predicate = None
        if stop < end and self.tokens[stop].lower == 'where':
            # Bare names may be procedure variables. Without a source schema,
            # do not manufacture columns such as v_date on the DELETE target.
            scope = {target: relation, relation['alias']: relation, '__local_sources__': []}
            fields = self.references(stop + 1, end, scope, ctes)
            predicate = {'char_range': self.span(stop, end), 'sources': fields}
            trailing = next((i for i in self.top(stop + 1, end) if self.tokens[i].kind == 'word'
                             and self.tokens[i].lower in {'delete', 'drop', 'truncate', 'create', 'insert', 'alter', 'rename'}
                             and self.tokens[i - 1].value != '.'), None)
            if trailing is not None:
                self.warn('multiple_statements_without_delimiter', trailing, end)
                self.fallback_lifecycle(trailing, end)
        blocks = self.result['query_blocks'][query_start:]
        reads = sorted({source['table'] for block in blocks for source in block['sources']
                        if source.get('kind') == 'physical'})
        self.result['writes'].append({
            'op_type': 'DELETE', 'physical_target': target, 'physical_reads': reads,
            'target_columns': [], 'target_columns_explicit': False,
            'char_range': self.span(start, end), 'header_range': self.span(start, stop),
            'query_block_ids': [block['query_block_id'] for block in blocks],
            'write_role': 'transformation', 'predicate': predicate,
            'full_overwrite': stop == end,
        })

    def statement(self, start, end):
        statement_start = start
        start, ctes = self.with_clause(start, end, {})
        if start >= end:
            return
        op = self.tokens[start].lower
        if op == 'delete':
            self.delete(start, end, ctes)
            return
        if op in {"drop", "truncate", "alter", "rename"}:
            index = start + 1
            if op != "truncate" and (index >= end or self.tokens[index].lower not in {"table", "view"}):
                self.warn("unsupported_lifecycle_object", start, end)
                return
            while index < end and self.tokens[index].lower in {"table", "view", "if", "exists", "only"}:
                index += 1
            target, stop = self.name(index, end)
            if not target:
                self.warn("unresolved_target", index, end)
                return
            event = {"op_type": op.upper(), "physical_target": target, "char_range": self.span(start, end)}
            if op in {"alter", "rename"}:
                if op == "alter" and stop < end and self.tokens[stop].lower == "rename":
                    stop += 1
                if stop >= end or self.tokens[stop].lower != "to":
                    self.warn("unsupported_alter", start, end)
                    return
                event["new_name"], _ = self.name(stop + 1, end)
                if not event["new_name"]:
                    self.warn("unresolved_rename_target", start, end)
                    return
                event["op_type"] = "RENAME"
            elif stop < end and self.tokens[stop].value == ",":
                self.warn("multiple_lifecycle_targets", stop, end)
                event["partial"] = True
            self.result["lifecycle"].append(event)
            return
        if op == "select":
            self.query(start, end, {}, ctes)
            return
        if op not in {"insert", "create"}:
            self.warn("unsupported_statement", start, end)
            self.fallback_lifecycle(start, end)
            return
        if op == "create" and not any(self.tokens[i].lower in {"table", "view"}
                                      for i in range(start + 1, min(start + 6, end))):
            self.warn("unsupported_create_object", start, end)
            return
        target_start = start + 1
        while target_start < end and self.tokens[target_start].lower in {
                "into", "overwrite", "table", "or", "replace", "temp", "temporary", "view", "if", "not", "exists"}:
            target_start += 1
        target, stop = self.name(target_start, end)
        if not target:
            self.warn("unresolved_target", target_start, end)
            return
        columns = []
        invalid_columns = False
        explicit_columns = False
        if stop in self.pairs:
            close = self.pairs[stop]
            if op == "create":
                columns = self.declaration(stop + 1, close, target)
            else:
                parsed_columns = self.column_names(stop + 1, close)
                invalid_columns = parsed_columns is None
                columns = parsed_columns or []
            explicit_columns = True
            stop = close + 1
        # Trino/Presto table properties use WITH (...), which is not a CTE.
        query_start = next((i for i in self.top(stop, end) if self.tokens[i].lower in {"select", "with", "values"}
                            and not (op == "create" and self.tokens[i].lower == "with" and i + 1 in self.pairs)), end)
        # CREATE TABLE ... AS (SELECT ...) is also common in the material set.
        if query_start == end:
            wrapped = next((i for i in self.top(stop, end) if i in self.pairs and i + 1 < end
                            and self.tokens[i + 1].lower in {"select", "with"}), None)
            if wrapped is not None:
                query_start = wrapped
        partitioned = any(self.tokens[i].lower == "partition" for i in self.top(stop, query_start))
        if partitioned:
            self.warn("partition_binding_requires_schema", stop, query_start)
        write = {"op_type": "CREATE_TABLE" if op == "create" else
                 "INSERT_OVERWRITE" if self.tokens[start + 1].lower == "overwrite" else "INSERT_INTO",
                 "physical_target": target, "target_columns": columns,
                 "target_columns_explicit": explicit_columns, "char_range": self.span(statement_start, end),
                 "header_range": self.span(start, query_start), "query_block_ids": [], "physical_reads": []}
        self.result["writes"].append(write)
        if op == "create" or write["op_type"] == "INSERT_OVERWRITE":
            self.result["lifecycle"].append({"op_type": write["op_type"], "physical_target": target,
                                               "char_range": write["char_range"], "partitioned": partitioned})
        if query_start == end:
            if op != "create":
                self.warn("missing_query", start, end)
            elif not explicit_columns:
                self.warn("unsupported_create_body", start, end)
            return
        if self.tokens[query_start].lower == "values":
            self.values(query_start, end, target, columns)
            for column in columns:
                self.result["field_candidates"].append({"table": target, "column": column,
                                                         "origin": "sql_projected", "char_range": write["header_range"]})
            write["write_role"] = "initialization"
            return
        relation = self.query(query_start, end, {}, ctes)
        write["query_block_ids"] = relation["query_block_ids"]
        write["write_role"] = "transformation"
        outputs = relation["outputs"]
        if not columns and op == "create":
            columns = [row["output_name"] for row in outputs]
        elif not columns and not partitioned:
            columns = self.known_columns.get(target, [])
        can_bind = bool(columns) and len(columns) == len(outputs) and all(columns) and len(set(columns)) == len(columns)
        can_bind = can_bind and not partitioned and not invalid_columns
        if not can_bind:
            self.warn("unbound_target_columns", start, end, target)
        else:
            write["target_columns"] = columns
            for column, output in zip(columns, outputs):
                span = output["char_range"]
                self.result["field_candidates"].append({"table": target, "column": column,
                                                         "origin": "sql_projected", "char_range": span,
                                                         "target_range": write["header_range"]})
                for branch in output.get("branches", [output]):
                    for source in branch["sources"]:
                        self.result["field_mappings"].append({"source_table": source["table"], "source_column": source["column"],
                                                              "target_table": target, "target_column": column,
                                                              "char_range": branch["char_range"], "source_range": source["char_range"],
                                                              "target_range": write["header_range"], "basis": "direct",
                                                              "support_ranges": [write["char_range"]],
                                                              "expression": branch["expression"]})
        blocks = {block["query_block_id"]: block for block in self.result["query_blocks"]}
        pending, visited, reads = list(write["query_block_ids"]), set(), set()
        while pending:
            qid = pending.pop()
            if qid in visited or qid not in blocks:
                continue
            visited.add(qid)
            block = blocks[qid]
            reads.update(source["table"] for source in block["sources"] if source["kind"] == "physical")
            pending.extend(block["dependency_query_block_ids"])
        write["physical_reads"] = sorted(reads)

    def rule_groups(self):
        case_stack = []
        for index, token in enumerate(self.tokens):
            if token.lower == "in" and index + 1 in self.pairs:
                close = self.pairs[index + 1]
                if index + 2 < close and self.tokens[index + 2].lower not in {"select", "with"}:
                    items = list(self.split(index + 2, close))
                    if all((b == a + 1 and (self.tokens[a].kind in {"string", "number"}
                                           or self.tokens[a].lower in {"true", "false", "null"}))
                           or (b == a + 2 and self.tokens[a].value in {"+", "-"}
                               and self.tokens[a + 1].kind == "number") for a, b in items):
                        self.add_group("membership_list", index, close + 1, [self.span(a, b) for a, b in items])
            elif token.lower in {"rlike", "regexp"} and index + 1 < len(self.tokens) and self.tokens[index + 1].kind == "string":
                self.add_group("regex_rule", index, index + 2, [self.span(index + 1, index + 2)])
            elif token.lower in {"regexp_like", "regexp_replace", "regexp_extract", "regexp_extract_all"} and index + 1 in self.pairs:
                close = self.pairs[index + 1]
                arguments = list(self.split(index + 2, close))
                if len(arguments) >= 2:
                    begin, end = arguments[1]
                    if end == begin + 1 and self.tokens[begin].kind == "string":
                        self.add_group("regex_rule", index, close + 1, [self.span(begin, end)])
            elif token.lower == "case":
                case_stack.append((index, []))
            elif token.lower in {"when", "else"} and case_stack:
                case_stack[-1][1].append(index)
            elif token.lower == "end" and case_stack:
                begin, branches = case_stack.pop()
                rows = [self.span(a, b) for a, b in zip(branches, [*branches[1:], index])]
                self.add_group("ordered_case_rules", begin, index + 1, rows)

    def add_group(self, kind, start, end, ranges):
        span = self.span(start, end)
        self.result["literal_groups"].append({"kind": kind, "char_range": span, "item_ranges": ranges,
                                               "item_count": len(ranges),
                                               "sha256": hashlib.sha256(self.text[span[0]:span[1]].encode("utf-8")).hexdigest()})

    def analyze(self):
        if not self.tokens:
            self.result["status"] = "unsupported"
            return self.result
        routine = False
        for index, token in enumerate(self.tokens):
            if token.kind != "word" or token.lower != "create":
                continue
            following = index + 1
            if [t.lower for t in self.tokens[following:following + 2]] == ["or", "replace"]:
                following += 2
            if following < len(self.tokens) and self.tokens[following].lower in {"procedure", "function"}:
                routine = True
                break
        dollar_ranges = [(m.start(), m.start() + len(m[1]), m.end() - len(m[1]), m.end())
                         for m in re.finditer(r"(\$(?:[A-Za-z_]\w*)?\$)[\s\S]*?\1", self.text)] if routine else []
        lexical_errors = [d for d in self.result["diagnostics"]
                          if not (d["code"] == "opaque_or_unterminated_syntax"
                                  and self.text[slice(*d["char_range"])] == "$"
                                  and any(a <= d["char_range"][0] < b or c <= d["char_range"][0] < e
                                          for a, b, c, e in dollar_ranges))]
        if lexical_errors:
            # Bad lexical boundaries can turn string contents or fragments of
            # parameterized names into apparent physical objects. Keep the text
            # available for inspection and decline field registration.
            self.result["status"] = "unsupported"
            self.result["required_ranges"] = [[0, len(self.text)]]
            return self.result
        if routine:
            self.fallback_lifecycle(0, len(self.tokens))
            self.warn("routine_control_flow_unresolved", 0, len(self.tokens))
            self.result["required_ranges"] = [[0, len(self.text)]]
            return self.result
        for start, end in self.split(0, len(self.tokens), ";"):
            if start < end:
                self.statement(start, end)
        self.rule_groups()
        for field in self.result["observed_fields"]:
            self.result["field_candidates"].append({**field, "origin": "sql_observed"})
        for name in ("observed_fields", "field_candidates", "field_mappings", "diagnostics"):
            self.result[name] = _unique(self.result[name])
        # Safe default for callers without a question-specific range selection.
        self.result["required_ranges"] = _merge_ranges([row["char_range"] for row in self.result["writes"]]
                                                    or [row["char_range"] for row in self.result["query_blocks"]]
                                                    or [row["char_range"] for row in self.result["lifecycle"]])
        if not self.result["writes"] and not self.result["query_blocks"] and not self.result["lifecycle"]:
            self.result["status"] = "unsupported"
        return self.result


def analyze_sql(text: str, *, source_version_id=None, unit_id=None, target_columns=None):
    """Return static facts with spans relative to exactly ``text``.

    ``target_columns`` may supply a verified physical schema order. Without it,
    INSERT positional projections remain candidates unless SQL names targets.
    CTAS output names and explicitly bound physical references can register fields.
    """
    if not isinstance(text, str):
        raise TypeError("SQL source must be a string")
    return _Analyzer(text, target_columns, source_version_id, unit_id).analyze()


def compare_sql(left: str, right: str):
    """Locate differences in similarly shaped SQL without asserting equivalence.

    Returned spans belong to their own texts. Identifiers and scalar literals can
    differ while shape matches, so callers must retain every version's bindings.
    """
    a = _Analyzer(left, None, None, None)
    b = _Analyzer(right, None, None, None)

    def shape(token):
        if token.kind in {"number", "string"}:
            return token.kind
        if token.kind == "identifier" or token.kind == "word" and token.lower not in _KEYWORDS:
            return "identifier"
        return token.lower

    matches = len(a.tokens) == len(b.tokens) and all(shape(x) == shape(y) for x, y in zip(a.tokens, b.tokens))
    differences = []
    if matches:
        for x, y in zip(a.tokens, b.tokens):
            if x.value != y.value:
                differences.append({"left_range": [x.start, x.end], "right_range": [y.start, y.end],
                                    "kind": shape(x)})
    return {"schema_version": VERSION, "comparable_structure": matches,
            "semantic_equivalence": "unverified", "differences": differences,
            "left_sha256": a.result["text_sha256"], "right_sha256": b.result["text_sha256"]}
