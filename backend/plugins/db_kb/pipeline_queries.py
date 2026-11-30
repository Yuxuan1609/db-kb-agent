"""Exact asset tracing: every macro pipeline crossing needs a real internal path."""
from collections import defaultdict, deque

from .pipeline_graph import validate_subgraph
from .processing_contracts import canonical_hash


def _refs(rows):
    values = {canonical_hash(row): row for row in rows}
    return [values[key] for key in sorted(values)]


def _field_ids(raw):
    return {f['field_id'] for f in raw.get('fields', [])}


def _field_id(value, node_id, raw):
    if value is None or value in _field_ids(raw):
        return value
    for prefix in (node_id + '#field.', node_id + '.', raw.get('object', {}).get('fully_qualified_name', '') + '.'):
        if value.startswith(prefix) and value[len(prefix):] in _field_ids(raw):
            return value[len(prefix):]
    return value


def _field_paths(graph, source_node_id, field, version):
    """Traverse explicit step mappings, with deterministic retained-row identity."""
    records = graph['records']
    adjacency = defaultdict(list)
    partial = {d.get('local_id') for d in graph.get('diagnostics', []) if d['code'] in {'partial_step', 'read_after_drop'}}
    for sid, step in records.items():
        if step['kind'] != 'step' or step['source_version_id'] != version:
            continue
        for mapping in step.get('semantic', {}).get('field_mappings', []):
            source, target = mapping.get('from_local_id'), mapping.get('to_local_id')
            ff, tf = mapping.get('from_field'), mapping.get('to_field')
            if (source not in step['read_local_ids'] or target != step['write_local_id']
                    or ff not in _field_ids(records[source]) or tf not in _field_ids(records[target])):
                continue
            uncertain = sid in partial or mapping.get('basis') in {'pending', 'conflict', 'unknown'}
            item = {'step_id': sid, 'from_local_id': source, 'to_local_id': target,
                    'from_field': ff, 'to_field': tf, 'source_version_id': version,
                    'evidence': mapping.get('evidence') or step.get('evidence', []),
                    'basis': mapping.get('basis', step.get('semantic', {}).get('basis', 'unknown'))}
            adjacency[source, ff].append(((target, tf), item, uncertain))
    for relation in graph['relations']:
        if relation['role'] != 'retained_rows' or relation['source_version_id'] != version:
            continue
        source, target = relation['from_local_id'], relation['to_local_id']
        for field_id in sorted(_field_ids(records[source]) & _field_ids(records[target])):
            adjacency[source, field_id].append(((target, field_id), {
                **relation, 'from_field': field_id, 'to_field': field_id,
                'basis': 'direct', 'kind': 'retained_rows'}, False))
    starts = [(b['local_id'], field) for b in graph['boundaries']
              if b['source_version_id'] == version and b['direction'] == 'input'
              and b['external_node_id'] == source_node_id and field in _field_ids(records[b['local_id']])]
    queue = deque((start, start[0], [], False) for start in sorted(starts))
    seen, paths = set(), {}
    while queue:
        key, origin, path, uncertain = queue.popleft()
        state = (origin, *key, uncertain)
        if state in seen:
            continue
        seen.add(state)
        identity = (origin, *key)
        if identity not in paths or paths[identity][1] and not uncertain:
            paths[identity] = (path, uncertain)
        for target, item, gap in adjacency[key]:
            queue.append((target, origin, [*path, item], uncertain or gap))
    grouped = defaultdict(list)
    for (_, local_id, field_id), value in paths.items():
        grouped[local_id, field_id].append(value)
    return grouped


def _path_order(graph, path):
    steps = []
    for part in path:
        ids = ([part['step_id']] if part.get('step_id') else
               [part.get('from_local_id'), part.get('to_local_id')])
        steps.extend(graph['records'][sid] for sid in ids
                     if sid in graph['records'] and graph['records'][sid]['kind'] == 'step')
    result = ({'input_source_offset': steps[0]['source_offsets'][0],
               'output_source_offset': steps[-1]['source_offsets'][0]}
              if steps and all(step.get('source_offsets') for step in steps) else {})
    if path:
        result['input_physical_name'] = graph['records'][path[0]['from_local_id']].get('physical_name')
        result['output_physical_name'] = graph['records'][path[-1]['to_local_id']].get('physical_name')
    return result


