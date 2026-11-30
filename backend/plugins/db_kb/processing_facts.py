"""Freeze SQL facts once, before physical fields and pipeline records are built.

All ranges address the exact dispatched Unicode text. Candidate column evidence
never silently becomes a positional schema for a later INSERT.
"""
from copy import deepcopy
import json

from .engine import normalize_table_identifier
from .processing_contracts import canonical_hash, stable_id
from .sql_structure import analyze_sql, _TOKEN
from .probes import decode_bytes_auto
from .physical_lineage import _physical


def _ref(unit, span=None):
    result = {"unit_id": unit["unit_id"], "source_version_id": unit["source_version_id"],
              "locator": deepcopy(unit["locator"])}
    if span and span[0] < span[1]:
        result["char_range"] = list(span)
    return result


def _merge(left, right):
    by_hash = {canonical_hash(row): row for row in [*left, *right]}
    return [by_hash[key] for key in sorted(by_hash)]


_FIELD_ONLY_DIAGNOSTICS = {
    'unbound_target_columns', 'unresolved_column', 'unresolved_derived_column', 'unexpanded_star',
    'using_columns_require_binding', 'cte_column_count', 'set_column_count', 'invalid_column_list',
    'values_column_count',
}


def _capabilities(facts):
    for diagnostic in facts['diagnostics']:
        diagnostic['scope'] = 'field_binding' if diagnostic['code'] in _FIELD_ONLY_DIAGNOSTICS else 'table_dependency'
    facts['table_dependency_status'] = ('complete' if facts['status'] != 'unsupported' and
        all(diagnostic['scope'] == 'field_binding' for diagnostic in facts['diagnostics']) else 'partial')
    facts['field_binding_status'] = facts['status']
    return facts


def _supplemental_actions(unit, facts):
    """Inventory unsupported transport/parameter syntax without confirming a producer."""
    tokens = [m for m in _TOKEN.finditer(unit['text']) if m.lastgroup not in {'space', 'comment'}]
    statements, current = [], []
    for token in tokens:
        current.append(token)
        if token[0] == ';':
            statements.append(current)
            current = []
    if current:
        statements.append(current)

    def identifier(items, pos):
        parts = []
        while pos < len(items) and items[pos].lastgroup in {'word', 'identifier'}:
            value = items[pos][0]
            if items[pos].lastgroup == 'identifier':
                value = value[1:-1].replace(value[0] * 2, value[0])
            parts.append(value)
            pos += 1
            if pos >= len(items) or items[pos][0] != '.':
                break
            pos += 1
        return '.'.join(parts).casefold() if parts else None

    result = []
    for items in statements:
        words = [m[0].casefold() if m.lastgroup == 'word' else '' for m in items]
        if not words:
            continue
        span = [items[0].start(), items[-1].end()]
        row = None
        if words[0] == 'load' and len(words) > 1 and words[1] == 'data':
            target = None
            for pos in range(2, len(items) - 2):
                if words[pos:pos + 2] == ['into', 'table']:
                    target = identifier(items, pos + 2)
                    break
            row = {'action': 'data_transport', 'direction': 'import', 'physical_target': target}
        elif words[0] == 'copy':
            table = identifier(items, 1)
            depth, direction = 0, 'unknown'
            for pos in range(1, len(items)):
                depth += int(items[pos][0] == '(') - int(items[pos][0] == ')')
                if depth == 0 and words[pos] in {'from', 'to'}:
                    direction = 'import' if words[pos] == 'from' else 'export'
                    break
            row = {'action': 'data_transport', 'direction': direction,
                   'physical_target': table if direction == 'import' else None,
                   'physical_source': table if direction == 'export' else None}
        elif words[0] in {'set', 'declare'}:
            row = {'action': 'runtime_parameter', 'physical_target': None}
        if row is not None:
            result.append({**row, 'entry_id': stable_id('code', [unit['source_version_id'], unit['unit_id'], span, row['action']]),
                'source_version_id': unit['source_version_id'], 'unit_id': unit['unit_id'],
                'rel_paths': sorted(unit['rel_paths']), 'locator': deepcopy(unit['locator']), 'char_range': span,
                'evidence': [_ref(unit, span)], 'parse_status': facts['status'],
                'support': 'syntax_candidate', 'execution_status': 'unconfirmed', 'requires_review': True})
    # A statement the parser cannot classify must remain visible in the ledger.
    for diagnostic in facts['diagnostics']:
        if diagnostic['code'] != 'unsupported_statement':
            continue
        span = diagnostic['char_range']
        if any(row['char_range'][0] <= span[0] and span[1] <= row['char_range'][1] for row in result):
            continue
        result.append({'entry_id': stable_id('code', [unit['source_version_id'], unit['unit_id'], span, 'unsupported']),
            'action': 'unsupported', 'source_version_id': unit['source_version_id'], 'unit_id': unit['unit_id'],
            'rel_paths': sorted(unit['rel_paths']), 'locator': deepcopy(unit['locator']), 'char_range': span,
            'evidence': [_ref(unit, span)], 'parse_status': 'unsupported', 'requires_review': True,
            'diagnostic': deepcopy(diagnostic)})
    return result


