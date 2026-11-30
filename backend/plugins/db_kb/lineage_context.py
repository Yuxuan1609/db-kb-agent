"""Read-only bounded macro navigation with separately scoped static proof.

Query-local relations never become stored edges. Physical instance constraints
are retained even when the legacy proof engine cannot bind them.
"""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy
from itertools import combinations
import heapq

from .logical_assets import resolve_node_info, resolve_field
from .processing_contracts import canonical_hash
from .query_contracts import QueryContext, QueryError


TOOL = 'db_kb_get_lineage_context'
DETAILS = ('segments', 'evidence', 'internal_paths', 'field_aliases', 'diagnostics')


def _key(prefix, value):
    return prefix + '_' + canonical_hash(value)[:20]


def _query(arguments):
    return {'tool': TOOL, 'arguments': arguments}


def _read(tool, **arguments):
    return {'tool': tool, 'arguments': arguments}


def _versions(raw):
    result = {r.get('source_version_id') for r in raw.get('evidence', []) if isinstance(r, dict)}
    result.update(r.get('source_version_id') for r in raw.get('direct_step_refs', []) if isinstance(r, dict))
    return sorted(result - {None})


def _endpoints(relation):
    return [relation['from'], relation['to']] if relation['directed'] else relation['members']


def _relation_order(row):
    priority = {'lineage': 0, 'pipeline_boundary': 1, 'co_script': 2}.get(row['relation_kind'], 3)
    if not row['directed']:
        priority = 3
    return (priority, row['relation_kind'], tuple(_endpoints(row)), tuple(row.get('source_version_ids', [])),
            canonical_hash(row['origin']), row['relation_id'])


def _node(ctx, identity, placements=None):
    info = ctx.projection.identities[identity]
    return {'node_id': identity, 'name': info.get('name', identity),
            'role': ctx.projection.role(identity), 'placements': placements or [],
            'read_query': _read('db_kb_get_node', target=identity)}


def _resolve_seeds(assets, args):
    seeds, identities = [], {}
    for value in [*args['targets'], *([args['to_target']] if args.get('to_target') else [])]:
        info = resolve_node_info(assets, value)
        constraints = ({'physical_name': info['physical_name'], 'date_bindings': info.get('date_bindings', [])}
                       if info['identity_scope'] == 'physical' else {})
        if args.get('source_version_id'):
            constraints['source_version_id'] = args['source_version_id']
        key_constraints = deepcopy(constraints)
        if key_constraints.get('physical_name'):
            key_constraints['physical_name'] = key_constraints['physical_name'].casefold()
        key = (info['node_id'], canonical_hash(key_constraints))
        if key in identities:
            row = seeds[identities[key]]
            if value != row['input']:
                row.setdefault('aliases', []).append(value)
            continue
        identities[key] = len(seeds)
        seeds.append({'seed_ref': _key('seed', key), **info, 'physical_constraints': constraints})
    if (args.get('direction') == 'between' or args.get('mode') == 'exact_trace') and len(seeds) < 2:
        raise QueryError('invalid_arguments', 'Distinct endpoints are required after identity resolution')
    return seeds


