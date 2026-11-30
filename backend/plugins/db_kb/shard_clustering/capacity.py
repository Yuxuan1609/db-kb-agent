"""Common forced convergence policy, separate from natural clustering decisions."""
from copy import deepcopy
from itertools import combinations

from ..processing_contracts import stable_id
from .signals import build_signals
from .deterministic import pair_scores, resolve_parameters


def limit_clusters(result, projection, limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('Cluster limit must be a positive integer')
    result = deepcopy(result)
    if len(result['clusters']) <= limit:
        return result
    parameters = resolve_parameters()
    scores, _ = pair_scores(build_signals(projection, parameters), parameters)
    groups = result['clusters']
    while len(groups) > limit:
        choices = []
        for i, j in combinations(range(len(groups)), 2):
            a, b = groups[i], groups[j]
            values = [scores[tuple(sorted((x, y)))] for x in a['member_ids'] for y in b['member_ids']]
            score = 0.6 * sum(values) / len(values) + 0.4 * max(values)
            merged = sorted(a['member_ids'] + b['member_ids'])
            choices.append((-score, merged, i, j))
        negative, members, i, j = min(choices)
        a, b = groups[i], groups[j]
        merged = {'cluster_id': stable_id('cluster', members), 'member_ids': members,
                  'rationale': 'Forced execution-count convergence; preserve source subgroups in decisions.'}
        for key in ('family_ids', 'document_ids', 'evidence_unit_ids'):
            merged[key] = sorted(set(a.get(key, [])) | set(b.get(key, [])))
        merged['document_scores'] = {d: max(a.get('document_scores', {}).get(d, 0), b.get('document_scores', {}).get(d, 0))
                                     for d in merged['document_ids']}
        result['decisions'].append({'node_ids': members, 'reason': 'Forced convergence to the configured maximum; not a natural similarity merge.',
                                   'phase': 'execution_cap', 'limit': limit, 'affinity': round(-negative, 6),
                                   'previous_cluster_ids': [a['cluster_id'], b['cluster_id']],
                                   'previous_sizes': [len(a['member_ids']), len(b['member_ids'])]})
        groups = [g for k, g in enumerate(groups) if k not in {i, j}] + [merged]
    result['clusters'] = sorted(groups, key=lambda c: c['cluster_id'])
    return result