def _routine_controls(hydrated):
    """Propagate actual procedural control, not the mere presence of a routine."""
    controls = {}
    for unit in hydrated:
        steps = [step for step in unit.get('sql_steps', []) if step.get('routine_index') is not None]
        if not steps:
            continue
        tokens = [match for match in _TOKEN.finditer(unit['text']) if match.lastgroup not in {'space', 'comment', 'string'}]
        ranges = []
        last_write = max(step.get('offsets', [0, 0])[1] for step in steps)
        for index, token in enumerate(tokens):
            if token.lastgroup != 'word':
                continue
            word = token[0].casefold()
            following = [item[0].casefold() for item in tokens[index + 1:]]
            boundary = following.index(';') if ';' in following else len(following)
            statement_tail = following[:boundary]
            branch = (word in {'elsif', 'elseif', 'loop', 'while', 'repeat', 'foreach', 'exception', 'execute', 'exec', 'call'}
                      or word == 'if' and 'then' in statement_tail
                      or word == 'return' and token.start() < last_write)
            if branch:
                ranges.append([token.start(), token.end()])
        if not ranges:
            continue
        context = {'status': 'unresolved', 'parent_unit_id': unit['unit_id'],
                   'evidence': [_ref(unit, span) for span in ranges]}
        for step in steps:
            controls[step['evidence_unit_id']] = context
    return controls


def _position(unit):
    locator = unit['locator']
    return (locator.get('lines', [0])[0], locator.get('columns', [0])[0],
            locator.get('statement_index', 0), locator.get('write_index', 0))


def _declared_schemas(sql_units, parsed):
    """Only an earlier declaration in this lifecycle can bind an INSERT order."""
    current, schemas = {}, {}
    for unit in sorted(sql_units, key=lambda row: (row['source_version_id'], _position(row), row['unit_id'])):
        source, uid = unit['source_version_id'], unit['unit_id']
        facts = parsed[uid]
        schemas[uid] = dict(current.get(source, {}))
        active = current.setdefault(source, {})
        if any(d['code'] in {'unsupported_alter', 'unsupported_lifecycle_object', 'unsupported_statement',
                              'opaque_or_unterminated_syntax', 'routine_control_flow_unresolved'}
               for d in facts['diagnostics']):
            active.clear()
        for event in sorted(facts.get('lifecycle', []), key=lambda row: row['char_range']):
            target = event['physical_target']
            if event['op_type'] in {'DROP', 'RENAME', 'CREATE_TABLE'}:
                active.pop(target, None)
            if event.get('new_name'):
                active.pop(event['new_name'], None)
            if event['op_type'] != 'CREATE_TABLE' or facts['status'] != 'complete' or event.get('conditional'):
                continue
            # A routine child may be inside an unresolved branch. Its complete
            # column syntax is evidence, not proof that the declaration ran.
            if any(step.get('routine_index') is not None for step in
                   [*unit.get('sql_steps', []), *([unit['sql_step']] if 'sql_step' in unit else [])]):
                continue
            columns = [field['column'] for field in facts['field_candidates']
                       if field['origin'] == 'ddl_declared' and field['table'] == target
                       and event['char_range'][0] <= field['char_range'][0] < event['char_range'][1]]
            if columns and len(columns) == len(set(columns)):
                active[target] = {'columns': columns, 'evidence': [_ref(unit, event['char_range'])]}
    return schemas


