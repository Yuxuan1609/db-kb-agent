"""User-supplied, material-scoped schema alignment; physical assets stay intact."""
from collections import defaultdict
from copy import deepcopy
from itertools import combinations
import re

from .processing_contracts import canonical_hash


VERSION = 'schema-alignment-1'


def resolve_alignment(config=None):
    config = deepcopy(config if config is not None else {'version': VERSION, 'groups': []})
    if not isinstance(config, dict) or set(config) - {'version', 'groups'} or config.get('version') != VERSION:
        raise ValueError('Invalid schema alignment version or fields')
    if not isinstance(config.get('groups'), list):
        raise ValueError('Schema alignment groups must be a list')
    used, groups = set(), []
    for group in config['groups']:
        if not isinstance(group, dict) or set(group) - {'canonical_schema', 'schemas', 'relationship', 'note', 'preferred_schemas'}:
            raise ValueError('Invalid schema alignment group')
        names = group.get('schemas')
        if not isinstance(names, list) or len(names) < 2:
            raise ValueError('An alignment group requires at least two schemas')
        if any(not isinstance(n, str) or not re.fullmatch(r'[\w]+(?:\.[\w]+)*', n) for n in names):
            raise ValueError('Use normalized schema names, optionally qualified by catalog')
        names = sorted(n.casefold() for n in names)
        canonical = group.get('canonical_schema')
        if not isinstance(canonical, str) or canonical.casefold() not in names:
            raise ValueError('Canonical schema must be one of the group members')
        if len(set(names)) != len(names) or used.intersection(names):
            raise ValueError('Duplicate or overlapping schema alignment groups')
        if group.get('relationship') not in {'migration', 'equivalent'}:
            raise ValueError('Schema relationship must be migration or equivalent')
        if not isinstance(group.get('note', ''), str):
            raise ValueError('Schema alignment note must be text')
        preferred = group.get('preferred_schemas', [])
        if (not isinstance(preferred, list) or any(not isinstance(s, str) for s in preferred)
                or len(set(s.casefold() for s in preferred)) != len(preferred)
                or {s.casefold() for s in preferred} - set(names)):
            raise ValueError('Preferred schemas must be distinct members of the equivalence group')
        used.update(names)
        groups.append({**group, 'schemas': names, 'canonical_schema': canonical.casefold(),
                       'preferred_schemas': sorted(s.casefold() for s in preferred)})
    return {'version': VERSION, 'groups': sorted(groups, key=lambda g: g['canonical_schema'])}


def table_names(case):
    names = {t['table_name'] for t in case['tables']}
    for family in case['families']:
        names.update(family['metadata'].get('read_tables', []))
        names.update(family['metadata'].get('written_tables', []))
    for edge in case['sql_view']['compressed_lineage_edges']:
        names.update([edge['from_table'], edge['to_table'], *edge.get('via_compressed_tables', [])])
    return sorted(names)


def schema_inventory(case, config=None):
    config = resolve_alignment(config)
    schemas = defaultdict(set)
    for name in table_names(case):
        if '.' in name:
            schema, table = name.casefold().rsplit('.', 1)
            schemas[schema].add(table)
    configured = {s for g in config['groups'] for s in g['schemas']}
    if configured - schemas.keys():
        raise ValueError('Configured schemas absent from material: ' + ', '.join(sorted(configured - schemas.keys())))
    confirmed = {tuple(sorted((a, b))) for g in config['groups'] for a, b in combinations(g['schemas'], 2)}
    candidates = []
    for a, b in combinations(sorted(schemas), 2):
        shared = schemas[a] & schemas[b]
        if shared and (a, b) not in confirmed:
            candidates.append({'schemas': [a, b], 'shared_table_count': len(shared),
                               'overlap_of_smaller': round(len(shared) / min(len(schemas[a]), len(schemas[b])), 4),
                               'examples': sorted(shared)[:8], 'status': 'unconfirmed_not_applied'})
    return {'schemas': [{'schema': s, 'table_count': len(t)} for s, t in sorted(schemas.items())],
            'config': config, 'config_id': 'alignment_' + canonical_hash(config),
            'candidates': sorted(candidates, key=lambda c: (-c['shared_table_count'], c['schemas']))}