def _base_relations(ctx, assets, args):
    rows = []
    by_endpoints = defaultdict(list)
    pipeline_id = args.get('pipeline_id')
    version = args.get('source_version_id')
    boundary_versions = {b['boundary_id']: b.get('source_version_id') for graph in assets.pipeline_subgraphs.values()
                         for b in graph.get('boundaries', [])}
    for eid, edge in sorted(assets.edges.items()):
        ctx.check_time()
        raw = edge.raw
        directed = raw.get('kind') == 'lineage'
        endpoints = [raw['from_node_id'], raw['to_node_id']] if directed else sorted(edge.endpoints)
        if pipeline_id and pipeline_id not in endpoints:
            continue
        versions = _versions(raw)
        versions = sorted(set(versions) | {boundary_versions[bid] for bid in raw.get('boundary_refs', [])
                                           if boundary_versions.get(bid)})
        if version and versions and version not in versions:
            continue
        linked = ctx.projection._linked([('edge', eid), ('transformation', raw.get('transformation_id'))])
        row = {'relation_id': _key('qrel', ['edge', eid]), 'relation_kind': raw.get('kind', 'association'),
               'edge_id': eid, 'directed': directed, 'basis': raw.get('basis', 'unknown'),
               'origin': [{'kind': 'edge', 'edge_id': eid}], 'source_version_ids': versions,
               'version_binding': 'bound' if versions else 'unbound',
               'script_ids': sorted({r['text_id'] for r in linked if r.get('kind') == 'script'}),
               'read_queries': [_read('db_kb_get_edge', edge_id=eid)]}
        if directed:
            row.update({'from': endpoints[0], 'to': endpoints[1]})
            by_endpoints[tuple(endpoints)].append(row)
        else:
            row['members'] = endpoints
        if raw.get('transformation_id'):
            row['transformation_id'] = raw['transformation_id']
        mappings = raw.get('field_mappings', [])
        row['_field_names'] = [' '.join(str(m.get(k, '')) for k in ('from_field', 'to_field')) for m in mappings]
        rows.append(row)
    for pid, graph in sorted(assets.pipeline_subgraphs.items()):
        if pipeline_id and pid != pipeline_id:
            continue
        for boundary in sorted(graph.get('boundaries', []), key=lambda b: b.get('boundary_id', '')):
            ctx.check_time()
            if version and boundary.get('source_version_id') != version:
                continue
            nid = boundary['external_node_id']
            first, last = (nid, pid) if boundary['direction'] == 'input' else (pid, nid)
            origin = {'kind': 'pipeline_boundary', 'pipeline_id': pid,
                      'boundary_id': boundary['boundary_id'], 'local_id': boundary['local_id'],
                      'step_id': boundary.get('step_id'),
                      'source_version_id': boundary.get('source_version_id')}
            boundary_step = graph.get('records', {}).get(boundary.get('step_id'), {})
            if boundary_step.get('source_offsets'):
                origin['source_offsets'] = list(boundary_step['source_offsets'])
            existing = [row for row in by_endpoints[first, last]
                        if boundary['boundary_id'] in assets.edges[row['edge_id']].raw.get('boundary_refs', [])]
            if existing:
                for row in existing:
                    row['origin'].append(origin)
                    row['source_version_ids'] = sorted(set(row['source_version_ids']) | {boundary['source_version_id']})
                    row['version_binding'] = 'bound'
                continue
            record = graph.get('records', {}).get(boundary.get('step_id'), {})
            row = {'relation_id': _key('qrel', [ctx.fingerprint, origin]), 'relation_kind': 'pipeline_boundary',
                   'directed': True, 'from': first, 'to': last, 'origin': [origin], 'basis': 'candidate',
                   'source_version_ids': [boundary['source_version_id']], 'version_binding': 'bound',
                   'script_ids': sorted(record.get('text_ids', [])),
                   'read_queries': [_read('db_kb_get_node', target=pid, local_id=boundary['local_id'])]}
            rows.append(row)
    return rows


def _script_candidates(ctx, assets, args, seeds, rows, diagnostics):
    """Only fill missing seed directions; never form a whole-file cartesian product."""
    from .sql_structure import analyze_sql
    missing = {}
    wanted = ('upstream', 'downstream') if args['direction'] in {'both', 'between'} else (args['direction'],)
    for seed in seeds:
        nid = seed['node_id']
        missing[nid] = {direction for direction in wanted if not any(
            r['directed'] and r['to' if direction == 'upstream' else 'from'] == nid for r in rows)}
    if not any(missing.values()) or args['max_hops'] == 0:
        return []
    linked_scripts = defaultdict(set)
    for nid, directions in missing.items():
        if not directions:
            continue
        for row in ctx.projection._linked([('node', nid)]):
            if row.get('kind') == 'script':
                linked_scripts[row['text_id']].add(nid)
    result = []
    for sid, linked_seeds in sorted(linked_scripts.items()):
        script = assets.texts[sid]
        mounted = {link.get('target_id') for link in script.raw.get('links', [])
                   if link.get('target_type') == 'node' and link.get('target_id') in assets.nodes}
        mount_candidate_added = False
        for version in sorted(script.raw.get('script_versions', []), key=lambda v: v['version_id']):
            ctx.check_time()
            if args.get('source_version_id') and version.get('source_version_id') != args['source_version_id']:
                continue
            meta, content, encoding = ctx.snapshot.read_script(sid, version)
            if str(version.get('language', '')).lower() == 'python' or meta['code_path'].lower().endswith('.py'):
                analysis = {'writes': [], 'diagnostics': [{'code': 'co_script_python_unanalysed'}]}
            else:
                analysis = analyze_sql(content)
            if analysis.get('diagnostics'):
                diagnostics.append({'code': 'co_script_partial_analysis', 'scope': version['version_id'],
                                    'message': 'Co-script navigation uses only statically resolved SQL writes.'})
            found = False
            for write in analysis.get('writes', []):
                try:
                    target = resolve_node_info(assets, write['physical_target'])['node_id']
                except (KeyError, ValueError):
                    continue
                lo, hi = write['char_range']
                lines = [content.count('\n', 0, lo) + 1, content.count('\n', 0, max(lo, hi - 1)) + 1]
                for physical in write.get('physical_reads', []):
                    try:
                        source = resolve_node_info(assets, physical)['node_id']
                    except (KeyError, ValueError):
                        continue
                    if source == target or not ((source in linked_seeds and 'downstream' in missing[source]) or
                                                (target in linked_seeds and 'upstream' in missing[target])):
                        continue
                    origin = {'kind': 'script_statement', 'script_id': sid, 'version_id': version['version_id'],
                              'statement_lines': lines, 'char_range': [lo, hi],
                              'physical_source': physical, 'physical_target': write['physical_target']}
                    result.append({'relation_id': _key('qrel', [ctx.fingerprint, origin]), 'relation_kind': 'co_script',
                                   'directed': True, 'from': source, 'to': target, 'basis': 'candidate',
                                   'origin': [origin], 'script_ids': [sid],
                                   'source_version_ids': [version['source_version_id']] if version.get('source_version_id') else [],
                                   'version_binding': 'bound' if version.get('source_version_id') else 'unbound',
                                   'read_queries': [_read('read_file', path=meta['abs_path'], offset=lines[0],
                                                          limit=min(2000, lines[1] - lines[0] + 1))]})
                    found = True
            if not found and len(mounted) > 1 and not mount_candidate_added and not args.get('source_version_id'):
                # Text mounts apply to the script asset. They do not establish
                # that all mounted tables occur in every one of its versions.
                origin = {'kind': 'script_mounts', 'script_id': sid}
                result.append({'relation_id': _key('qrel', [ctx.fingerprint, origin]), 'relation_kind': 'co_script',
                               'directed': False, 'members': sorted(mounted), 'basis': 'cooccurrence',
                               'origin': [origin], 'script_ids': [sid],
                               'source_version_ids': [], 'version_binding': 'unbound',
                               'read_queries': [_read('db_kb_get_text', text_id=sid, section='links')]})
                mount_candidate_added = True
    return result


