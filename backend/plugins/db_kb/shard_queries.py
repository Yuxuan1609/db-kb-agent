"""Scoped navigation over frozen task facts; navigation never grants read receipts."""
from copy import deepcopy
import hashlib

from .clustering_lab.contracts import contained, file_hash, read_json
from .asset_model import page_info, pipeline_detail_page
from .processing_contracts import canonical_hash
from .engine import normalize_table_identifier
from .physical_lineage import _physical
from .shard_task_pack import pack_input


def _matches_endpoint(physical_name, registered_name):
    """Match exact physical IDs or a registered date/variable family within its namespace."""
    physical = _physical(physical_name or '')
    registered = _physical(registered_name or '')
    if not physical or not registered:
        return False
    if physical == registered:
        return True
    namespace, _, table = physical.rpartition('.')
    owner, _, endpoint = registered.rpartition('.')
    # A two-part catalog node can represent a SQL name with an engine qualifier.
    if namespace != owner and not (owner and '.' not in owner and namespace.count('.') == 1
                                   and namespace.split('.')[1] == owner):
        return False
    return table == endpoint or ('{' in endpoint and
            normalize_table_identifier(table)['canonical'].casefold() == endpoint)


def task_context(pack, sid):
    pack, manifest, bundle, plan = pack_input(pack)
    if sid not in manifest['tasks']:
        raise ValueError('Shard outside dispatch scope')
    context = read_json(contained(pack, f'tasks/{sid}/context.json'))
    if canonical_hash(context) != manifest['tasks'][sid]['context_hash']:
        raise ValueError('Task context changed')
    return pack, bundle, plan, context


