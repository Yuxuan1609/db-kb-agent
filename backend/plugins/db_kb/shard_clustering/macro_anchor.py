"""Relation anchors on first-class macro nodes, with evidence-cost stage cuts.

No source names, historical memberships, manual reference labels or pipeline
internals enter this strategy. An indivisible expensive pipeline remains visible
as such; capacity is not solved by inventing internal shards.
"""
from collections import defaultdict, deque
from copy import deepcopy
import math

from ..processing_contracts import stable_id
from ..topology_layout import _strong_components
from . import anchor_relation_profile as anchor
from .deterministic import route_documents
from .signals import build_signals
from .stages import sibling_pairs

ALGORITHM_ID = 'macro_anchor_cost'
ALGORITHM_VERSION = '1'
EXTRA = {'macro_char_comfort': 200000, 'minimum_cost_reduction': .20, 'max_cut_edge_fraction': .20}


def projected_costs(projection):
    from ..shard_reads import merge_ranges
    ranges=defaultdict(lambda:defaultdict(list));fallback=defaultdict(int);kinds={}
    for row in projection['rows']:
        value=row['value'];oid=row['object_id']
        if row['channel']=='S' and isinstance(value,dict) and 'node_kind' in value:
            kinds[oid]=value['node_kind'];cost=value['work_cost']
            if 'range_tokens' in cost:
                for version,lo,hi in cost['range_tokens']:ranges[oid][version].append([lo,hi])
            else:fallback[oid]=max(fallback[oid],cost.get('required_range_chars',0))
    return kinds,{oid:max(fallback[oid],sum(hi-lo for spans in ranges[oid].values() for lo,hi in merge_ranges(spans))) for oid in kinds}


def resolve_parameters(parameters=None):
    p = dict(parameters or {})
    hard_limit = p.pop("hard_char_limit", None)
    extra = {k: p.pop(k, v) for k, v in EXTRA.items()}
    if hard_limit is not None:
        if type(hard_limit) is not int or hard_limit < 1:
            raise ValueError("hard_char_limit must be a positive integer")
        extra["hard_char_limit"] = hard_limit
    if type(extra['macro_char_comfort']) is not int or extra['macro_char_comfort'] < 1:
        raise ValueError('macro_char_comfort must be a positive integer')
    for key in ('minimum_cost_reduction', 'max_cut_edge_fraction'):
        if type(extra[key]) not in (int, float) or not math.isfinite(extra[key]) or not 0 < extra[key] <= 1:
            raise ValueError(f'{key} must be in (0,1]')
    return {**anchor.resolve_parameters(p), **extra}


def cost_stages(group, forward, costs, pairs, parameters):
    """Cut only forward SCC boundaries with a material max-load reduction.

The threshold triggers consideration, not forced division. Parallel one-hop
outputs, SCCs and corroborated sibling tracks cannot be separated by this pass.
    """
    members = set(group)
    edges = {n: forward.get(n, set()) & members for n in members}
    graph = {n: set(v) for n, v in edges.items()}
    for a, b in pairs:
        if a in members and b in members:
            graph[a].add(b); graph[b].add(a)
    reverse = {n: set() for n in members}
    for a, bs in graph.items():
        for b in bs:
            reverse[b].add(a)
    components = _strong_components(members, graph, reverse)
    component = {n: i for i, ns in enumerate(components) for n in ns}
    children = {i: set() for i in range(len(components))}
    for a, bs in graph.items():
        children[component[a]].update(component[b] for b in bs if component[b] != component[a])
    rank = [0] * len(components); indegree = [0] * len(components)
    for bs in children.values():
        for b in bs:
            indegree[b] += 1
    queue = deque(sorted(i for i, degree in enumerate(indegree) if not degree))
    while queue:
        a = queue.popleft()
        for b in sorted(children[a]):
            rank[b] = max(rank[b], rank[a] + 1); indegree[b] -= 1
            if not indegree[b]:
                queue.append(b)
    levels = defaultdict(set)
    for i, ns in enumerate(components):
        levels[rank[i]].update(ns)
    if max(rank, default=0) < 2:
        return [sorted(members)], []
    pending, groups, decisions = [sorted(levels)], [], []
    while pending:
        span = pending.pop(); nodes = set().union(*(levels[i] for i in span))
        weight = sum(costs.get(n, 0) for n in nodes)
        total_edges = sum(len(edges[n] & nodes) for n in nodes)
        candidates, left = [], set()
        if weight > parameters['macro_char_comfort']:
            for i, level in enumerate(span[:-1], 1):
                left.update(levels[level]); right = nodes - left
                cut = sum(len(edges[n] & right) for n in left)
                peak = max(sum(costs.get(n, 0) for n in left), sum(costs.get(n, 0) for n in right))
                if (cut and min(len(left), len(right)) >= 2
                        and cut / max(1, total_edges) <= parameters['max_cut_edge_fraction']
                        and 1 - peak / weight >= parameters['minimum_cost_reduction']):
                    candidates.append((cut, peak, i))
        if not candidates:
            groups.append(sorted(nodes)); continue
        cut, peak, index = min(candidates)
        pending.extend((span[:index], span[index:]))
        decisions.append({'phase': 'macro_cost_stage_cut', 'node_ids': sorted(nodes),
                          'macro_cut_edges': cut, 'cost_upper_bound_before': weight,
                          'cost_upper_bound_after': peak,
                          'reason': 'Atomic macro nodes; forward SCC cut with reduced peak source ranges.'})
    return sorted(groups), decisions