def _pipeline_paths(graph, source, version):
    """Keep distinct physical read/write occurrences when crossing pipelines."""
    boundaries = [b for b in graph['boundaries'] if b['source_version_id'] == version]
    starts = sorted(b['local_id'] for b in boundaries if b['direction'] == 'input' and b['external_node_id'] == source)
    targets = {b['local_id']: b['external_node_id'] for b in boundaries if b['direction'] == 'output'}
    partial = {d.get('local_id') for d in graph.get('diagnostics', []) if d['code'] in {'partial_step', 'read_after_drop'}}
    adjacency = defaultdict(list)
    for edge in graph['relations']:
        if edge['source_version_id'] == version:
            adjacency[edge['from_local_id']].append(edge)
    found, reached = [], set()
    for start in starts:
        queue, seen, paths = deque([(start, [], False)]), set(), {}
        while queue:
            local_id, path, uncertain = queue.popleft()
            if (local_id, uncertain) in seen:
                continue
            seen.add((local_id, uncertain))
            if local_id in targets and (local_id not in paths or paths[local_id][1] and not uncertain):
                paths[local_id] = (path, uncertain)
            for edge in adjacency[local_id]:
                gap = edge['from_local_id'] in partial or edge['to_local_id'] in partial
                queue.append((edge['to_local_id'], [*path, edge], uncertain or gap))
        for local_id, (path, uncertain) in paths.items():
            destination = targets[local_id]
            reached.add(destination)
            found.append((destination, {'status': 'unknown' if uncertain else 'found', 'path': path,
                'evidence': _refs(ref for edge in path for ref in edge.get('evidence', [])),
                'diagnostics': [{'code': 'partial_step_path'}] if uncertain else []}))
    diagnostics = [d for d in graph.get('diagnostics', []) if d.get('source_version_id') == version]
    if diagnostics:
        found.extend((destination, {'status': 'unknown', 'path': [], 'evidence': [], 'diagnostics': diagnostics})
                     for destination in sorted(set(targets.values()) - reached))
    return found