def _adjacency(rows):
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for row in rows:
        if row['directed']:
            outgoing[row['from']].append((row['to'], row['relation_id']))
            incoming[row['to']].append((row['from'], row['relation_id']))
    for adjacency in (outgoing, incoming):
        for peers in adjacency.values():
            peers.sort()
    return outgoing, incoming


def _walk(ctx, seed, adjacency, sign, max_hops, selected_nodes, selected_relations, budgets, reasons):
    depth, queue, placements = {seed['node_id']: 0}, deque([seed['node_id']]), []
    while queue:
        ctx.check_time()
        nid = queue.popleft()
        placements.append((nid, {'seed_ref': seed['seed_ref'], 'hop': sign * depth[nid]}))
        if depth[nid] >= max_hops:
            if any(peer not in depth for peer, _ in adjacency[nid]):
                reasons.add('max_hops')
            continue
        for peer, relation_id in adjacency[nid]:
            if relation_id not in selected_relations and len(selected_relations) >= budgets['max_edges']:
                reasons.add('max_edges')
                continue
            if peer not in selected_nodes and len(selected_nodes) >= budgets['max_nodes']:
                reasons.add('max_nodes')
                continue
            selected_relations.add(relation_id)
            selected_nodes.add(peer)
            if peer not in depth:
                depth[peer] = depth[nid] + 1
                queue.append(peer)
    return placements, depth


def _paths(ctx, first, last, adjacency, rows, max_hops, remaining, max_states,
           selected_nodes, selected_relations, budgets):
    queue = deque([([first['node_id']], [])])
    result, reasons, expanded = [], set(), 0
    reserved_nodes, reserved_relations = set(selected_nodes), set(selected_relations)
    if first['node_id'] == last['node_id']:
        return [], {'physical_endpoint_unbound'}, 0
    if max_hops == 0:
        return [], {'max_hops'}, 0
    while queue:
        ctx.check_time()
        if expanded >= max_states:
            reasons.add('max_states')
            break
        nodes, relations = queue.popleft()
        expanded += 1
        if nodes[-1] == last['node_id']:
            if len(result) >= remaining:
                reasons.add('max_paths')
                break
            result.append({'path_ref': _key('path', [first['seed_ref'], last['seed_ref'], relations]),
                           'from_seed_ref': first['seed_ref'], 'to_seed_ref': last['seed_ref'],
                           'node_keys': nodes, 'relation_ids': relations, 'macro_hops': len(relations),
                           'exact_trace_status': 'not_checked', 'trace_proof_kind': 'static_evidence'})
            reserved_nodes.update(nodes)
            reserved_relations.update(relations)
            continue
        if len(relations) >= max_hops:
            if adjacency[nodes[-1]]:
                reasons.add('max_hops')
            continue
        for peer, rid in adjacency[nodes[-1]]:
            if peer in nodes or rid not in rows:
                continue
            if len(reserved_nodes | set(nodes) | {peer}) > budgets['max_nodes']:
                reasons.add('max_nodes')
                continue
            if len(reserved_relations | set(relations) | {rid}) > budgets['max_edges']:
                reasons.add('max_edges')
                continue
            if expanded + len(queue) >= max_states:
                reasons.add('max_states')
                break
            queue.append(([*nodes, peer], [*relations, rid]))
    return result, reasons, expanded