def align_features(features, case, config=None):
    """Collapse equivalent logical inputs; restore_result later expands native owners.

    Compressed path members are unordered context, never fabricated directed edges.
    The frozen case, catalog, evidence, and physical target set are not mutated.
    """
    report = schema_inventory(case, config)
    if not report['config']['groups']:
        return features
    aliases = {s: g['canonical_schema'] for g in report['config']['groups'] for s in g['schemas']}
    preferred = {s for g in report['config']['groups'] for s in g['preferred_schemas']}

    def canonical(name):
        schema, dot, table = name.casefold().rpartition('.')
        return aliases.get(schema, schema) + dot + table

    native = {t['node_id']: t['table_name'] for t in case['tables']}
    logical = defaultdict(list)
    for obj in features['objects']:
        if obj['kind'] == 'table':
            logical[canonical(native[obj['native_id']])].append(obj)
    remap, names, objects = {}, {}, []
    for name, members in sorted(logical.items()):
        oid = 'obj_' + canonical_hash(['logical_table', name])[:24]
        targets = sorted(o['native_id'] for o in members if o['is_target'])
        natives = sorted(o['native_id'] for o in members)
        objects.append({'object_id': oid, 'kind': 'table', 'is_target': bool(targets),
                        'native_id': (targets or natives)[0], 'native_ids': natives,
                        'target_native_ids': targets, 'canonical_name': name,
                        'physical_names': sorted(native[n] for n in natives),
                        'preferred_names': sorted(native[n] for n in natives if native[n].casefold().rpartition('.')[0] in preferred)})
        names[name] = oid
        remap.update((o['object_id'], oid) for o in members)
    objects.extend(deepcopy(o) for o in features['objects'] if o['kind'] != 'table')
    family_ids = {o['native_id']: o['object_id'] for o in objects if o['kind'] == 'family'}
    rows = []
    pattern = re.compile(r'(?<![\w.])(' + '|'.join(re.escape(s) for s in sorted(aliases, key=lambda s: (-len(s), s))) + r')\.', re.I)

    def add(row):
        row = {k: v for k, v in row.items() if k != 'feature_id'}
        row['feature_id'] = 'feat_' + canonical_hash(row)[:24]
        rows.append(row)

    for source in features['rows']:
        if source['origin']['method'] == 'frozen_family_membership':
            continue
        row = deepcopy(source)
        row['object_id'] = remap.get(row['object_id'], row['object_id'])
        value = row['value']
        if isinstance(value, dict) and 'object_ids' in value:
            value['object_ids'] = sorted({remap.get(oid, oid) for oid in value['object_ids']})
        elif isinstance(value, str) and row['channel'] in {'D', 'T'}:
            row['value'] = pattern.sub(lambda m: aliases[m[1].casefold()] + '.', value)
        add(row)
    for family in case['families']:
        for field, relation in (('read_tables', 'reads'), ('written_tables', 'writes')):
            mapped = {canonical(n) for n in family['metadata'][field]}
            add({'channel': 'S', 'object_id': family_ids[family['family_id']],
                 'value': {'relation': relation, 'object_ids': sorted(names[n] for n in mapped if n in names),
                           'unrepresented_table_count': len(mapped - names.keys())},
                 'origin': {'method': 'schema_aligned_family_membership'},
                 'evidence_unit_ids': sorted(set(family['evidence_unit_ids']))})
    path_contexts = 0
    for edge in case['sql_view']['compressed_lineage_edges']:
        middle = {names[canonical(n)] for n in edge.get('via_compressed_tables', []) if canonical(n) in names}
        ends = {names[canonical(n)] for n in (edge['from_table'], edge['to_table']) if canonical(n) in names}
        if middle - ends and len(ends | middle) > 1:
            path_contexts += 1
            add({'channel': 'S', 'object_id': min(ends | middle),
                 'value': {'relation': 'processing_path_context', 'object_ids': sorted(ends | middle)},
                 'origin': {'method': 'schema_aligned_compressed_path_unordered'}, 'evidence_unit_ids': []})
    result = deepcopy(features)
    result['objects'] = sorted(objects, key=lambda o: o['object_id'])
    result['rows'] = sorted({r['feature_id']: r for r in rows}.values(), key=lambda r: r['feature_id'])
    result['preprocessing']['schema_alignment'] = {**report,
        'physical_table_count': len(native), 'logical_table_count': len(logical),
        'logical_target_count': sum(o['is_target'] for o in objects),
        'compressed_path_contexts': path_contexts,
        'groups': [{'canonical_name': o['canonical_name'], 'native_ids': o['native_ids'],
                    'physical_names': o['physical_names'], 'preferred_names': o['preferred_names']}
                   for o in objects if o['kind'] == 'table' and len(o['native_ids']) > 1]}
    result['feature_set_id'] = 'features_' + canonical_hash({k: v for k, v in result.items() if k != 'feature_set_id'})
    return result
