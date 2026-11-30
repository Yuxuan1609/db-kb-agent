"""Logical identities and candidate-only migrations; callers own validation/commit.

Physical SQL occurrences, code and SourceVersions are never renamed.  Alias
metadata records retired identities, rather than modifying evidence prose.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import re

from .processing_contracts import canonical_hash


class AmbiguousIdentity(ValueError):
    def __init__(self, target, candidates):
        self.target, self.candidates = target, candidates
        super().__init__(f"Ambiguous identity {target!r}: {', '.join(candidates)}")


def unique_rows(rows):
    seen, result = set(), []
    for row in rows:
        key = canonical_hash(row)
        if key not in seen:
            result.append(deepcopy(row))
            seen.add(key)
    return result


def _logical(raw):
    return raw.setdefault('extensions', {}).setdefault('db_kb', {}).setdefault('logical', {})


def _aliases(raw):
    return raw.get('extensions', {}).get('db_kb', {}).get('logical', {}).get('aliases', [])


def identity_aliases(assets, kind='node'):
    records = {'node': assets.nodes, 'edge': assets.edges, 'text': assets.texts}[kind]
    result = defaultdict(set)
    for identity, record in records.items():
        result[identity.casefold()].add(identity)
        for alias in _aliases(record.raw):
            value = alias.get('value') if isinstance(alias, dict) else alias
            if isinstance(value, str) and value:
                result[value.casefold()].add(identity)
        if kind == 'node':
            obj = record.raw.get('object', {})
            fqn = obj.get('fully_qualified_name')
            if fqn:
                result[str(fqn).casefold()].add(identity)
            elif obj.get('schema') and obj.get('name'):
                result[f"{obj['schema']}.{obj['name']}".casefold()].add(identity)
            for variant in obj.get('physical_variants', []):
                if not isinstance(variant, dict):
                    continue
                for key in ('original_node_id', 'node_id', 'fully_qualified_name'):
                    if variant.get(key):
                        result[str(variant[key]).casefold()].add(identity)
    return dict(result)


def _resolve(assets, target, kind):
    if not isinstance(target, str) or not target.strip():
        raise ValueError('A nonempty asset identity is required')
    target = target.strip()
    records = {'node': assets.nodes, 'edge': assets.edges, 'text': assets.texts}[kind]
    if target in records:
        return target
    candidates = identity_aliases(assets, kind).get(target.casefold(), set())
    if not candidates and kind == 'node' and '.' not in target:
        candidates = {nid for nid, node in records.items()
                      if str(node.raw.get('object', {}).get('name', '')).casefold() == target.casefold()
                      or str(node.raw.get('object', {}).get('fully_qualified_name', '')).rsplit('.', 1)[-1].casefold() == target.casefold()}
    if not candidates:
        raise KeyError(target)
    if len(candidates) != 1:
        raise AmbiguousIdentity(target, sorted(candidates))
    return next(iter(candidates))


def resolve_node(assets, target):
    return _resolve(assets, target, 'node')


def _calendar_bindings(value):
    """Only calendar-valid tokens qualify, and callers still need a declaration."""
    from datetime import datetime
    result = []
    for match in re.finditer(r'(?<!\d)(\d{8}|\d{6})(?!\d)', value):
        token = match.group()
        try:
            datetime.strptime(token, '%Y%m%d' if len(token) == 8 else '%Y%m')
        except ValueError:
            return []
        result.append({'value': token, 'format': 'YYYYMMDD' if len(token) == 8 else 'YYYYMM',
                       'char_range': [match.start(), match.end()]})
    return result


def _date_template(value):
    bindings = _calendar_bindings(value)
    for binding in reversed(bindings):
        lo, hi = binding['char_range']
        value = value[:lo] + '{' + binding['format'] + '}' + value[hi:]
    return value


def _template_match(template, value):
    parts, cursor = [], 0
    for token in re.finditer(r'\{(YYYYMMDD|YYYYMM|date)\}', template, re.I):
        parts.append(re.escape(template[cursor:token.start()]))
        parts.append(r'\d{8}' if token.group(1).upper() == 'YYYYMMDD' else
                     r'\d{6}' if token.group(1).upper() == 'YYYYMM' else r'(?:\d{8}|\d{6})')
        cursor = token.end()
    if not parts:
        return False
    parts.append(re.escape(template[cursor:]))
    return re.fullmatch(''.join(parts), value, re.I) is not None and bool(_calendar_bindings(value))


def resolve_node_info(assets, target, *, allow_time_variant=True):
    """Read-only identity discovery; never changes mutation resolver semantics.

    Date generalization uses an explicitly recorded template or physical variant,
    not arbitrary number stripping. A concrete instance remains a constraint.
    """
    if not isinstance(target, str) or not target.strip():
        raise ValueError('A nonempty asset identity is required')
    value = target.strip()
    try:
        nid = resolve_node(assets, value)
    except KeyError:
        nid = None
    if nid is not None:
        obj = assets.nodes[nid].raw.get('object', {})
        fqn = str(obj.get('fully_qualified_name') or '.'.join(filter(None, [obj.get('schema'), obj.get('name')])))
        variants = {str(v.get('fully_qualified_name', '')).casefold()
                    for v in obj.get('physical_variants', []) if isinstance(v, dict)}
        registered_name = value.casefold() in {fqn.casefold(), fqn.rsplit('.', 1)[-1].casefold()} | variants
        physical = (registered_name and bool(_calendar_bindings(value))) or (value.casefold() in variants and value.casefold() != fqn.casefold())
        kind = 'node_id' if value == nid else 'fqn' if value.casefold() == fqn.casefold() else 'alias'
        if kind == 'alias' and '.' not in value and value.casefold() == fqn.rsplit('.', 1)[-1].casefold():
            kind = 'short_name'
        result = {'input': target, 'node_id': nid, 'match_kind': kind,
                  'identity_scope': 'physical' if physical else 'logical'}
        if physical:
            physical_name = fqn if value.casefold() in {fqn.casefold(), fqn.rsplit('.', 1)[-1].casefold()} else value
            physical_name = next((str(v['fully_qualified_name']) for v in obj.get('physical_variants', [])
                                  if isinstance(v, dict) and str(v.get('fully_qualified_name', '')).casefold() == value.casefold()), physical_name)
            result.update(physical_name=physical_name, date_bindings=_calendar_bindings(physical_name))
        return result
    if not allow_time_variant or not _calendar_bindings(value):
        raise KeyError(value)
    matches = {}
    for candidate, node in sorted(assets.nodes.items()):
        obj = node.raw.get('object', {})
        fqn = str(obj.get('fully_qualified_name') or '.'.join(filter(None, [obj.get('schema'), obj.get('name')])))
        templates = [fqn]
        for variant in obj.get('time_variants', []) + obj.get('physical_variants', []):
            if isinstance(variant, str):
                templates.append(variant)
            elif isinstance(variant, dict):
                templates.extend(str(variant[key]) for key in ('fully_qualified_name', 'template', 'name_template', 'pattern')
                                 if isinstance(variant.get(key), str))
                if variant.get('fully_qualified_name'):
                    templates.append(_date_template(variant['fully_qualified_name']))
        for template in templates:
            query_value, matched_template = value, template
            if '.' not in value:
                matched_template = template.rsplit('.', 1)[-1]
            if _template_match(matched_template, query_value):
                physical = value if '.' in value or '.' not in template else template.rsplit('.', 1)[0] + '.' + value
                matches[candidate] = physical
                break
    if not matches:
        raise KeyError(value)
    if len(matches) > 1:
        raise AmbiguousIdentity(value, sorted(matches))
    nid, physical = next(iter(matches.items()))
    return {'input': target, 'node_id': nid, 'match_kind': 'time_variant',
            'physical_name': physical, 'date_bindings': _calendar_bindings(physical), 'identity_scope': 'physical'}


def resolve_edge(assets, target):
    return _resolve(assets, target, 'edge')


def resolve_text(assets, target):
    return _resolve(assets, target, 'text')


def resolve_field(assets, node, field):
    nid = resolve_node(assets, node)
    raw = assets.nodes[nid].raw
    origins = {node}
    origins.update(v.get('original_node_id') for v in raw.get('object', {}).get('physical_variants', [])
                   if str(v.get('fully_qualified_name', '')).casefold() == str(node).casefold())
    aliases = raw.get('extensions', {}).get('db_kb', {}).get('logical', {}).get('field_aliases', [])
    origin_matches = {a['field_id'] for a in aliases if a.get('original_node_id') in origins
                      and field in {a.get('original_field_id'), a.get('original_name')}}
    origin_matches &= {f['field_id'] for f in raw.get('fields', [])}
    if node != nid and origin_matches:
        if len(origin_matches) > 1:
            raise AmbiguousIdentity(f'{node}#field.{field}', sorted(origin_matches))
        return nid, next(iter(origin_matches))
    direct = [f['field_id'] for f in raw.get('fields', []) if f['field_id'] == field]
    if direct:
        return nid, direct[0]
    matches = {a['field_id'] for a in aliases if a.get('original_node_id') == node
               and field in {a.get('original_field_id'), a.get('original_name')}}
    matches &= {f['field_id'] for f in raw.get('fields', [])}
    if not matches:
        matches = {f['field_id'] for f in raw.get('fields', []) if str(f.get('name', '')).casefold() == str(field).casefold()}
    if len(matches) > 1:
        raise AmbiguousIdentity(f'{node}#field.{field}', sorted(matches))
    if not matches:
        raise KeyError(f'{node}#field.{field}')
    return nid, next(iter(matches))


def resolve_claim(assets, text, claim):
    tid = resolve_text(assets, text)
    raw = assets.texts[tid].raw
    available = {c.get('claim_id') for c in raw.get('claims', [])}
    aliases = raw.get('extensions', {}).get('db_kb', {}).get('logical', {}).get('claim_aliases', [])
    matches = {a['claim_id'] for a in aliases if a.get('original_text_id') == text
               and a.get('original_claim_id') == claim and a['claim_id'] in available}
    if text != tid and matches:
        if len(matches) > 1:
            raise AmbiguousIdentity(f'{text}#claim.{claim}', sorted(matches))
        return tid, next(iter(matches))
    if claim in available:
        return tid, claim
    raise KeyError(f'{text}#claim.{claim}')


def logical_table_key(assets, raw):
    obj = raw.get('object', {})
    fqn = str(obj.get('fully_qualified_name') or '.'.join(filter(None, [obj.get('schema'), obj.get('name')]))).casefold()
    schema, _, name = fqn.rpartition('.')
    parents = {}

    def find(value):
        parents.setdefault(value, value)
        if parents[value] != value:
            parents[value] = find(parents[value])
        return parents[value]

    for group in assets.metadata.get('meta', {}).get('schema_equivalences', []):
        schemas = [str(s).casefold() for s in group.get('schemas', [])]
        if group.get('relationship', 'equivalent') not in {'equivalent', 'migration'}:
            continue
        if schemas:
            representative = min(find(s) for s in schemas)
            for value in schemas:
                parents[find(value)] = representative
    for rule in assets.metadata.get('meta', {}).get('time_variant_conventions', []):
        if not isinstance(rule, dict) or not rule.get('pattern'):
            continue
        if rule.get('schemas') and schema not in {s.casefold() for s in rule['schemas']}:
            continue
        if not isinstance(rule.get('replacement'), str):
            raise ValueError('Time variant rules require an explicit replacement')
        name = re.sub(rule['pattern'], rule['replacement'], name)
    return find(schema), name


def candidate_node_groups(assets):
    groups = defaultdict(list)
    for nid, node in sorted(assets.nodes.items()):
        if node.raw.get('object', {}).get('type') in {'table', 'view'}:
            groups[logical_table_key(assets, node.raw)].append(nid)
    return [{'logical_key': list(key), 'node_ids': ids} for key, ids in sorted(groups.items()) if len(ids) > 1]


def _merge_record(target, source, *, origin, omit=()):
    """Union identical/list facts; retain conflicting scalar assertions with scope."""
    differences = {}
    for key, value in source.items():
        if key in omit:
            continue
        if key not in target or target[key] in (None, '', [], {}):
            target[key] = deepcopy(value)
        elif target[key] == value:
            continue
        elif isinstance(value, list) and isinstance(target[key], list):
            target[key] = unique_rows([*target[key], *value])
        elif isinstance(value, dict) and isinstance(target[key], dict) and key == 'extensions':
            _merge_record(target[key], value, origin=origin)
        else:
            differences[key] = deepcopy(value)
    if differences:
        logical = _logical(target)
        logical['variant_assertions'] = unique_rows([*logical.get('variant_assertions', []),
                                                    {'origin_id': origin, 'values': differences}])


def _inherit_lock(target, source):
    verification = source.get('verification') or {}
    if verification.get('locked') and not (target.get('verification') or {}).get('locked'):
        previous = target.get('verification')
        target['verification'] = deepcopy(verification)
        if previous:
            _logical(target).setdefault('verification_history', []).append(deepcopy(previous))


def _add_aliases(raw, retired_id, old_raw):
    logical = _logical(raw)
    logical['aliases'] = unique_rows([*logical.get('aliases', []), retired_id, *_aliases(old_raw)])


def _field_reference(value, node_remap, field_remap):
    if not isinstance(value, str):
        return value
    for separator in ('#field.', '.'):
        node, marker, field = value.partition(separator)
        if marker and (node, field) in field_remap:
            new_node, new_field = field_remap[node, field]
            return new_node + marker + new_field
        if marker and node in node_remap:
            return node_remap[node] + marker + field
    return value


def rewrite_references(assets, *, node_remap=None, edge_remap=None, text_remap=None, field_remap=None):
    node_remap, edge_remap = node_remap or {}, edge_remap or {}
    text_remap, field_remap = text_remap or {}, field_remap or {}
    singular = {'from_node_id', 'to_node_id', 'external_node_id', 'source_node_id', 'target_node_id'}
    lists = {'node_ids': node_remap, 'entry_node_ids': node_remap, 'edge_ids': edge_remap, 'text_ids': text_remap}

    def walk(value):
        if isinstance(value, list):
            return [walk(v) for v in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key in {'extensions', 'physical_variants', 'time_variants', 'verification', 'legacy_conclusion'}:
                result[key] = deepcopy(item)
            elif key in singular and isinstance(item, str):
                result[key] = node_remap.get(item, item)
            elif key in lists and isinstance(item, list):
                result[key] = list(dict.fromkeys(lists[key].get(x, x) for x in item))
            elif key in {'from_field', 'to_field'}:
                result[key] = _field_reference(item, node_remap, field_remap)
            elif key == 'target_id' and isinstance(item, str):
                mapping = {'node': node_remap, 'edge': edge_remap, 'text': text_remap}.get(value.get('target_type'), {})
                result[key] = (_field_reference(item, node_remap, field_remap)
                               if value.get('target_type') == 'field' else mapping.get(item, item))
            else:
                result[key] = walk(item)
        return result

    for edge in assets.edges.values():
        old = edge.raw
        new = walk(old)
        for mapping in new.get('field_mappings', []):
            for column, endpoint in (('from_field', 'from_node_id'), ('to_field', 'to_node_id')):
                field = mapping.get(column)
                key = old.get(endpoint), field
                if key in field_remap:
                    mapping[column] = field_remap[key][1]
        for row in new.get('join_keys', []):
            if isinstance(row, dict):
                for nid in list(row):
                    if nid in node_remap:
                        field = row.pop(nid)
                        destination = node_remap[nid]
                        field = field_remap.get((nid, field), (destination, field))[1]
                        if destination in row and row[destination] != field:
                            raise ValueError('Association key collision after logical migration')
                        row[destination] = field
        edge.raw = new
    for node in assets.nodes.values():
        node.raw = walk(node.raw)
    for text in assets.texts.values():
        text.raw = walk(text.raw)
    assets.metadata = walk(assets.metadata)
    from .pipeline_graph import structural_fingerprint
    for pid, graph in list(assets.pipeline_subgraphs.items()):
        updated = walk(graph)
        updated['structure_fingerprint'] = structural_fingerprint(updated)
        assets.pipeline_subgraphs[pid] = updated
    assets.search_texts.clear()
    assets.rebuild_reactive_indices()


def merge_nodes(assets, target_node_id, source_node_ids, *, identity_note=None, _rewrite=True):
    """Mutate a private candidate only; publication/locks belong to its caller."""
    target_id = resolve_node(assets, target_node_id)
    sources = sorted({resolve_node(assets, sid) for sid in source_node_ids} - {target_id})
    if not sources:
        return {'target_node_id': target_id, 'merged_node_ids': [], 'field_remap': {}}
    target = assets.nodes[target_id].raw
    if target.get('object', {}).get('type') == 'temp_pipeline':
        raise ValueError('Pipeline components cannot be merged as physical tables')
    target_key = logical_table_key(assets, target)
    remap, fields = {}, {}
    target.setdefault('fields', [])
    variants = list(target.get('object', {}).get('physical_variants', []))
    time_variants = list(target.get('object', {}).get('time_variants', []))
    original_target = deepcopy(target)
    for nid in [target_id, *sources]:
        source = original_target if nid == target_id else deepcopy(assets.nodes[nid].raw)
        obj = source.get('object', {})
        if obj.get('type') == 'temp_pipeline':
            raise ValueError('Pipeline components cannot be merged as physical tables')
        if nid != target_id and logical_table_key(assets, source) != target_key and not identity_note:
            raise ValueError(f'No declared schema/time equivalence for {nid}')
        variant = {'original_node_id': nid, **{k: deepcopy(v) for k, v in obj.items()
                                              if k not in {'physical_variants', 'schemas', 'time_variants'}}}
        variants.extend([variant, *obj.get('physical_variants', [])])
        time_variants.extend(obj.get('time_variants', []))
        for field in source.get('fields', []):
            fid, name = str(field['field_id']), str(field.get('name') or field['field_id'])
            matches = [f for f in target['fields'] if str(f.get('name') or f['field_id']).casefold() == name.casefold()]
            if len(matches) > 1:
                raise ValueError(f'Ambiguous field name {name!r} in {target_id}')
            if matches:
                kept = matches[0]
                if nid != target_id:
                    _merge_record(kept, field, origin=nid, omit=('field_id',))
                    _inherit_lock(kept, field)
            else:
                kept = deepcopy(field)
                if any(f['field_id'] == fid for f in target['fields']):
                    kept['field_id'] = 'field_' + canonical_hash([nid, fid, name])[:20]
                target['fields'].append(kept)
            fields[nid, fid] = (target_id, kept['field_id'])
            fields[nid, name] = (target_id, kept['field_id'])
        inherited_aliases = []
        for alias in source.get('extensions', {}).get('db_kb', {}).get('logical', {}).get('field_aliases', []):
            alias = deepcopy(alias)
            if (nid, alias.get('field_id')) in fields:
                alias['field_id'] = fields[nid, alias['field_id']][1]
            inherited_aliases.append(alias)
        if nid != target_id:
            _merge_record(target, source, origin=nid, omit=('node_id', 'object', 'fields'))
            _inherit_lock(target, source)
            if inherited_aliases:
                existing_aliases = _logical(target).get('field_aliases', [])
                incoming_ids = {(a.get('original_node_id'), a.get('original_field_id')) for a in inherited_aliases}
                _logical(target)['field_aliases'] = unique_rows([
                    *[a for a in existing_aliases if (a.get('original_node_id'), a.get('original_field_id')) not in incoming_ids],
                    *inherited_aliases])
            _add_aliases(target, nid, source)
            remap[nid] = target_id
            del assets.nodes[nid]
    obj = target.setdefault('object', {})
    obj['physical_variants'] = unique_rows(variants)
    if time_variants:
        obj['time_variants'] = unique_rows(time_variants)
    obj['schemas'] = sorted({v.get('schema') or str(v.get('fully_qualified_name', '')).rpartition('.')[0]
                             for v in variants if v.get('schema') or '.' in str(v.get('fully_qualified_name', ''))})
    if identity_note:
        _logical(target).setdefault('identity_notes', []).append(identity_note)
    logical = _logical(target)
    logical['field_aliases'] = unique_rows([*logical.get('field_aliases', []), *[
        {'original_node_id': nid, 'original_field_id': fid, 'field_id': new_field}
        for (nid, fid), (_, new_field) in fields.items()]])
    if _rewrite:
        rewrite_references(assets, node_remap=remap, field_remap=fields)
    return {'target_node_id': target_id, 'merged_node_ids': sources,
            'field_remap': {f'{nid}#field.{fid}': f'{new}#field.{nf}' for (nid, fid), (new, nf) in fields.items()}}


def merge_edges(assets, target_edge_id, source_edge_ids):
    target_id = resolve_edge(assets, target_edge_id)
    target = assets.edges[target_id].raw
    remap = {}
    for sid in sorted(set(source_edge_ids) - {target_id}):
        sid = resolve_edge(assets, sid)
        if sid == target_id:
            continue
        source = assets.edges[sid].raw
        signature = lambda raw: (raw.get('kind'), raw.get('from_node_id'), raw.get('to_node_id'),
                                 tuple(sorted(raw.get('node_ids', []))), raw.get('transformation_id'),
                                 raw.get('lineage_level', 'direct'), canonical_hash(raw.get('direct_step_refs', [])),
                                 canonical_hash(raw.get('version_scope', {})))
        if signature(source) != signature(target):
            raise ValueError('Different transformations/physical execution bindings cannot be merged')
        _merge_record(target, source, origin=sid, omit=('edge_id',))
        _inherit_lock(target, source)
        _add_aliases(target, sid, source)
        del assets.edges[sid]
        remap[sid] = target_id
    rewrite_references(assets, edge_remap=remap)
    return {'target_edge_id': target_id, 'merged_edge_ids': sorted(remap)}


def merge_texts(assets, target_text_id, source_text_ids, *, identity_note):
    if not isinstance(identity_note, str) or not identity_note.strip():
        raise ValueError('Text families need an explicit identity basis')
    target_id = resolve_text(assets, target_text_id)
    target = assets.texts[target_id]
    remap = {}
    for sid in sorted(set(source_text_ids) - {target_id}):
        sid = resolve_text(assets, sid)
        if sid == target_id:
            continue
        source = assets.texts[sid]
        if source.raw.get('kind') != target.raw.get('kind'):
            raise ValueError('Different Text kinds cannot be silently combined')
        claims = {row.get('claim_id'): row for row in target.raw.get('claims', [])}
        source_raw = deepcopy(source.raw)
        claim_map, claim_aliases = {}, []
        for claim in source_raw.get('claims', []):
            original_claim = claim.get('claim_id')
            if claim.get('claim_id') in claims and claim != claims[claim['claim_id']]:
                claim['claim_id'] = 'claim_' + canonical_hash([sid, claim])[:20]
            claim_map[original_claim] = claim.get('claim_id')
            claim_aliases.append({'original_text_id': sid, 'original_claim_id': original_claim,
                                  'claim_id': claim.get('claim_id')})
        for alias in source.raw.get('extensions', {}).get('db_kb', {}).get('logical', {}).get('claim_aliases', []):
            alias = deepcopy(alias)
            alias['claim_id'] = claim_map.get(alias['claim_id'], alias['claim_id'])
            claim_aliases.append(alias)
        _merge_record(target.raw, source_raw, origin=sid, omit=('text_id',))
        _inherit_lock(target.raw, source_raw)
        logical = _logical(target.raw)
        incoming = {(a['original_text_id'], a['original_claim_id']) for a in claim_aliases}
        logical['claim_aliases'] = unique_rows([
            *[a for a in logical.get('claim_aliases', []) if (a['original_text_id'], a['original_claim_id']) not in incoming],
            *claim_aliases])
        if source.body and source.body != target.body:
            target.body = target.body.rstrip() + f'\n\n## Variant: {source.raw.get("title", sid)} ({sid})\n\n' + source.body
        _add_aliases(target.raw, sid, source.raw)
        del assets.texts[sid]
        remap[sid] = target_id
    logical = _logical(target.raw)
    logical['identity_notes'] = unique_rows([*logical.get('identity_notes', []), identity_note])
    rewrite_references(assets, text_remap=remap)
    return {'target_text_id': target_id, 'merged_text_ids': sorted(remap)}


def merge_declared_nodes(assets):
    reports = []
    node_remap, field_remap = {}, {}
    for group in candidate_node_groups(assets):
        # Prefer a node with a real schema definition, then its stable identity.
        ids = sorted(group['node_ids'], key=lambda nid: (-len(assets.nodes[nid].raw.get('fields', [])), nid))
        report = merge_nodes(assets, ids[0], ids[1:], _rewrite=False)
        reports.append(report)
        node_remap.update((sid, ids[0]) for sid in report['merged_node_ids'])
        for original, canonical in report['field_remap'].items():
            old_node, _, old_field = original.partition('#field.')
            new_node, _, new_field = canonical.partition('#field.')
            field_remap[old_node, old_field] = (new_node, new_field)
    if reports:
        rewrite_references(assets, node_remap=node_remap, field_remap=field_remap)
    return reports


def deduplicate_equivalent_edges(assets):
    """Keep parallel transformations, instances and version scopes distinct."""
    groups = defaultdict(list)
    for eid, edge in sorted(assets.edges.items()):
        raw = edge.raw
        key = [raw.get('kind'), raw.get('from_node_id'), raw.get('to_node_id'),
               sorted(raw.get('node_ids', [])), raw.get('transformation_id'),
               raw.get('lineage_level', 'direct'), raw.get('direct_step_refs', []),
               raw.get('version_scope', {}), raw.get('field_mappings', []), raw.get('join_keys', [])]
        groups[canonical_hash(key)].append(eid)
    return [merge_edges(assets, ids[0], ids[1:]) for ids in groups.values() if len(ids) > 1]


def apply_logical_migration(assets, *, node_groups=None, edge_groups=None, text_groups=None):
    """Apply a reviewed mapping to a private candidate; no file IO or publication.

    Explicit groups use target/source IDs and an optional identity_note.  Text
    families always require their reviewed identity basis; same titles alone are
    deliberately insufficient. Replayed retired aliases resolve to their target.
    """
    node_reports = []
    if node_groups is None:
        node_reports = merge_declared_nodes(assets)
    else:
        for group in node_groups:
            node_reports.append(merge_nodes(assets, group['target_node_id'], group['source_node_ids'],
                                             identity_note=group.get('identity_note')))
    edge_reports = deduplicate_equivalent_edges(assets)
    for group in edge_groups or []:
        edge_reports.append(merge_edges(assets, group['target_edge_id'], group['source_edge_ids']))
    text_reports = [merge_texts(assets, group['target_text_id'], group['source_text_ids'],
                               identity_note=group['identity_note']) for group in text_groups or []]
    return {'nodes': node_reports, 'edges': edge_reports, 'texts': text_reports}