def _proof_matches(path, relations, segments):
    expected = []
    for segment in segments:
        if segment.get('kind') == 'direct':
            expected.append(('edge', segment.get('edge_id')))
        elif segment.get('kind') == 'pipeline':
            pid = segment.get('pipeline_node_id')
            # Field proof may follow a different internal alternative than the
            # table-level candidate. Bind to the actual proof occurrences.
            internal = segment.get('field_path') or segment.get('path') or []
            if not internal:
                return False
            input_local = internal[0].get('from_local_id')
            output_local = internal[-1].get('to_local_id')
            input_step = internal[0].get('step_id') or (internal[0].get('to_local_id') if internal[0].get('role') == 'read' else None)
            output_step = internal[-1].get('step_id') or (internal[-1].get('from_local_id') if internal[-1].get('role') == 'write' else None)
            if not input_local or not output_local:
                return False
            expected.extend([('boundary', segment['from_node_id'], pid, segment.get('source_version_id'),
                              input_local, segment.get('input_source_offset'), input_step),
                             ('boundary', pid, segment['to_node_id'], segment.get('source_version_id'),
                              output_local, segment.get('output_source_offset'), output_step)])
        else:
            return False
    if len(expected) != len(path['relation_ids']):
        return False
    for token, rid in zip(expected, path['relation_ids']):
        relation = relations[rid]
        if token[0] == 'edge':
            if relation.get('edge_id') != token[1]:
                return False
        elif relation.get('from') != token[1] or relation.get('to') != token[2] or not any(
                item['kind'] == 'pipeline_boundary' and item.get('source_version_id') == token[3]
                and item.get('local_id') == token[4]
                and (token[6] is None or item.get('step_id') == token[6])
                and (token[6] is None or token[5] is None or not item.get('source_offsets') or item['source_offsets'][0] == token[5])
                for item in relation['origin']):
            return False
    return True


def _trace_pair(ctx, assets, args, first, last, rows, outgoing, budgets):
    from .asset_queries import _exact_view, _trace_rows
    from .pipeline_queries import trace_assets
    pair_ref = _key('pair', [first['seed_ref'], last['seed_ref']])
    empty = {name: [] for name in DETAILS}
    reasons = set()
    if args['max_hops'] == 0:
        reasons.add('max_hops')
        trace = {'status': 'unknown', 'segments': [], 'diagnostics': []}
    elif any(seed.get('identity_scope') == 'physical' for seed in (first, last)):
        trace = {'status': 'unknown', 'segments': [], 'diagnostics': [{'code': 'physical_endpoint_unbound'}]}
    else:
        nodes, rels = {first['node_id']}, set()
        _, depth = _walk(ctx, first, outgoing, 1, args['max_hops'], nodes, rels, budgets, reasons)
        if last['node_id'] not in depth:
            trace = {'status': 'unknown' if reasons else 'not_found', 'segments': [], 'diagnostics': []}
        else:
            edge_ids = {rows[rid]['edge_id'] for rid in rels if rows[rid].get('edge_id')}
            field_mode = args.get('source_field') is not None or args.get('target_field') is not None
            view, view_reasons, estimate, aliases = _exact_view(
                assets, depth, edge_ids, budgets['max_nodes'], budgets['max_internal_records'],
                budgets['max_states'], field_mode)
            reasons.update(view_reasons)
            empty['field_aliases'] = aliases
            if view is None:
                trace = {'status': 'unknown', 'segments': [], 'diagnostics': []}
            else:
                source_field, target_field = args.get('source_field'), args.get('target_field')
                if args.get('_reverse'):
                    source_field, target_field = target_field, source_field
                if source_field is not None:
                    _, source_field = resolve_field(assets, first['input'], source_field)
                if target_field is not None:
                    _, target_field = resolve_field(assets, last['input'], target_field)
                ctx.check_time()
                trace = trace_assets(view, first['node_id'], last['node_id'],
                                     source_version_id=args.get('source_version_id'), source_field=source_field,
                                     target_field=target_field, pipeline_node_id=args.get('pipeline_id'))
                ctx.check_time()
                if sum(2 if s.get('kind') == 'pipeline' else 1 for s in trace.get('segments', [])) > args['max_hops']:
                    reasons.add('max_hops')
                    trace['status'] = 'unknown'
                if trace['status'] == 'not_found' and reasons:
                    trace['status'] = 'unknown'
    empty['segments'], empty['internal_paths'], empty['evidence'] = _trace_rows(trace)
    empty['diagnostics'] = trace.get('diagnostics', []) + [{'code': value} for value in sorted(reasons)]
    for name, records in empty.items():
        empty[name] = [{'pair_ref': pair_ref, 'from_seed_ref': first['seed_ref'],
                        'to_seed_ref': last['seed_ref'], **record} for record in records]
    return trace, empty, reasons