def trace_assets(assets, source, target, *, source_version_id=None, source_field=None,
                 target_field=None, pipeline_node_id=None):
    """Return found/not_found/unknown, preserving evidence for each actual segment.

    A path crossing script versions without an explicit execution binding is a
    candidate, returned as unknown. Missing field mappings also remain unknown;
    macro reachability never substitutes for a mapping or an internal path.
    """
    result = {'status': 'not_found', 'granularity': 'internal', 'source_node_id': source,
              'target_node_id': target, 'source_field': source_field, 'target_field': target_field,
              'segments': [], 'path': [], 'evidence': [], 'diagnostics': []}
    if source not in assets.nodes or target not in assets.nodes:
        return {**result, 'status': 'unknown', 'diagnostics': [{'code': 'unknown_asset_endpoint'}]}
    if any(assets.nodes[nid].raw.get('object', {}).get('type') == 'temp_pipeline' for nid in (source, target)):
        return {**result, 'status': 'unknown', 'diagnostics': [{'code': 'pipeline_endpoint_requires_physical_boundary'}]}
    if pipeline_node_id is not None and pipeline_node_id not in assets.pipeline_subgraphs:
        return {**result, 'status': 'unknown', 'diagnostics': [{'code': 'unknown_pipeline', 'pipeline_node_id': pipeline_node_id}]}
    field_mode = source_field is not None or target_field is not None
    source_field = _field_id(source_field, source, assets.nodes[source].raw)
    target_field = _field_id(target_field, target, assets.nodes[target].raw)
    result.update(source_field=source_field, target_field=target_field)
    for nid, field_id in ((source, source_field), (target, target_field)):
        if field_id is not None and field_id not in _field_ids(assets.nodes[nid].raw):
            return {**result, 'status': 'unknown', 'diagnostics': [
                {'code': 'unregistered_field', 'node_id': nid, 'field_id': field_id}]}
    pipes = assets.pipeline_subgraphs
    if pipeline_node_id is not None:
        pipes = {pipeline_node_id: pipes[pipeline_node_id]}
    by_input = defaultdict(set)
    overwrites = defaultdict(set)
    for nid, node in assets.nodes.items():
        for step in node.raw.get('write_step_refs', []):
            if step.get('full_overwrite'):
                overwrites[nid, step['source_version_id']].add((step['source_offsets'][0], step.get('physical_target')))
    for pid, graph in sorted(pipes.items()):
        validate_subgraph(graph)
        for boundary in graph['boundaries']:
            if boundary['direction'] == 'input':
                by_input[boundary['external_node_id']].add(pid)
            elif graph['records'][boundary['step_id']].get('full_overwrite'):
                step = graph['records'][boundary['step_id']]
                physical = graph['records'][boundary['local_id']].get('physical_name')
                overwrites[boundary['external_node_id'], boundary['source_version_id']].add((step['source_offsets'][0], physical))
    direct = defaultdict(list)
    if pipeline_node_id is None:
        for eid, edge in sorted(assets.edges.items()):
            raw = edge.raw
            if raw['kind'] == 'lineage' and raw.get('lineage_level', 'direct') == 'direct':
                direct[raw['from_node_id']].append((eid, raw))
                for step in raw.get('direct_step_refs', []):
                    if step.get('full_overwrite'):
                        overwrites[raw['to_node_id'], step['source_version_id']].add((step['source_offsets'][0], step.get('physical_target')))
    cache, table_cache = {}, {}

    def outgoing(node_id, field):
        key = (node_id, field)
        if key in cache:
            return cache[key]
        arcs = []
        for eid, edge in direct[node_id]:
            destination = edge['to_node_id']
            bindings = edge.get('direct_step_refs') or [
                {'source_version_id': version, 'evidence': [ref for ref in edge.get('evidence', [])
                                                           if ref.get('source_version_id') == version]}
                for version in sorted({ref.get('source_version_id') for ref in edge.get('evidence', [])} or {None}, key=str)]
            for binding in bindings:
                version = binding['source_version_id']
                if source_version_id is not None and version not in {None, source_version_id}:
                    continue
                refs = binding.get('evidence', [])
                base = {'kind': 'direct', 'edge_id': eid, 'from_node_id': node_id,
                        'to_node_id': destination, 'source_version_id': version, 'evidence': refs,
                        'input_physical_name': binding.get('physical_source'),
                        'output_physical_name': binding.get('physical_target')}
                gaps = [] if version is not None else [{'code': 'missing_version_binding', 'edge_id': eid}]
                if binding.get('source_offsets'):
                    base.update(input_source_offset=binding['source_offsets'][0],
                                output_source_offset=binding['source_offsets'][0], step_id=binding.get('step_id'))
                if binding.get('partial'):
                    gaps.append({'code': 'incomplete_direct_step', 'edge_id': eid, 'step_id': binding.get('step_id')})
                if not field_mode:
                    arcs.append((destination, None, base, gaps))
                    continue
                mappings = [m for m in edge.get('field_mappings', [])
                            if _field_id(m.get('from_field'), node_id, assets.nodes[node_id].raw) == field]
                mapped = set()
                for mapping in mappings:
                    output = _field_id(mapping.get('to_field'), destination, assets.nodes[destination].raw)
                    if output not in _field_ids(assets.nodes[destination].raw):
                        continue
                    mapped.add(output)
                    evidence = mapping.get('evidence') or refs
                    mapping_versions = {ref.get('source_version_id') for ref in evidence}
                    if version is not None and mapping_versions and version not in mapping_versions:
                        continue
                    uncertainty = [{'code': 'uncertain_field_mapping', 'edge_id': eid}] if mapping.get('basis') in {'pending', 'conflict', 'unknown'} else []
                    arcs.append((destination, output, {**base, 'from_field': field, 'to_field': output,
                                 'field_mapping': mapping, 'evidence': evidence}, gaps + uncertainty))
                fields = _field_ids(assets.nodes[destination].raw) or {None}
                for output in sorted(fields - mapped, key=str):
                    arcs.append((destination, output, {**base, 'from_field': field, 'to_field': output},
                                 gaps + [{'code': 'missing_field_mapping', 'edge_id': eid}]))
        for pid in sorted(by_input[node_id]):
            graph = pipes[pid]
            versions = {b['source_version_id'] for b in graph['boundaries']
                        if b['direction'] == 'input' and b['external_node_id'] == node_id}
            for version in sorted(versions):
                if source_version_id is not None and version != source_version_id:
                    continue
                mapped_paths = _field_paths(graph, node_id, field, version) if field_mode else {}
                table_key = (pid, node_id, version)
                if table_key not in table_cache:
                    table_cache[table_key] = _pipeline_paths(graph, node_id, version)
                for destination, traced in table_cache[table_key]:
                    base = {'kind': 'pipeline', 'pipeline_node_id': pid, 'from_node_id': node_id,
                            'to_node_id': destination, 'source_version_id': version,
                            'path': traced['path'], 'evidence': traced['evidence'],
                            **_path_order(graph, traced['path'])}
                    gaps = [] if traced['status'] == 'found' else [
                        {'code': 'incomplete_internal_path', 'pipeline_node_id': pid,
                         'details': traced.get('diagnostics', [])}]
                    if not field_mode:
                        arcs.append((destination, None, base, gaps))
                        continue
                    fields = _field_ids(assets.nodes[destination].raw) or {None}
                    for output in sorted(fields, key=str):
                        alternatives = [entry for b in graph['boundaries']
                            if b['direction'] == 'output' and b['external_node_id'] == destination
                            and b['source_version_id'] == version
                            for entry in mapped_paths.get((b['local_id'], output), [])]
                        item = {**base, 'from_field': field, 'to_field': output}
                        if not alternatives:
                            arcs.append((destination, output, item, gaps + [
                                {'code': 'missing_internal_field_mapping', 'pipeline_node_id': pid}]))
                        else:
                            for path, uncertain in alternatives:
                                field_item = {**item, 'field_path': path,
                                    'evidence': _refs(ref for part in path for ref in part.get('evidence', [])),
                                    **_path_order(graph, path)}
                                # A mapping proves its own path, independent of
                                # unrelated incomplete branches.
                                diagnostics = [{'code': 'uncertain_internal_field_mapping', 'pipeline_node_id': pid}] if uncertain else []
                                arcs.append((destination, output, field_item, diagnostics))
        cache[key] = arcs
        return arcs

    fields = ({source_field} if source_field is not None else _field_ids(assets.nodes[source].raw) or {None}) if field_mode else {None}
    queue = deque((source, field, source_version_id, None, None, [], []) for field in sorted(fields, key=str))
    seen, candidate = set(), None
    while queue:
        nid, field, version, last_write, physical, segments, diagnostics = queue.popleft()
        state = (nid, field, version, last_write, physical, bool(diagnostics))
        if state in seen:
            continue
        seen.add(state)
        if nid == target and (target_field is None or field == target_field):
            answer = {**result, 'status': 'unknown' if diagnostics else 'found',
                      'segments': segments, 'path': segments,
                      'evidence': _refs(ref for segment in segments for ref in segment.get('evidence', [])),
                      'diagnostics': diagnostics}
            if not diagnostics:
                return answer
            candidate = candidate or answer
            continue
        for destination, output, segment, gaps in outgoing(nid, field):
            next_version = segment['source_version_id']
            extra = []
            next_physical = segment.get('input_physical_name')
            if segments and physical and next_physical and physical != next_physical:
                continue
            if version is not None and next_version is not None and version != next_version:
                extra = [{'code': 'unbound_cross_version_execution', 'from_source_version_id': version,
                          'to_source_version_id': next_version, 'at_node_id': nid}]
            elif segments:
                read_at = segment.get('input_source_offset')
                if last_write is None or read_at is None:
                    extra = [{'code': 'unbound_execution_order', 'at_node_id': nid}]
                elif read_at < last_write:
                    continue
                else:
                    barriers = [(offset, name) for offset, name in overwrites[nid, version]
                                if last_write < offset < read_at]
                    if any(name == physical for _, name in barriers if name is not None):
                        continue
                    if any(name is None for _, name in barriers):
                        extra.append({'code': 'unbound_overwrite_instance', 'at_node_id': nid})
                if not physical or not next_physical:
                    extra.append({'code': 'unbound_physical_instance', 'at_node_id': nid})
            queue.append((destination, output, next_version or version, segment.get('output_source_offset'),
                          segment.get('output_physical_name'),
                          [*segments, segment], [*diagnostics, *gaps, *extra]))
    return candidate or result

