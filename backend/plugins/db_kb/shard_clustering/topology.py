"""Topology-guided local consolidation of the unchanged v1 initial partition.

Inspired by topological construction/local-search DAG partitioning, not a
reproduction of its fixed-k, balanced, acyclic quotient optimization problem.
"""
from collections import Counter, defaultdict
from itertools import combinations
import math

from ..topology_layout import compute_topology_layout
from .deterministic import make_strategy, pair_scores, partition, resolve_parameters as resolve_base

ALGORITHM_ID = 'topology_refinement'
ALGORITHM_VERSION = '1'


def resolve_parameters(parameters=None):
    supplied = dict(parameters or {})
    weight = supplied.pop('topology_weight', 0.18)
    if type(weight) not in (int, float) or not math.isfinite(weight) or not 0 <= weight <= 1:
        raise ValueError('topology_weight must be finite and between zero and one')
    return {**resolve_base(supplied), 'topology_weight': weight}


def topology_partition(signals, parameters):
    groups, decisions, candidates = partition(signals, parameters)
    if parameters['topology_weight'] == 0:
        return groups, decisions, candidates
    scores, _ = pair_scores(signals, parameters)
    lineage = signals['lineage']
    layout = compute_topology_layout(dict.fromkeys(signals['table_ids'], 'unknown'), lineage, [])
    order = {n: i for i, n in enumerate(n for layer in layout.layers for n in layer)}
    out_degree, in_degree = Counter(a for a, b in lineage), Counter(b for a, b in lineage)
    weights = defaultdict(float)
    for a, b in lineage:
        if a != b:
            pair = tuple(sorted((a, b)))
            weights[pair] = max(weights[pair], 1 / math.sqrt(out_degree[a] * in_degree[b]))
    for context in signals['path_contexts']:
        for pair in combinations(context, 2):
            weights[pair] = max(weights[pair], min(0.35, 1 / max(1, len(context) - 1)))
    initial_boundaries, remaining_boundaries, best_remaining = None, 0, None
    while len(groups) > 1:
        owner = {n: i for i, g in enumerate(groups) for n in g}
        cuts, cross, peaks = Counter(), Counter(), defaultdict(float)
        for (a, b), weight in sorted(weights.items()):
            left, right = owner.get(a), owner.get(b)
            if left == right:
                continue
            if left is not None:
                cuts[left] += weight
            if right is not None:
                cuts[right] += weight
            if left is not None and right is not None:
                pair = tuple(sorted((left, right)))
                cross[pair] += weight
                peaks[pair] = max(peaks[pair], weight)
        choices = []
        for (left, right), cut in sorted(cross.items()):
            a, b = groups[left], groups[right]
            affinity = [scores[tuple(sorted((x, y)))] for x in a for y in b]
            base = (1 - parameters['peak_weight']) * sum(affinity) / len(affinity) + parameters['peak_weight'] * max(affinity)
            locality = cut / max(min(cuts[left], cuts[right]), 1e-12)
            bonus = parameters['topology_weight'] * locality * peaks[left, right]
            merged = tuple(sorted(a + b))
            choices.append((-(base + bonus), min(order[n] for n in merged), merged, left, right, base, locality, cut, bonus))
        remaining_boundaries = len(choices)
        if initial_boundaries is None:
            initial_boundaries = remaining_boundaries
        best_remaining = round(-min(choices)[0], 6) if choices else None
        if not choices:
            break
        negative, _, merged, left, right, base, locality, cut, bonus = min(choices)
        if -negative < parameters['merge_floor']:
            break
        decisions.append({'node_ids': list(merged), 'reason': 'Topology-guided local merge reduces a supported processing boundary.',
                          'phase': 'topology_refinement', 'score': round(-negative, 6),
                          'base_affinity': round(base, 6), 'topology_bonus': round(bonus, 6),
                          'boundary_fraction': round(locality, 6), 'removed_cut_weight': round(cut, 6)})
        groups = sorted([g for i, g in enumerate(groups) if i not in {left, right}] + [merged])
    decisions.append({'node_ids': [], 'reason': 'Record topology candidate coverage, including trials with no accepted merge.',
                      'phase': 'topology_summary', 'initial_boundary_pairs': initial_boundaries or 0,
                      'remaining_boundary_pairs': remaining_boundaries, 'best_remaining_score': best_remaining,
                      'lineage_edges': len(lineage), 'unordered_path_contexts': len(signals['path_contexts']),
                      'scope': 'Direct lineage and registered unordered path contexts; no inferred long-range external bridges.'})
    return groups, decisions, candidates


topology_strategy = make_strategy(partitioner=topology_partition, parameter_resolver=resolve_parameters,
    rationale='V1 affinity partition followed by topology-guided local consolidation; no fixed target count.')