def _step_rows(assets, pid, version):
    graph = assets.pipeline_subgraphs[pid]
    records = graph['records']
    included = {lid for lid, row in records.items() if not version or row.get('source_version_id') == version}
    outgoing, degree, incident = defaultdict(list), {lid: 0 for lid in included}, defaultdict(list)
    for edge in graph.get('relations', []):
        first, last = edge['from_local_id'], edge['to_local_id']
        if first not in included or last not in included:
            continue
        outgoing[first].append(last)
        degree[last] += 1
        incident[first].append(edge)
        incident[last].append(edge)
    def order(lid):
        row = records[lid]
        return (str(row.get('source_version_id', '')), row.get('source_offsets', [row.get('lifecycle_start', 0)])[0], lid)
    ready = [order(lid) for lid, count in degree.items() if count == 0]
    heapq.heapify(ready)
    ordered_ids = []
    while ready:
        _, _, lid = heapq.heappop(ready)
        ordered_ids.append(lid)
        for following in outgoing[lid]:
            degree[following] -= 1
            if degree[following] == 0:
                heapq.heappush(ready, order(following))
    unresolved = included - set(ordered_ids)
    ordered_ids.extend(sorted(unresolved, key=order))
    result = []
    for lid in ordered_ids:
        record = records[lid]
        dependencies = sorted({e[key] for e in incident[lid] for key in ('from_local_id', 'to_local_id')} - {lid})
        row = {'entry_ref': f'local:{pid}:{lid}', 'pipeline_id': pid, 'local_id': lid,
               'kind': record['kind'], 'source_version_id': record.get('source_version_id'),
               'dependency_order': 'cycle_or_unresolved' if lid in unresolved else 'topological',
               'read_query': _read('db_kb_get_node', target=pid, local_id=lid),
               'dependency_refs': [f'local:{pid}:{dep}' for dep in dependencies],
               'local_relations': [{'relation_id': edge['relation_id'], 'from': f"local:{pid}:{edge['from_local_id']}",
                                   'to': f"local:{pid}:{edge['to_local_id']}", 'role': edge['role']} for edge in incident[lid]],
               'dependency_nodes': {f'local:{pid}:{dep}': {'pipeline_id': pid, 'local_id': dep,
                    'kind': records[dep]['kind'], 'physical_name': records[dep].get('physical_name')}
                    for dep in dependencies if dep in records}}
        for key in ('op_type', 'physical_name', 'source_offsets', 'external_node_id'):
            if key in record:
                row[key] = deepcopy(record[key])
        result.append(row)
    return result


