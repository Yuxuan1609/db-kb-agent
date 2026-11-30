"""Fold independent material tasks when the total dispatch budget is exceeded."""


def converge_independent_tasks(tasks, ownership, routed_units, units, text_units, candidates, limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('max_execution_shards must be a positive integer')
    if sum(bool(t['core_node_ids']) for t in tasks) > limit:
        raise ValueError('Core clusters must converge before execution planning')
    diagnostics = []

    def evidence(task):
        ids = set(routed_units.get(task['shard_id'], ()))
        for n in task['owned_node_ids']:
            ids.update(candidates[n])
        for tid in task['owned_text_ids'] + task['readonly_text_ids']:
            ids.update(text_units[tid])
        return ids

    while len(tasks) > limit:
        source = min((t for t in tasks if not t['core_node_ids']),
                     key=lambda t: (len(evidence(t)), t['shard_id']))
        source_evidence = evidence(source)
        source_versions = {units[u]['source_version_id'] for u in source_evidence}

        def rank(target):
            ids = evidence(target)
            versions = {units[u]['source_version_id'] for u in ids}
            return (-len(source_evidence & ids), -len(source_versions & versions),
                    target['kind'] != source['kind'], len(ids), target['shard_id'])

        target = min((t for t in tasks if t is not source), key=rank)
        shared_units = len(source_evidence & evidence(target))
        target.setdefault('absorbed_material_groups', []).extend(
            [{'shard_id': source['shard_id'], 'kind': source['kind'],
              'owned_node_ids': list(source['owned_node_ids']), 'owned_text_ids': list(source['owned_text_ids'])},
             *source.get('absorbed_material_groups', [])])
        for key in ('owned_node_ids', 'owned_edge_ids', 'owned_text_ids', 'readonly_text_ids'):
            target[key] = sorted(set(target[key]) | set(source[key]))
        target['readonly_text_ids'] = sorted(set(target['readonly_text_ids']) - set(target['owned_text_ids']))
        for kind, key in (('nodes', 'owned_node_ids'), ('edges', 'owned_edge_ids'), ('texts', 'owned_text_ids')):
            ownership[kind].update((asset, target['shard_id']) for asset in source[key])
        routed_units.setdefault(target['shard_id'], set()).update(routed_units.pop(source['shard_id'], set()))
        if target['owned_node_ids']:
            target['kind'] = 'tables'
        diagnostics.append({'code': 'execution_count_convergence', 'source_shard_id': source['shard_id'],
                            'target_shard_id': target['shard_id'], 'shared_evidence_units': shared_units,
                            'message': 'Independent material group absorbed to meet total dispatch limit; assets and internal groups retained.'})
        tasks.remove(source)
    return diagnostics