def query_task(pack, sid, mode, target=None, *, offset=0, limit=20, local_id=None, todo_only=False):
    pack, bundle, plan, context = task_context(pack, sid)
    nodes = {n['node_id']: n for n in [*context['owned']['nodes'], *context['readonly']]}
    graphs = context.get('pipeline_subgraphs', context.get('pipeline_details', {}))
    if local_id is not None and mode != 'pipeline':
        raise ValueError('local_id is only supported for pipeline queries')
    if mode in {'topology', 'pipeline', 'skeleton'} and (
            type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000):
        raise ValueError('Invalid query pagination')
    if mode == 'topology':
        macro_nodes = [{**{key: deepcopy(row[key]) for key in ('node_id', 'object', 'title') if key in row},
                        'field_count': len(row.get('fields', [])), 'writable': row['node_id'] in
                        {n['node_id'] for n in context['owned']['nodes']}} for _, row in sorted(nodes.items())]
        macro_edges = [{key: deepcopy(row[key]) for key in
                        ('edge_id', 'kind', 'from_node_id', 'to_node_id', 'node_ids', 'lineage_level', 'writable') if key in row}
                       for row in sorted(context.get('graph_edges', context['owned']['edges']), key=lambda r: r['edge_id'])]
        node_page, edge_page = macro_nodes[offset:offset + limit], macro_edges[offset:offset + limit]
        visible = {row['node_id'] for row in node_page}
        endpoints = {nid for row in edge_page for nid in (
            [row['from_node_id'], row['to_node_id']] if row['kind'] == 'lineage' else row['node_ids'])}
        if not endpoints <= nodes.keys():
            raise ValueError('Macro edge endpoint outside authorized task nodes')
        endpoint_nodes = [{'node_id': nid, 'type': nodes[nid]['object'].get('type'),
                           'name': nodes[nid]['object'].get('fully_qualified_name') or
                                   nodes[nid]['object'].get('name') or nodes[nid].get('title')}
                          for nid in sorted(endpoints - visible)]
        return {'granularity': 'macro', 'nodes': node_page, 'edges': edge_page,
                'endpoint_nodes': endpoint_nodes, 'scope': 'owned_and_readonly',
                'topology_hint_count': len(context.get('topology_hints', {})),
                'nodes_page': page_info(len(macro_nodes), offset, limit),
                'edges_page': page_info(len(macro_edges), offset, limit),
                **page_info(max(len(macro_nodes), len(macro_edges)), offset, limit)}
    if mode == 'pipeline':
        if target not in graphs:
            raise ValueError('Pipeline outside this task context')
        graph = graphs[target]
        if local_id is not None and local_id not in graph['records']:
            raise ValueError('Local record outside this pipeline')
        return {**pipeline_detail_page(graph, offset=offset, limit=limit, local_id=local_id, todo_only=todo_only),
                'scope': 'authorized_pipeline'}
    if mode == 'script-dag':
        text_ids = {t['text_id'] for t in context['owned']['texts']} | set(context.get('readonly_text_ids', []))
        if target not in text_ids:
            raise ValueError('Script outside this task context')
        steps = {}
        for uid, unit in context['evidence'].items():
            if target not in unit.get('text_ids', []):
                continue
            for step in [*unit.get('sql_steps', []), *([unit['sql_step']] if 'sql_step' in unit else [])]:
                steps[step['step_id']] = {k: deepcopy(step[k]) for k in ('step_id', 'op_type', 'physical_target',
                    'physical_reads', 'source_offsets', 'locator', 'evidence_unit_id')}
                steps[step['step_id']]['source_version_id'] = unit['source_version_id']
        for graph in graphs.values():
            for lid, record in graph['records'].items():
                if record['kind'] != 'step' or target not in record.get('text_ids', []):
                    continue
                identity = record.get('step_id', lid)
                if identity not in steps:
                    steps[identity] = {key: deepcopy(record[key]) for key in
                        ('op_type', 'physical_target', 'physical_reads', 'source_offsets', 'source_version_id') if key in record}
                    steps[identity].update(step_id=identity, evidence=deepcopy(record.get('evidence', [])))
        return {'text_id': target, 'steps': sorted(steps.values(), key=lambda s: (s['source_version_id'], s['source_offsets'])),
                'pipeline_node_ids': sorted(pid for pid, graph in graphs.items()
                    if any(target in r.get('text_ids', []) for r in graph['records'].values())),
                'note': 'Steps are ordered within each source version; cross-version scheduling is not inferred.'}
    if mode == 'skeleton':
        edges = {e['edge_id']: e for e in context.get('graph_edges', context['owned']['edges'])}
        owned_edges = {e['edge_id'] for e in context['owned']['edges']}
        owned_texts = {t['text_id']: t for t in context['owned']['texts']}
        readonly_texts = set(context.get('readonly_text_ids', []))
        all_texts = set(owned_texts) | readonly_texts
        local_records = {lid: (pid, rec) for pid, graph in graphs.items() for lid, rec in graph.get('records', {}).items()}
        if target and target not in nodes and target not in edges and target not in local_records and target not in all_texts:
            raise ValueError('Asset outside this task context')
        owned = {n['node_id'] for n in context['owned']['nodes']}
        def identity(nid):
            node = nodes[nid]
            return {'writable': nid in owned, 'object': deepcopy(node['object']),
                    'field_count': len(node.get('fields', [])),
                    'pipeline_local_count': len(graphs.get(nid, {}).get('records', {}))}
        if target is None:
            ids = sorted(nodes)[offset:offset + limit]
            return {'registered_slots': {nid: identity(nid) for nid in ids},
                    'scope': 'owned_and_readonly', 'pagination_scope': 'assets',
                    **page_info(len(nodes), offset, limit),
                    'detail_query': 'Specify a node ID, edge ID, local ID, or text ID to page its fields, local IDs and SQL candidates.',
                    'patch_policy': 'Use registered identities; omit empty semantic fields.'}
        if target in all_texts:
            t_meta = owned_texts.get(target, {'text_id': target, 'kind': 'text'})
            unit_ids = sorted(uid for uid, u in context['evidence'].items() if target in u.get('text_ids', []))
            slot = {
                'writable': target in owned_texts,
                'kind': t_meta.get('kind', 'text'),
                'title': t_meta.get('title', target),
                'allowed_semantic_keys': ['title', 'body', 'basis'],
                'evidence_unit_ids': unit_ids[offset:offset + limit],
                'note': 'texts[].semantic only accepts title, body, and basis. Submit structured claims and links via top-level documents[]. Use --text TEXT_ID for source file paths and --script-dag TEXT_ID for versioned SQL steps.',
            }
            return {
                'registered_slots': {target: slot},
                'scope': 'authorized_text',
                'pagination_scope': 'text_details',
                'pages': {'evidence_units': page_info(len(unit_ids), offset, limit)},
                **page_info(len(unit_ids), offset, limit),
                'patch_policy': 'Use registered identities; omit empty semantic fields.',
            }
        canonical = lambda name: normalize_table_identifier(name)['canonical']
        if target in edges:
            edge = edges[target]
            src_node = nodes.get(edge.get('from_node_id'), {})
            dst_node = nodes.get(edge.get('to_node_id'), {})
            src_fields = src_node.get('fields', [])
            dst_fields = dst_node.get('fields', [])
            src_table = _physical(src_node.get('object', {}).get('fully_qualified_name') or '')
            dst_table = _physical(dst_node.get('object', {}).get('fully_qualified_name') or '')
            # A pipeline boundary has no writable source field. Keep the witnessed expression for navigation.
            boundary_units = {ref['unit_id'] for bound in graphs.get(edge.get('from_node_id'), {}).get('boundaries', [])
                              if bound.get('direction') == 'output' and bound.get('external_node_id') == edge.get('to_node_id')
                              and (not edge.get('boundary_refs') or bound['boundary_id'] in edge['boundary_refs'])
                              for ref in bound.get('evidence', []) if 'unit_id' in ref}
            candidates = []
            for uid, unit in context['evidence'].items():
                for mapping in unit.get('sql_structure', {}).get('field_mappings', []):
                    if not _matches_endpoint(mapping.get('target_table'), dst_table):
                        continue
                    # Current packs store one row per source column, including the whole SQL expression.
                    if edge.get('lineage_level') == 'pipeline_boundary':
                        if uid not in boundary_units:
                            continue
                        sources = []
                    elif not src_table:
                        continue
                    elif mapping.get('source_table'):
                        if not _matches_endpoint(mapping['source_table'], src_table):
                            continue
                        endpoint = {'table': mapping['source_table'], 'column': mapping['source_column']}
                        sources = [endpoint]
                    else:
                        sources = [s for s in mapping.get('sources', [])
                                   if _matches_endpoint(s.get('table'), src_table)]
                        if not sources:
                            continue
                    candidates.append({**deepcopy(mapping), 'unit_id': uid, 'source_version_id': unit['source_version_id'],
                                       'edge_sources': deepcopy(sources)})
            candidates.sort(key=lambda row: (row['source_version_id'], row['unit_id'], row.get('target_table', ''), row.get('target_column', ''), row.get('char_range', [0, 0])))
            slot = {
                'writable': edge.get('writable', target in owned_edges and edge.get('lineage_level') != 'pipeline_boundary'),
                'kind': edge.get('kind'),
                **{k: deepcopy(edge[k]) for k in ('from_node_id', 'to_node_id', 'node_ids', 'lineage_level') if k in edge},
                'source_fields': deepcopy(src_fields[offset:offset + limit]),
                'target_fields': deepcopy(dst_fields[offset:offset + limit]),
            }
            return {'registered_slots': {target: slot},
                    'candidates': candidates[offset:offset + limit], 'candidate_total': len(candidates),
                    'scope': 'authorized_edge', 'pagination_scope': 'edge_details',
                    'pages': {'source_fields': page_info(len(src_fields), offset, limit),
                              'target_fields': page_info(len(dst_fields), offset, limit),
                              'candidates': page_info(len(candidates), offset, limit)},
                    **page_info(max(len(src_fields), len(dst_fields), len(candidates)), offset, limit),
                    'patch_policy': 'Use edge_sources with the registered endpoint fields. The expression retains its full SQL context.'}
        if target in local_records:
            pid, rec = local_records[target]
            fields = rec.get('fields', [])
            diagnostics = rec.get('field_diagnostics', [])
            mappings = rec.get('semantic', {}).get('field_mappings', [])
            phys = _physical(rec.get('physical_name') or rec.get('physical_target') or '')
            candidates = []
            for uid, unit in context['evidence'].items():
                if unit['source_version_id'] != rec.get('source_version_id'):
                    continue
                for mapping in unit.get('sql_structure', {}).get('field_mappings', []):
                    if _physical(mapping.get('target_table', '')) == phys:
                        candidates.append({'unit_id': uid, 'source_version_id': unit['source_version_id'], **deepcopy(mapping)})
            candidates.sort(key=lambda row: (row['source_version_id'], row['unit_id'], row.get('target_table', ''), row.get('target_column', ''), row.get('char_range', [0, 0])))
            slot = {'writable': pid in owned and rec.get('semantic_requirement') == 'explanation',
                    'pipeline_node_id': pid, 'kind': rec.get('kind'),
                    'semantic_requirement': rec.get('semantic_requirement'),
                    'fields': deepcopy(fields[offset:offset + limit]),
                    'field_diagnostics': deepcopy(diagnostics[offset:offset + limit]),
                    'existing_field_mappings': deepcopy(mappings[offset:offset + limit])}
            return {'registered_slots': {target: slot},
                    'candidates': candidates[offset:offset + limit], 'candidate_total': len(candidates),
                    'scope': 'authorized_pipeline_record', 'pagination_scope': 'local_record_details',
                    'pages': {'fields': page_info(len(fields), offset, limit),
                              'field_diagnostics': page_info(len(diagnostics), offset, limit),
                              'existing_field_mappings': page_info(len(mappings), offset, limit),
                              'candidates': page_info(len(candidates), offset, limit)},
                    **page_info(max(len(fields), len(diagnostics), len(mappings), len(candidates)), offset, limit),
                    'patch_policy': 'Use registered identities; omit empty semantic fields.'}
        selected = {target: nodes[target]}
        table_names = {canonical(node['object']['fully_qualified_name']) for node in selected.values()
                       if node.get('object', {}).get('fully_qualified_name')}
        local_names = {(record['source_version_id'], _physical(record.get('physical_name') or record.get('physical_target')))
                       for nid in selected for record in graphs.get(nid, {}).get('records', {}).values()
                       if record.get('physical_name') or record.get('physical_target')}
        candidates = []
        for uid, unit in context['evidence'].items():
            for candidate in unit.get('sql_structure', {}).get('field_candidates', []):
                if (canonical(candidate['table']) in table_names or
                        (unit['source_version_id'], _physical(candidate['table'])) in local_names):
                    candidates.append({'unit_id': uid, 'source_version_id': unit['source_version_id'], **candidate})
        candidates.sort(key=lambda row: (row['source_version_id'], row['unit_id'], row['table'], row['column'], row['char_range']))
        fields = nodes[target].get('fields', [])
        local_ids = sorted(graphs.get(target, {}).get('records', {}))
        return {'registered_slots': {target: {**identity(target), 'fields': deepcopy(fields[offset:offset + limit]),
                                              'pipeline_local_ids': local_ids[offset:offset + limit]}},
                'candidates': candidates[offset:offset + limit], 'candidate_total': len(candidates),
                'scope': 'authorized_asset', 'pagination_scope': 'asset_details',
                'pages': {'fields': page_info(len(fields), offset, limit),
                          'pipeline_local_ids': page_info(len(local_ids), offset, limit),
                          'candidates': page_info(len(candidates), offset, limit)},
                **page_info(max(len(fields), len(local_ids), len(candidates)), offset, limit),
                'patch_policy': 'Use registered identities; omit empty semantic fields.'}
    raise ValueError('Unknown task query mode')