def run(assets, **query):
    args = {'direction': 'both', 'max_hops': 2, 'mode': 'logical_context', 'section': 'graph',
            'offset': 0, 'limit': 50, 'include_pipeline_steps': False, **query}
    budget_names = {'max_nodes': 100, 'max_edges': 300, 'max_paths': 20, 'max_states': 200000, 'max_internal_records': 2000}
    budgets = {key: args.pop(key, value) for key, value in budget_names.items()}
    ctx = QueryContext(assets, TOOL, args)
    for key in budgets:
        budgets[key] = query.get(key, ctx.settings.get(key, budgets[key]))
    if args.get('pipeline_id'):
        pid = resolve_node_info(assets, args['pipeline_id'])['node_id']
        if pid not in assets.pipeline_subgraphs:
            raise QueryError('invalid_arguments', 'pipeline_id must identify a registered pipeline')
        args['pipeline_id'] = pid
    seeds = _resolve_seeds(assets, args)
    diagnostics = []
    rows = _base_relations(ctx, assets, args)
    rows.extend(_script_candidates(ctx, assets, args, seeds, rows, diagnostics))
    rows.sort(key=_relation_order)
    if args.get('field_filter'):
        from .query_pattern_worker import PatternTimeout, match_rows, prepare_patterns
        patterns = prepare_patterns(args['field_filter'], split=False)
        try:
            strings, owners = [], []
            for row in rows:
                for name in row.get('_field_names', []):
                    strings.append(name)
                    owners.append(row)
            matches = match_rows(patterns, strings, timeout=min(ctx.settings.get('regex_timeout_seconds', 10),
                                                               max(.01, ctx.deadline - __import__('time').monotonic())))
            for match in matches:
                owners[match['row_index']]['field_filter_match'] = True
            diagnostics.extend({'code': 'field_filter_literal_fallback', 'scope': 'field_filter',
                                'message': 'Invalid pattern was matched literally.'}
                               for pattern in patterns if pattern['compile_fallback'])
        except PatternTimeout:
            diagnostics.append({'code': 'field_filter_timeout', 'scope': 'field_filter', 'message': 'Field highlighting incomplete.'})
    for row in rows:
        row.pop('_field_names', None)
    relations = {row['relation_id']: row for row in rows}
    outgoing, incoming = _adjacency(rows)
    selected_nodes, selected_relations, reasons = {seed['node_id'] for seed in seeds}, set(), set()
    if args['max_hops'] == 0:
        reasons.add('max_hops')
    placements = defaultdict(list)
    for seed in seeds:
        for direction, adjacency, sign in [('upstream', incoming, -1), ('downstream', outgoing, 1)]:
            if args['direction'] not in {direction, 'both', 'between'}:
                continue
            positioned, _ = _walk(ctx, seed, adjacency, sign, args['max_hops'], selected_nodes,
                                  selected_relations, budgets, reasons)
            for nid, position in positioned:
                if position not in placements[nid]:
                    placements[nid].append(position)
    associations = []
    directed_nodes = set(selected_nodes)
    if args['max_hops']:
        for row in rows:
            if row['directed'] or not set(row['members']) & directed_nodes:
                continue
            members = set(row['members'])
            if len(selected_nodes | members) > budgets['max_nodes'] or len(selected_relations) >= budgets['max_edges']:
                reasons.add('association_budget')
                continue
            attached = sorted(directed_nodes & members)
            selected_nodes.update(members)
            selected_relations.add(row['relation_id'])
            associations.append({'relation_id': row['relation_id'], 'attached_to': attached})
    if args.get('to_target'):
        destination = next(seed for seed in seeds if args['to_target'] == seed['input']
                           or args['to_target'] in seed.get('aliases', []))
        pairs = [(seed, destination) for seed in seeds if seed['seed_ref'] != destination['seed_ref']]
    else:
        pairs = list(combinations(seeds, 2))
    all_paths, pair_results = [], []
    detail_rows = {name: [] for name in DETAILS}
    expanded_states = 0
    for first, last in pairs:
        forward_found = False
        for reverse, (source, destination) in enumerate(((first, last), (last, first))):
            paths, path_reasons, expanded = _paths(ctx, source, destination, outgoing, relations,
                    args['max_hops'], max(0, budgets['max_paths'] - len(all_paths)), max(0, budgets['max_states'] - expanded_states),
                    selected_nodes, selected_relations, budgets)
            expanded_states += expanded
            reasons.update(path_reasons)
            trace, details, trace_reasons = _trace_pair(ctx, assets, {**args, '_reverse': bool(reverse)}, source,
                                                       destination, relations, outgoing, budgets)
            reasons.update(trace_reasons)
            if trace['status'] == 'not_found' and any(relations[rid]['relation_kind'] == 'co_script'
                                                      for path in paths for rid in path['relation_ids']):
                trace['status'] = 'unknown'
                details['diagnostics'].append({'pair_ref': _key('pair', [source['seed_ref'], destination['seed_ref']]),
                                              'from_seed_ref': source['seed_ref'], 'to_seed_ref': destination['seed_ref'],
                                              'code': 'co_script_not_proof'})
            for name in DETAILS:
                detail_rows[name].extend(details[name])
            pair_ref = _key('pair', [source['seed_ref'], destination['seed_ref']])
            pair_query = {key: value for key, value in ctx.query.items()
                          if key in {'direction', 'max_hops', 'source_version_id', 'pipeline_id', 'source_field', 'target_field', 'max_output_chars'}}
            pair_query = {key: value for key, value in pair_query.items()
                          if value != {'direction': 'both', 'max_hops': 2, 'max_output_chars': 12000}.get(key, object())}
            pair_query.update(targets=[first['input']], to_target=last['input'], mode='exact_trace',
                              expected_catalog_fingerprint=ctx.fingerprint)
            pair_result = {'pair_ref': pair_ref, 'from_seed_ref': source['seed_ref'], 'to_seed_ref': destination['seed_ref'],
                           'logical_connectivity': 'connected' if paths else 'unknown' if path_reasons else 'not_found',
                           'exact_trace_status': trace['status'],
                           'diagnostic_codes': sorted({d['code'] for d in details['diagnostics']}),
                           'detail_counts': {name: len(values) for name, values in details.items() if values}}
            pair_result['trace_queries'] = [_query(pair_query)]
            if reverse and paths and not forward_found:
                pair_result['direction_note'] = 'reverse_path_found'
            forward_found = forward_found or bool(paths)
            if reverse and (args.get('source_field') or args.get('target_field')):
                pair_result['field_bindings_swapped'] = True
            pair_results.append(pair_result)
            for path in paths:
                if _proof_matches(path, relations, trace.get('segments', [])):
                    path['exact_trace_status'] = trace['status']
                elif trace['status'] == 'not_found':
                    # A co-script edge is not represented in the proof engine.
                    path['exact_trace_status'] = ('unknown' if any(relations[r]['relation_kind'] == 'co_script'
                                                    for r in path['relation_ids']) else 'not_found')
                elif trace['status'] == 'unknown':
                    path['exact_trace_status'] = 'unknown'
                path['trace_queries'] = [_query(pair_query)]
                selected_nodes.update(path['node_keys'])
                selected_relations.update(path['relation_ids'])
            all_paths.extend(paths)
    all_paths.sort(key=lambda p: (p['macro_hops'], p['from_seed_ref'], p['to_seed_ref'], p['relation_ids']))
    if args['direction'] == 'between':
        selected_nodes = {seed['node_id'] for seed in seeds} | {nid for path in all_paths for nid in path['node_keys']}
        selected_relations = {rid for path in all_paths for rid in path['relation_ids']}
        associations = []
    nodes = {nid: _node(ctx, nid, placements[nid]) for nid in sorted(selected_nodes)}
    for nid, row in nodes.items():
        hops = defaultdict(set)
        for position in row['placements']:
            hops[position['seed_ref']].add(position['hop'])
        row['cycle'] = any(any(h < 0 for h in group) and any(h > 0 for h in group) for group in hops.values())
        # Seeds retain hop 0; a positive-length cycle through a seed still needs
        # an explicit cycle marker even though BFS does not revisit its root.
        pending, seen = [peer for peer, rid in outgoing[nid] if rid in selected_relations], set()
        while pending and not row['cycle']:
            peer = pending.pop()
            if peer == nid:
                row['cycle'] = True
                break
            if peer in seen:
                continue
            seen.add(peer)
            pending.extend(other for other, rid in outgoing[peer] if rid in selected_relations and other not in seen)
    layers = defaultdict(list)
    for nid, node in nodes.items():
        for position in node['placements']:
            layers[position['seed_ref'], position['hop']].append(nid)
    topology_layers = [{'seed_ref': seed, 'hop': hop, 'node_keys': sorted(ids)} for (seed, hop), ids in sorted(layers.items())]
    seed_nodes = {seed['node_id'] for seed in seeds}
    ordered_relations = [row['relation_id'] for row in rows if row['relation_id'] in selected_relations]
    incident = {nid for rid in selected_relations for nid in _endpoints(relations[rid])}
    entries = [('relation', rid) for rid in ordered_relations] + [('node', nid) for nid in sorted(selected_nodes - incident - seed_nodes)]
    section = args['section']
    steps = _step_rows(assets, args['pipeline_id'], args.get('source_version_id')) if section == 'steps' else []
    primary = (entries if section == 'graph' else all_paths if section == 'paths' else steps if section == 'steps'
               else pair_results if section == 'pairs' else detail_rows[section])
    unit = 'topology_entries' if section == 'graph' else 'pipeline_steps' if section == 'steps' else 'pair_results' if section == 'pairs' else section
    offset, limit = args['offset'], args['limit']
    if offset > len(primary):
        raise QueryError('invalid_cursor', 'Offset is beyond this stable collection')
    base = ctx.base()
    base.update(seeds=seeds, pair_results=[], nodes={}, relations={}, paths=[], entry_refs=[],
                topology_layers=[], association_layers=[], trace_summary='checked' if pairs else 'not_requested',
                trace_proof_kind='static_evidence', zero_detail_counts_omitted=True,
                trace_counts={'pair_directions': len(pair_results), **{status: sum(p['exact_trace_status'] == status for p in pair_results)
                                                                     for status in ('found', 'not_found', 'unknown', 'not_checked')}},
                search_scope={'node_count': len(selected_nodes), 'edge_count': len(selected_relations),
                              'limits_reached': sorted(reasons), 'max_hops': args['max_hops'],
                              'source_version_id': args.get('source_version_id'), 'pipeline_id': args.get('pipeline_id'),
                              'expanded_path_states': expanded_states, 'budgets': budgets},
                diagnostics=diagnostics[:8])
    base['coverage'] = {'complete': not reasons and not diagnostics,
                        'reasons': sorted(reasons | {row['code'] for row in diagnostics})}
    if args['mode'] == 'exact_trace':
        base['trace_queries'] = {name: _query({**ctx.query, 'section': name, 'offset': 0,
                                              'expected_catalog_fingerprint': ctx.fingerprint}) for name in DETAILS}

    def assemble(selected, path_preview=(), pair_preview=()):
        result = deepcopy(base)
        needed_nodes, needed_relations = set(seed_nodes), set()
        if section == 'graph':
            for kind, identity in selected:
                result['entry_refs'].append({'kind': kind, 'id': identity})
                if kind == 'relation':
                    needed_relations.add(identity)
                else:
                    needed_nodes.add(identity)
            result['paths'] = deepcopy(list(path_preview))
        elif section == 'paths':
            result['paths'] = deepcopy(selected)
            result['entry_refs'] = [path['path_ref'] for path in selected]
        elif section == 'steps':
            result['pipeline_steps'] = deepcopy(selected)
            result['entry_refs'] = [step['entry_ref'] for step in selected]
        elif section == 'pairs':
            result['pair_results'] = deepcopy(selected)
            result['entry_refs'] = [pair['pair_ref'] for pair in selected]
        else:
            result['trace_details'] = deepcopy(selected)
            result['entry_refs'] = [f'{section}:{offset + i}' for i in range(len(selected))]
        for path in result['paths']:
            needed_relations.update(path['relation_ids'])
            needed_nodes.update(path['node_keys'])
        for rid in needed_relations:
            needed_nodes.update(_endpoints(relations[rid]))
        for nid in sorted(needed_nodes):
            node = nodes.get(nid) or _node(ctx, nid)
            if nid in seed_nodes:
                result['nodes'][nid] = node
            else:
                # Relationship endpoint closure must be an index, not repeated
                # micro-cards. Distances remain in topology_layers, full details
                # are recoverable with get_node(node_id).
                result['nodes'][nid] = {key: node[key] for key in ('node_id', 'name', 'cycle', 'placements') if key in node}
        result['relations'] = {rid: relations[rid] for rid in ordered_relations if rid in needed_relations}
        result['topology_layers'] = [{**layer, 'node_keys': [nid for nid in layer['node_keys'] if nid in needed_nodes]}
                                      for layer in topology_layers if any(nid in needed_nodes for nid in layer['node_keys'])]
        result['association_layers'] = [layer for layer in associations if layer['relation_id'] in needed_relations]
        result['page'] = ctx.page(unit, offset, limit, len(selected), len(primary), section=section)
        if reasons - {'max_hops'} or diagnostics:
            result['page']['total_kind'] = 'lower_bound'
        if section == 'graph':
            result['path_page'] = ctx.page('paths', 0, limit, len(result['paths']), len(all_paths), section='paths')
            if reasons - {'max_hops'}:
                result['path_page']['total_kind'] = 'lower_bound'
        if section != 'pairs':
            result['pair_results'] = deepcopy(list(pair_preview))
            result['pair_page'] = ctx.page('pair_results', 0, limit, len(pair_preview), len(pair_results), section='pairs')
        if not ctx.fits(result):
            for nid, node in result['nodes'].items():
                if nid not in seed_nodes:
                    node.pop('name', None)
                    node.pop('placements', None)
                    if not node.get('cycle'):
                        node.pop('cycle', None)
            result['endpoint_names_omitted'] = True
            result['endpoint_projection_compacted'] = True
            result['node_details_tool'] = 'db_kb_get_node'
        return result

    selected = []
    result = assemble(selected)
    for item in primary[offset:offset + limit]:
        candidate = assemble([*selected, item])
        if not ctx.fits(candidate):
            if not selected:
                raise QueryError('response_item_too_large', 'Minimal lineage entry and its endpoint closure exceed max_output_chars',
                                 recovery=[ctx.continuation(max_output_chars=48000)] if ctx.max_chars < 48000 else
                                 [{'action': 'narrow_targets_or_pipeline', 'reason': 'Atomic endpoint closure exceeds 48000 characters.'}])
            break
        selected.append(item)
        result = candidate
    pair_preview = []
    if section != 'pairs':
        for row in pair_results:
            candidate = assemble(selected, pair_preview=[*pair_preview, row])
            if not ctx.fits(candidate):
                break
            pair_preview.append(row)
            result = candidate
    if section == 'graph':
        preview = []
        for path in all_paths[:limit]:
            candidate = assemble(selected, [*preview, path], pair_preview)
            if not ctx.fits(candidate):
                break
            preview.append(path)
            result = candidate
    if args['include_pipeline_steps'] and section != 'steps':
        result['steps_queries'] = [_query({**ctx.query, 'pipeline_id': pid, 'section': 'steps', 'offset': 0,
                                         'expected_catalog_fingerprint': ctx.fingerprint})
                                   for pid in sorted(selected_nodes & assets.pipeline_subgraphs.keys())]
        if not ctx.fits(result):
            result.pop('steps_queries')
            result['diagnostics'].append({'code': 'steps_preview_omitted', 'scope': 'pipeline_steps',
                                          'message': 'Query a displayed pipeline_id with section=steps.'})
        else:
            previews = []
            for pid in sorted(selected_nodes & assets.pipeline_subgraphs.keys()):
                row = next((step for step in _step_rows(assets, pid, args.get('source_version_id')) if step['kind'] == 'step'), None)
                if row is None:
                    continue
                candidate = {**result, 'pipeline_steps': [*previews, row]}
                if not ctx.fits(candidate):
                    break
                previews.append(row)
                result = candidate
    return ctx.finish(result, primary_count=len(primary))