def enrich_sql_facts(catalog, evidence, hydrated):
    """Attach parsed unit/step facts, a code ledger, and justified field candidates."""
    metadata = {row["unit_id"]: row for row in evidence["units"]}
    routine_controls = _routine_controls(hydrated)
    sql_units = [u for u in hydrated if u["kind"] in {"sql_statement", "sql_step"}
                 and not (u.get("sql_steps") and any(s["evidence_unit_id"] != u["unit_id"]
                                                     for s in u["sql_steps"]))]
    parsed = {}
    for unit in sql_units:
        facts = analyze_sql(unit["text"], source_version_id=unit["source_version_id"], unit_id=unit["unit_id"])
        parsed[unit["unit_id"]] = facts
    declarations = _declared_schemas(sql_units, parsed)
    fields = {table: {f["field_id"]: deepcopy(f) for f in rows}
              for table, rows in evidence.get("fields_by_table", {}).items()}
    ledger, candidates, mappings = [], [], []
    for unit in sql_units:
        uid, source = unit["unit_id"], unit["source_version_id"]
        schema = {table: row['columns'] for table, row in declarations[uid].items()}
        facts = analyze_sql(unit["text"], source_version_id=source, unit_id=uid, target_columns=schema) if schema else parsed[uid]
        if uid in routine_controls:
            facts['status'] = 'partial'
            facts['control_flow'] = deepcopy(routine_controls[uid])
            facts['diagnostics'].append({'code': 'parent_control_flow_unresolved',
                'char_range': [0, len(unit['text'])], 'detail': 'The enclosing routine contains unresolved control or dynamic execution.',
                'parent_unit_id': routine_controls[uid]['parent_unit_id']})
        _capabilities(facts)
        unit["sql_structure"] = metadata[uid]["sql_structure"] = facts
        ledger.extend(_supplemental_actions(unit, facts))
        for candidate in facts["field_candidates"]:
            ref = _ref(unit, candidate["char_range"])
            table = normalize_table_identifier(candidate["table"])["canonical"]
            row = {**candidate, "canonical_table": table, "evidence": [ref]}
            candidates.append(row)
            name = candidate["column"]
            if not name or name == "*":
                continue
            existing = fields.setdefault(table, {}).get(name)
            if existing is None:
                existing = {"field_id": name, "name": name, "basis": "direct", "evidence": [],
                            "structural_origin": candidate["origin"]}
                if candidate.get("data_type"):
                    existing["data_type"] = candidate["data_type"].upper()
                fields[table][name] = existing
            existing["evidence"] = _merge(existing.get("evidence", []), [ref])
            if candidate.get('data_type'):
                observed_type = candidate['data_type'].upper()
                previous_type = existing.get('data_type')
                if previous_type and ''.join(previous_type.upper().split()) != ''.join(observed_type.split()):
                    evidence.setdefault('diagnostics', []).append({
                        'code': 'ddl_field_type_conflict', 'table': table, 'field_id': name,
                        'existing_type': previous_type, 'observed_type': observed_type,
                        'unit_id': uid, 'source_version_id': source, 'rel_paths': sorted(unit['rel_paths']),
                        'locator': unit['locator'], 'char_range': candidate['char_range'],
                        'evidence': deepcopy(existing['evidence'])})
                elif not previous_type:
                    existing['data_type'] = observed_type
        for mapping in facts["field_mappings"]:
            refs = [_ref(unit, span) for span in mapping.get('support_ranges', [mapping['char_range']])]
            implicit = any(write['physical_target'] == mapping['target_table']
                           and not write.get('target_columns_explicit') and write['op_type'] != 'CREATE_TABLE'
                           for write in facts['writes'])
            if implicit and mapping['target_table'] in declarations[uid]:
                refs = _merge(refs, declarations[uid][mapping['target_table']]['evidence'])
            mappings.append({**mapping, "unit_id": uid, "source_version_id": source,
                             "evidence": refs})
        for write in facts["writes"]:
            role = "ddl" if write["op_type"] == "CREATE_TABLE" and not write["query_block_ids"] else write.get("write_role", "unknown")
            ledger.append({"entry_id": stable_id("code", [source, uid, write["char_range"], role]),
                           "action": role, "physical_target": write["physical_target"],
                           "physical_reads": write["physical_reads"], "source_version_id": source,
                           "unit_id": uid, "rel_paths": sorted(unit["rel_paths"]),
                           "char_range": write["char_range"], "evidence": [_ref(unit, write["char_range"])],
                           "parse_status": facts["status"]})
        for group in facts["literal_groups"]:
            ledger.append({"entry_id": stable_id("code", [source, uid, group["char_range"], group["kind"]]),
                           "action": "initialization_values" if group["kind"] == "initialization_values" else "rule_parameter",
                           "source_version_id": source, "unit_id": uid, "rel_paths": sorted(unit["rel_paths"]),
                           "evidence": [_ref(unit, group["char_range"])], **group})
        for diagnostic in facts["diagnostics"]:
            evidence.setdefault("diagnostics", []).append({"code": "sql_structure_" + diagnostic["code"],
                "unit_id": uid, "source_version_id": source, "rel_paths": sorted(unit["rel_paths"]),
                "locator": unit["locator"], "char_range": diagnostic["char_range"], "detail": diagnostic["detail"],
                "scope": diagnostic['scope']})
    # Step references carry the very same frozen analysis; pipeline construction
    # must not independently reparse source text or lose the script identity.
    for unit in hydrated:
        steps = [*unit.get("sql_steps", []), *([unit["sql_step"]] if "sql_step" in unit else [])]
        for step in steps:
            facts = metadata[step["evidence_unit_id"]].get("sql_structure")
            if facts:
                step.pop('sql_structure', None)
                step['sql_structure_unit_id'] = step['evidence_unit_id']
                step['table_dependency_status'] = facts['table_dependency_status']
                step['field_binding_status'] = facts['field_binding_status']
                step['field_diagnostics'] = [row for row in facts['diagnostics'] if row['scope'] == 'field_binding']
                step["partial"] = facts['table_dependency_status'] != "complete"
                if facts.get('control_flow'):
                    step['control_flow'] = deepcopy(facts['control_flow'])
                matched = [write for write in facts['writes']
                           if _physical(write['physical_target']) == _physical(step['physical_target'])]
                if facts['table_dependency_status'] == 'complete' and len(matched) == 1:
                    step['physical_reads'] = sorted({_physical(name) for name in matched[0]['physical_reads']})
                    step['reads'] = sorted({normalize_table_identifier(name)['canonical']
                                            for name in step['physical_reads']} - {step['target']})
    sources = {row['source_version_id']: row for row in evidence['sources']}
    source_lines, lifecycle = {}, []
    for unit in hydrated:
        if unit['kind'] not in {'sql_statement', 'sql_step'}:
            continue
        # Routine parents are parsed for lifecycle barriers only. Their child
        # write units remain the evidence-bearing projection scopes above.
        facts = unit.get('sql_structure') or analyze_sql(unit['text'],
            source_version_id=unit['source_version_id'], unit_id=unit['unit_id'])
        sid = unit['source_version_id']
        if not facts['lifecycle'] or 'lines' not in unit['locator']:
            continue
        if sid not in source_lines:
            raw, _ = decode_bytes_auto((catalog / sources[sid]['snapshot_path']).read_bytes())
            positions, offset = [], 0
            for line in raw.splitlines():
                positions.append(offset)
                offset += len(line) + 1
            source_lines[sid] = positions
        base = (source_lines[sid][unit['locator']['lines'][0] - 1]
                + unit['locator'].get('columns', [0])[0])
        for event in facts['lifecycle']:
            lifecycle.append({**event, 'source_version_id': sid, 'unit_id': unit['unit_id'],
                              'source_offsets': [base + n for n in event['char_range']],
                              'locator': unit['locator'], 'evidence': [_ref(unit, event['char_range'])],
                              'rel_paths': sorted(unit['rel_paths']), 'text_ids': unit['text_ids']})
    # Parent/child representations can report the same physical event.
    unique_events = {}
    for event in sorted(lifecycle, key=lambda row: row['unit_id']):
        key = canonical_hash({k: event.get(k) for k in ('source_version_id', 'source_offsets', 'op_type', 'physical_target')})
        unique_events[key] = event
    evidence['sql_lifecycle'] = [unique_events[key] for key in sorted(unique_events)]
    evidence["fields_by_table"] = {table: list(rows.values()) for table, rows in sorted(fields.items())}
    evidence["sql_structure_version"] = "sql-structure/1"
    evidence["field_candidates"] = candidates
    evidence["field_mapping_candidates"] = mappings
    evidence["code_ledger"] = sorted(ledger, key=lambda row: row["entry_id"])
    report = {"schema_version": "sql-facts/1", "sql_units": len(sql_units),
              "statuses": {status: sum(u["sql_structure"]["status"] == status for u in sql_units)
                           for status in ("complete", "partial", "unsupported")},
              "field_candidates": len(candidates), "mapping_candidates": len(mappings),
              "code_ledger_entries": len(ledger)}
    report['code_ledger_actions'] = {action: sum(row['action'] == action for row in ledger)
                                   for action in sorted({row['action'] for row in ledger})}
    target = catalog / "sources/processing/sql_facts_report.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