def read_requests(pack, sid, mode, target):
    """Resolve a work item to exact ranges; the caller must still serve them."""
    _, _, plan, context = task_context(pack, sid)
    task = next(t for t in plan['tasks'] if t['shard_id'] == sid)
    units = context['evidence']
    fallback_ranges = {}
    if mode == 'required':
        if target not in task.get('required_evidence_ranges', {}):
            raise ValueError('Choose a primary unit with a frozen range plan')
        ids = [target]
    elif mode == 'step':
        found = []
        for unit in units.values():
            for step in [*unit.get('sql_steps', []), *([unit['sql_step']] if 'sql_step' in unit else [])]:
                if step['step_id'] == target:
                    found.append(step['evidence_unit_id'])
        # Lifecycle-only DROP/RENAME/TRUNCATE steps are frozen in the pipeline,
        # but may not be entries in the older mutation-only unit.sql_steps.
        graphs = context.get('pipeline_subgraphs', context.get('pipeline_details', {}))
        for graph in graphs.values():
            for lid, record in graph['records'].items():
                if record['kind'] == 'step' and target in {lid, record.get('step_id')}:
                    for ref in record.get('evidence', []):
                        if ref.get('unit_id'):
                            found.append(ref['unit_id'])
                            if ref.get('char_range'):
                                fallback_ranges.setdefault(ref['unit_id'], []).append(ref['char_range'])
        if not found:
            raise ValueError('Step outside shard evidence scope')
        ids = sorted(set(found))
    elif mode == 'edge':
        if target not in task['owned_edge_ids']:
            raise ValueError('Edge outside owned work scope')
        chains = task.get('edge_paths', {}).get(target, [])
        ids = sorted({uid for chain in chains for hop in chain
                      for uid in task['lineage_hops'][hop]['evidence_unit_ids']})
        if not ids:
            edge = next((e for e in context['owned']['edges'] if e['edge_id'] == target), {})
            graphs = context.get('pipeline_subgraphs', context.get('pipeline_details', {}))
            refs = set(edge.get('boundary_refs', []))
            ids = sorted({ref['unit_id'] for graph in graphs.values() for bound in graph['boundaries']
                          if bound['boundary_id'] in refs for ref in bound.get('evidence', []) if 'unit_id' in ref})
        if not ids:
            raise ValueError('No addressable witness for this edge')
    else:
        raise ValueError('Unknown work reading mode')
    ordered, visiting = [], set()
    def include(uid):
        if uid not in units:
            raise ValueError('Work item points outside authorized evidence')
        if uid in ordered:
            return
        if uid in visiting:
            raise ValueError('Cycle in version reading dependencies')
        visiting.add(uid)
        diff = task.get('reading_plan', {}).get(uid, {}).get('version_diff')
        if diff:
            from .shard_reads import has_read_range

            base = diff['baseline_unit_id']
            if base not in units:
                raise ValueError('Version baseline outside authorized evidence')
            if (diff.get('variant_source_version_id') != units[uid]['source_version_id'] or
                    diff.get('variant_text_sha256') != units[uid]['text_sha256'] or
                    diff.get('baseline_source_version_id') != units[base]['source_version_id'] or
                    diff.get('baseline_text_sha256') != units[base]['text_sha256']):
                raise ValueError('Version reading dependency differs from frozen source identity')
            expected_base = {'plan_id': plan['plan_id'], 'unit_id': base, 'text_sha256': units[base]['text_sha256']}
            base_ranges = task.get('required_evidence_ranges', {}).get(base, [[0, units[base]['char_count']]])
            if base in ids or not has_read_range(pack, sid, base, None, expected_base,
                                                 units[base]['char_count'], required_ranges=base_ranges):
                include(base)
        visiting.remove(uid)
        ordered.append(uid)
    for uid in ids:
        include(uid)
    from .shard_reads import merge_ranges
    return [{'unit_id': uid, 'char_range': span} for uid in ordered
            for span in task.get('required_evidence_ranges', {}).get(
                uid, merge_ranges(fallback_ranges.get(uid, [[0, units[uid]['char_count']]])))]


