"""Plan first-class pipeline work while preserving an accepted physical partition."""
from collections import defaultdict

from .processing_contracts import stable_id


def pipeline_cost(subgraph):
    """Count source ranges once per version; internal records are not physical tables."""
    steps = [r for r in subgraph['records'].values() if r['kind'] == 'step']
    explaining = [r for r in steps if r.get('semantic_requirement') != 'structural']
    ranges = defaultdict(list)
    for step in explaining:
        ranges[step['source_version_id']].append(step['source_offsets'])
    total = 0
    for spans in ranges.values():
        end = -1
        for start, stop in sorted(spans):
            total += max(0, stop - max(start, end))
            end = max(end, stop)
    return {'step_count': len(steps), 'source_version_count': len({r['source_version_id'] for r in steps}),
            'explanation_step_count': len(explaining), 'structural_step_count': len(steps) - len(explaining),
            'required_range_chars': total, 'semantic_work_items': 1 + len(explaining),
            'local_record_count': len(subgraph['records']),
            'physical_table_count': 0}


def pipeline_features(assets):
    """Explicit macro identities and costs for independent algorithm experiments."""
    return [{'node_id': pid, 'kind': 'temp_pipeline', 'cost': pipeline_cost(graph),
             'input_node_ids': sorted({b['external_node_id'] for b in graph['boundaries'] if b['direction'] == 'input'}),
             'output_node_ids': sorted({b['external_node_id'] for b in graph['boundaries'] if b['direction'] == 'output'}),
             'output_steps': [{'step_id': b['step_id'], 'external_node_id': b['external_node_id'],
                               'source_version_id': b['source_version_id']}
                              for b in graph['boundaries'] if b['direction'] == 'output'],
             'structure_fingerprint': graph['structure_fingerprint']}
            for pid, graph in sorted(assets.pipeline_subgraphs.items())]


def inherited_tasks(assets, plan, clusters):
    """Reject partial ownership inheritance rather than silently reassign sources."""
    physical = {nid for nid, n in assets.nodes.items() if n.raw['object'].get('type') != 'temp_pipeline'}
    old = plan.get('ownership', {})
    old_tasks = {t['shard_id']: t for t in plan.get('tasks', [])}
    if len(old_tasks) != len(plan.get('tasks', [])) or physical - old.get('nodes', {}).keys():
        raise ValueError('Inherited plan must cover every physical node with unique tasks')
    expected = {c['cluster_id']: set(c['member_ids']) for c in clusters}
    actual = {sid: set(t.get('core_node_ids', [])) for sid, t in old_tasks.items() if t.get('core_node_ids')}
    if expected != actual:
        raise ValueError('Inherited plan must preserve the current physical core partition')
    referenced = {old['nodes'][nid] for nid in physical}
    referenced.update(old.get('texts', {}).get(tid) for tid in assets.texts if tid in old.get('texts', {}))
    if referenced - old_tasks.keys():
        raise ValueError('Inherited ownership references an unknown task')
    tasks = []
    for sid in sorted(referenced | expected.keys()):
        previous = old_tasks[sid]
        owned = sorted(nid for nid in physical if old['nodes'][nid] == sid)
        tasks.append({'shard_id': sid, 'kind': previous['kind'], 'owned_node_ids': owned,
                      'core_node_ids': sorted(expected.get(sid, ())), 'owned_edge_ids': [], 'owned_text_ids': [],
                      'readonly_text_ids': [], 'clustering_rationale': previous.get('clustering_rationale', ''),
                      '_inherited_primary_evidence_unit_ids': list(previous.get('primary_evidence_unit_ids', [])),
                      'ownership_policy': 'inherited_physical_control'})
    return tasks


