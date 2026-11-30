"""First deterministic dual-view candidate, not a validated optimal partition.

Extension points: signal_builder(projection, parameters),
partitioner(signals, parameters) -> (member_groups, merge_log, candidates),
router(signals, member_groups, parameters) -> document lists.
The outer strategy follows the existing experiment callable contract.
"""
from copy import deepcopy
from itertools import combinations
import math

from ..processing_contracts import stable_id
from .signals import build_signals

ALGORITHM_ID = 'deterministic_dual_view'
ALGORITHM_VERSION = '1'
DEFAULTS = {'fusion': 'coarse_domain', 'merge_floor': 0.30, 'peak_weight': 0.4,
            'sql_weight': 0.60, 'database_weight': 0.18, 'text_weight': 0.14, 'path_weight': 0.08,
            'domain_floor': 0.45, 'domain_blend': 0.25, 'document_floor': 0.20,
            'document_routes': 3, 'max_terms': 192}


def resolve_parameters(parameters=None):
    supplied = parameters or {}
    if set(supplied) - DEFAULTS.keys():
        raise ValueError('Unknown deterministic clustering parameters')
    result = {**DEFAULTS, **supplied}
    if result['fusion'] not in {'direct', 'coarse_domain'}:
        raise ValueError('Unknown fusion policy')
    for key, value in result.items():
        if key == 'fusion':
            continue
        if key in {'max_terms', 'document_routes'}:
            if type(value) is not int or value < 1:
                raise ValueError(f'{key} must be a positive integer')
        elif type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f'{key} must be finite and between zero and one')
    if result['merge_floor'] <= 0:
        raise ValueError('merge_floor must be positive; no forced tail merging')
    return result


def pair_scores(signals, parameters):
    """Shared affinity definition for the reference and topology refinement."""
    targets, pairs = signals['targets'], signals['pairs']
    business = {pair: (parameters['database_weight'] * v['D'] + parameters['text_weight'] * v['T']
                       + parameters['path_weight'] * v['P']) for pair, v in pairs.items()}
    # Each strong local business neighbourhood is an overlapping, provisional
    # candidate. It is not a named Domain or a mandatory parent of a Shard.
    candidates = set()
    if parameters['fusion'] == 'coarse_domain':
        business_scale = sum(parameters[k] for k in ('database_weight', 'text_weight', 'path_weight'))
        for a in targets:
            group = tuple(sorted({a} | {b for b in targets if b != a and business.get(tuple(sorted((a, b))), 0)
                                       >= parameters['domain_floor'] * max(business_scale, 1e-9)}))
            if len(group) > 1:
                candidates.add(group)
    domain_affinity = {}
    for group in sorted(candidates):
        weight = min(1.0, 4 / (len(group) - 1))
        for pair in combinations(group, 2):
            domain_affinity[pair] = max(domain_affinity.get(pair, 0), weight)
    scores = {}
    for pair, values in pairs.items():
        semantic = business[pair]
        if parameters['fusion'] == 'coarse_domain':
            # Domain membership only reinforces existing business support.
            semantic *= 1 - parameters['domain_blend'] + parameters['domain_blend'] * domain_affinity.get(pair, 0)
        scores[pair] = parameters['sql_weight'] * values['S'] + semantic
    return scores, sorted(candidates)


def partition(signals, parameters):
    """Average/peak affinity agglomeration with a stopping floor, no target count."""
    targets, pairs = signals['targets'], signals['pairs']
    scores, candidates = pair_scores(signals, parameters)
    groups = {i: (t,) for i, t in enumerate(targets)}
    links = {(i, j): (scores[a, b], scores[a, b])
             for i, a in enumerate(targets) for j, b in enumerate(targets) if i < j}
    decisions, next_id = [], len(groups)
    while links:
        def ranking(item):
            (a, b), (total, peak) = item
            average = total / (len(groups[a]) * len(groups[b]))
            score = (1 - parameters['peak_weight']) * average + parameters['peak_weight'] * peak
            return (-score, tuple(sorted(groups[a] + groups[b])))
        (a, b), (total, peak) = min(links.items(), key=ranking)
        average = total / (len(groups[a]) * len(groups[b]))
        score = (1 - parameters['peak_weight']) * average + parameters['peak_weight'] * peak
        if score < parameters['merge_floor']:
            break
        merged = tuple(sorted(groups[a] + groups[b]))
        strongest = max((tuple(sorted((x, y))) for x in groups[a] for y in groups[b]),
                        key=lambda pair: (scores[pair], pair))
        decisions.append({'node_ids': list(merged), 'reason': 'Merge exceeds configured affinity floor.',
                          'score': round(score, 6), 'average': round(average, 6), 'peak': round(peak, 6),
                          'strongest_pair': list(strongest), 'signals': pairs[strongest]})
        for other in sorted(set(groups) - {a, b}):
            left = links[tuple(sorted((a, other)))]
            right = links[tuple(sorted((b, other)))]
            links[other, next_id] = (left[0] + right[0], max(left[1], right[1]))
        links = {key: value for key, value in links.items() if a not in key and b not in key}
        del groups[a], groups[b]
        groups[next_id] = merged
        next_id += 1
    return sorted(groups.values()), decisions, sorted(candidates)


def route_documents(signals, groups, parameters):
    routes = [[] for _ in groups]
    for doc, links in sorted(signals['document_links'].items()):
        explicit = signals['explicit_mentions'][doc]
        hard = [i for i, group in enumerate(groups) if explicit.intersection(group)]
        candidates = sorted(((max((links.get(t, 0) for t in group), default=0), i)
                             for i, group in enumerate(groups)), key=lambda x: (-x[0], x[1]))
        # Keep every exact mention. Soft routes are capped, with no forced route.
        chosen = hard or [i for score, i in candidates[:parameters['document_routes']]
                          if score >= parameters['document_floor'] and score >= candidates[0][0] * 0.85]
        for i in chosen:
            routes[i].append(doc)
    return routes


def make_strategy(*, signal_builder=build_signals, partitioner=partition, router=route_documents,
                  parameter_resolver=resolve_parameters, rationale=None):
    def strategy(projection, *, parameters, rng, features):
        if features.get('status') != 'disabled':
            raise ValueError('Version 1 is deterministic only; embeddings need a separate strategy')
        parameters = parameter_resolver(parameters)
        signals = signal_builder(deepcopy(projection), parameters)
        groups, decisions, candidates = partitioner(signals, parameters)
        routes = router(signals, groups, parameters)
        clusters = []
        for group, documents in zip(groups, routes, strict=True):
            members = set(group)
            clusters.append({'cluster_id': stable_id('cluster', sorted(group)), 'member_ids': list(group),
                             'family_ids': sorted(f for f, targets in signals['family_targets'].items() if members & targets),
                             'document_ids': documents,
                             'document_scores': {d: round(max(signals['document_links'][d].get(t, 0) for t in group), 6) for d in documents},
                             'rationale': rationale or 'SQL-led deterministic affinity; business support and a stopping floor; no task budget split.'})
        return {'clusters': clusters, 'decisions': decisions,
                'domain_candidates': [{'candidate_id': stable_id('coarse', group), 'node_ids': list(group)} for group in candidates],
                'notes': ['Experimental deterministic v1; lexical proxies, no quality score or formal Domains.',
                          'Unmatched documents remain visible for standalone processing.']}
    return strategy


deterministic_strategy = make_strategy()