def sql_reading_plan(pack, sid, uid, *, purpose='transformation', literal=None):
    from .sql_materials import plan_sql_read

    _, bundle, plan, context = task_context(pack, sid)
    if uid not in context['evidence']:
        raise ValueError('Unit outside shard evidence scope')
    unit = context['evidence'][uid]
    if 'sql_structure' not in unit:
        raise ValueError('Unit has no frozen SQL structure')
    catalog = contained(bundle, plan['candidate_catalog'])
    raw = contained(catalog, unit['text_path']).read_bytes()
    if (hashlib.sha256(raw).hexdigest() != unit['text_sha256'] or
            file_hash(contained(catalog, unit['snapshot_path'])) != unit['sha256']):
        raise ValueError('Frozen SQL evidence changed')
    result = {'unit_id': uid, **plan_sql_read(raw.decode('utf-8'), unit['sql_structure'],
                                            purpose=purpose, literal_value=literal)}
    if uid in context.get('reading_plan', {}):
        result['frozen_reading_plan'] = deepcopy(context['reading_plan'][uid])
    return result


def compare_units(pack, sid, left_id, right_id):
    from .sql_structure import compare_sql

    _, bundle, plan, context = task_context(pack, sid)
    catalog = contained(bundle, plan['candidate_catalog'])
    texts = []
    for uid in (left_id, right_id):
        unit = context['evidence'].get(uid)
        if not unit or 'sql_structure' not in unit:
            raise ValueError('SQL version outside authorized frozen structure')
        raw = contained(catalog, unit['text_path']).read_bytes()
        if (hashlib.sha256(raw).hexdigest() != unit['text_sha256'] or
                file_hash(contained(catalog, unit['snapshot_path'])) != unit['sha256']):
            raise ValueError('Frozen SQL evidence changed')
        texts.append(raw.decode('utf-8'))
    return {'left_unit_id': left_id, 'right_unit_id': right_id, **compare_sql(*texts)}