def assign_pipelines(assets, tasks, ownership, units, routed_units, *, preserve_partition=False):
    """Output write steps vote; ties use additional source-range cost and stable ID."""
    by_task = {t['shard_id']: t for t in tasks}
    decisions = []
    known_ranges = defaultdict(lambda: defaultdict(list))
    for task in tasks:
        inherited = task.pop('_inherited_primary_evidence_unit_ids', None)
        evidence_ids = set(inherited if inherited is not None else routed_units.get(task['shard_id'], ()))
        if inherited is None:
            for nid in task['owned_node_ids']:
                evidence_ids.update(r.get('unit_id') for r in assets.nodes[nid].raw.get('evidence', []))
        for uid in evidence_ids:
            unit = units.get(uid, {})
            steps = [*unit.get('sql_steps', []), *([unit['sql_step']] if unit.get('sql_step') else [])]
            for step in steps:
                known_ranges[task['shard_id']][units[uid]['source_version_id']].append(step['source_offsets'])

    def extra_cost(sid, graph):
        additions = defaultdict(list)
        for record in graph['records'].values():
            if record['kind'] == 'step' and record.get('semantic_requirement') != 'structural':
                additions[record['source_version_id']].append(record['source_offsets'])
        def count(groups):
            value = 0
            for spans in groups.values():
                end = -1
                for start, stop in sorted(spans):
                    value += max(0, stop - max(end, start))
                    end = max(end, stop)
            return value
        current = known_ranges[sid]
        combined = {version: current.get(version, []) + additions.get(version, [])
                    for version in current.keys() | additions.keys()}
        return count(combined) - count(current)

    for pid, graph in sorted(assets.pipeline_subgraphs.items()):
        votes = defaultdict(set)
        for boundary in graph['boundaries']:
            if boundary['direction'] == 'output':
                sid = ownership['nodes'][boundary['external_node_id']]
                votes[sid].add(boundary['step_id'])
        active = {sid for sid in votes if by_task[sid]['core_node_ids']}
        candidates = active or set(votes)
        policy = 'output_step_votes_then_additional_ranges'
        if not candidates:
            candidates = {ownership['nodes'][b['external_node_id']] for b in graph['boundaries']}
            policy = 'input_owner_fallback_no_registered_output'
        if not candidates:
            sid = stable_id('shard', {'pipeline': pid})
            by_task[sid] = {'shard_id': sid, 'kind': 'tables', 'owned_node_ids': [], 'core_node_ids': [],
                            'owned_edge_ids': [], 'owned_text_ids': [], 'readonly_text_ids': [],
                            'clustering_rationale': 'Pipeline has no registered physical boundary.'}
            tasks.append(by_task[sid])
            candidates = {sid}
            policy = 'detached_pipeline_no_registered_boundary'
        ranks = {sid: (-len(votes[sid]), extra_cost(sid, graph), sid) for sid in candidates}
        owner = min(ranks, key=ranks.get)
        if preserve_partition:
            owner = ownership['nodes'].get(pid)
            if owner not in by_task or pid not in by_task[owner]['core_node_ids']:
                raise ValueError('Macro partition must assign every pipeline exactly once')
            policy = 'explicit_macro_partition'
        ownership['nodes'][pid] = owner
        task = by_task[owner]
        if pid not in task['owned_node_ids']:
            task['owned_node_ids'].append(pid)
        task.setdefault('pipeline_work', {})[pid] = {
            'structure_fingerprint': graph['structure_fingerprint'], 'local_ids': sorted(graph['records']),
            'step_ids': sorted(r['local_id'] for r in graph['records'].values() if r['kind'] == 'step'),
            'cost': pipeline_cost(graph), 'owner_shard_id': owner}
        for record in graph['records'].values():
            if record['kind'] == 'step' and record.get('semantic_requirement') != 'structural':
                known_ranges[owner][record['source_version_id']].append(record['source_offsets'])
        decisions.append({'pipeline_node_id': pid, 'owner_shard_id': owner, 'policy': policy,
                          'scope': 'core' if task['core_node_ids'] else 'deferred',
                          'candidates': [{'shard_id': sid, 'output_write_steps': len(votes[sid]),
                                          'additional_required_chars': ranks[sid][1]}
                                         for sid in sorted(candidates)]})
    return decisions


def add_pipeline_evidence(task, assets, units, scores, reasons):
    """Pipeline owners receive each actual step; boundary connections need no prose."""
    for pid in task.get('pipeline_work', {}):
        graph = assets.pipeline_subgraphs[pid]
        for record in graph['records'].values():
            if record['kind'] != 'step':
                continue
            for ref in record.get('evidence', []):
                uid = ref['unit_id']
                if uid not in units:
                    continue
                scores[uid] = 0
                if reasons is not None and record.get('semantic_requirement') != 'structural':
                    reasons.setdefault(uid, []).append('owned_pipeline_step')
                    reasons[uid] = sorted(set(reasons[uid]))
                    task.get('equivalent_primary_steps', {}).pop(uid, None)