def bounded_groups(groups, forward, costs, limit):
    """Keep an atomic node intact. Prefer adjacent members within each load-bounded bin."""
    result, decisions = [], []
    for group in groups:
        ordered = sorted(group, key=lambda n: (-costs.get(n, 0), n))
        total = sum(costs.get(n, 0) for n in group)
        if total <= limit or len(group) == 1:
            result.append(sorted(group))
            continue
        bins, loads = [], []
        for node in ordered:
            cost = costs.get(node, 0)
            choices = []
            for i, members in enumerate(bins):
                if loads[i] + cost <= limit:
                    adjacent = sum(n in forward.get(node, ()) or node in forward.get(n, ()) for n in members)
                    choices.append((-adjacent, -loads[i], i))
            if choices:
                i = min(choices)[-1]
                bins[i].append(node)
                loads[i] += cost
            else:
                bins.append([node])
                loads.append(cost)
        result.extend(sorted(members) for members in bins)
        decisions.append({"phase": "context_capacity_split", "node_ids": sorted(group),
                          "estimated_chars": total, "limit": limit, "result_group_count": len(bins),
                          "reason": "Group exceeds the material budget; partition atomic members by cost and adjacency."})
    return result, decisions


def macro_anchor_strategy(projection, *, parameters=None, rng=None, features=None):
    resolved = resolve_parameters(parameters)
    kinds,costs=projected_costs(projection)
    if not resolved.get('hard_char_limit') and (not kinds or not any(k == 'temp_pipeline' for k in kinds.values())):
        raise ValueError('macro_anchor_cost requires a frozen macro graph projection')
    if features and 'fixed_core_groups' in features:
        raise ValueError('Macro candidates must recluster; frozen groups are a separate control')
    base_params = {k: v for k, v in resolved.items() if k not in EXTRA and k != "hard_char_limit"}
    out = anchor.anchor_relation_strategy(projection, parameters=base_params, rng=rng, features=features)
    signals = build_signals(projection, base_params)
    struct = anchor._extract_structural_graph(projection, signals, base_params)
    pairs = sibling_pairs(projection, struct['core_forward'])
    groups, decisions = [], []
    for cluster in out['clusters']:
        split, why = cost_stages(cluster['member_ids'], struct['core_forward'], costs, pairs, resolved)
        groups.extend(split); decisions.extend(why)
    if resolved.get("hard_char_limit"):
        groups, fallback = bounded_groups(groups, struct["core_forward"], costs, resolved["hard_char_limit"])
        decisions.extend(fallback)
    routes = route_documents(signals, groups, base_params)
    out['clusters'] = [{'cluster_id': stable_id('cluster', sorted(group)), 'member_ids': sorted(group),
        'family_ids': anchor._route_families_for_group(tuple(group), signals, struct, base_params),
        'document_ids': docs, 'rationale': 'Fresh macro relation anchors with atomic, cost-aware forward stages.'}
        for group, docs in zip(groups, routes, strict=True)]
    out['decisions'].extend(decisions)
    out['notes'] = ['Macro graph targets include physical cores and atomic pipelines.',
                    'Costs are an upper bound for partition search; delivery reports version/range unions.',
                    'No 19-cluster constraint; original anchor_v2 partition is a historical control.']
    return out


def macro_workload_strategy(projection, *, parameters=None, rng=None, features=None):
    """Split expensive *atomic* workflows sharing physical interfaces.

    Macro SCCs may aggregate recurring read/write versions. They are useful graph
    diagnostics, but not an absolute prohibition on separating independently
    writable pipeline assets. We preserve each pipeline and every physical asset
    owner, and leave cross-task interfaces explicit. No internal lineage is added.
    """
    resolved=resolve_parameters(parameters)
    base=macro_anchor_strategy(projection,parameters=parameters,rng=rng,features=features)
    kinds,costs=projected_costs(projection)
    pipes={n:costs[n] for n,kind in kinds.items() if kind=='temp_pipeline'}
    forward=defaultdict(set);reverse=defaultdict(set)
    for row in projection['rows']:
        value=row['value'];nid=row['object_id']
        if row['channel']!='S' or not isinstance(value,dict):continue
        if value.get('relation')=='lineage':
            for target in value['object_ids']:
                forward[nid].add(target);reverse[target].add(nid)
    groups=[]
    for cluster in base['clusters']:
        members=set(cluster['member_ids']);atomic=members&pipes.keys()
        cost=sum(pipes[n] for n in atomic)
        if len(atomic)<2 or cost<=2*resolved['macro_char_comfort']:
            groups.append(sorted(members));continue
        # Start with the heavy atomic units. Small adjacent workflows can share
        # a bin when doing so does not exceed the explicit work comfort bound.
        bins=[]
        for pid in sorted(atomic,key=lambda n:(-pipes[n],n)):
            eligible=[]
            neighbors=forward[pid]|reverse[pid]
            for i,group in enumerate(bins):
                combined=sum(pipes[n] for n in group)+pipes[pid]
                shared=len(neighbors&set().union(*(forward[n]|reverse[n] for n in group)))
                if combined<=resolved['macro_char_comfort'] and shared:
                    eligible.append((-shared,combined,tuple(group),i))
            if eligible:bins[min(eligible)[-1]].append(pid)
            else:bins.append([pid])
        if len(bins)==1:
            groups.append(sorted(members));continue
        for nid in sorted(members-atomic):
            ranks=[]
            for i,group in enumerate(bins):
                producers=len(reverse[nid]&set(group));consumers=len(forward[nid]&set(group))
                ranks.append((-producers,-consumers,sum(costs.get(n,0) for n in group),tuple(group),i))
            bins[min(ranks)[-1]].append(nid)
        groups.extend(sorted(g) for g in bins)
        base['decisions'].append({'phase':'atomic_pipeline_work_partition','node_ids':sorted(members),
            'input_macro_scc_may_span_tasks':True,'result_group_count':len(bins),
            'cost_upper_bound_before':cost,'cost_upper_bound_after':max(sum(pipes.get(n,0) for n in g) for g in bins),
            'reason':'Separate expensive atomic workflows; physical interfaces retain unique writers and explicit cross-task references.'})
    p={k:v for k,v in resolved.items() if k not in EXTRA and k != "hard_char_limit"}
    signals=build_signals(projection,p);struct=anchor._extract_structural_graph(projection,signals,p)
    routes=route_documents(signals,groups,p)
    base['clusters']=[{'cluster_id':stable_id('cluster',sorted(group)),'member_ids':sorted(group),
        'family_ids':anchor._route_families_for_group(tuple(group),signals,struct,p),'document_ids':docs,
        'rationale':'Fresh macro anchors with atomic workflow capacity and unique physical interface owners.'}
        for group,docs in zip(groups,routes,strict=True)]
    base['notes'].append('Recurring macro SCCs are not forcibly kept in one processing task; exact trace remains version-aware.')
    return base
