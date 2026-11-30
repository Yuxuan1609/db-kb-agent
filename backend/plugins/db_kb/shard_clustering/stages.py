"""Horizontal cuts through a pipeline. Parallel siblings and cycles are indivisible."""
from collections import defaultdict, deque
import re

from ..topology_layout import _strong_components


def sibling_pairs(projection, forward, active_families=None):
    """Corroborate repeated name variants using homologous flow or a shared job.

    Some procedural tracks expose family read/write roles but hide their individual
    edges. Only bind such sisters when their main counterparts have a direct edge.
    """
    names = {r['value'].casefold(): r['object_id'] for r in projection['rows']
             if r['channel'] == 'D' and isinstance(r['value'], str)
             and re.fullmatch(r'[\w]+\.[\w]+', r['value'])}
    by_modifier = defaultdict(dict)
    for full, node in names.items():
        schema, _, name = full.rpartition('.')
        tokens = name.split('_')
        for i in range(len(tokens)):
            base = names.get(schema + '.' + '_'.join(tokens[:i] + tokens[i+1:]))
            if base is not None and base != node:
                by_modifier[tokens[i]][base] = node
    pairs = set()
    for cohort in by_modifier.values():
        for u, sibling in cohort.items():
            for v in forward.get(u, ()):
                other = cohort.get(v)
                if other is None or sibling in forward.get(u, ()) or other in forward.get(v, ()):
                    continue
                shared_job = active_families and active_families.get(sibling, set()) & active_families.get(other, set())
                if other in forward.get(sibling, ()) or shared_job:
                    pairs.update(((u, sibling), (v, other)))
    return sorted(pairs)


def bind_groups(groups, pairs):
    groups = [set(g) for g in groups]
    for a, b in pairs:
        left = next((g for g in groups if a in g), None)
        right = next((g for g in groups if b in g), None)
        if left is not None and right is not None and left is not right:
            groups.remove(right)
            left.update(right)
    return sorted(tuple(sorted(g)) for g in groups)


def horizontal_stages(group, forward, pairs, parameters):
    limit, minimum = parameters['max_shard_active_tables'], parameters['min_stage_split_tables']
    members = set(group)
    if len(group) <= limit:
        return [group], []
    edges = {u: forward.get(u, set()) & members for u in members}
    graph = {u: set(vs) for u, vs in edges.items()}
    for a, b in pairs:
        if a in members and b in members:
            graph[a].add(b)
            graph[b].add(a)
    reverse = {u: set() for u in members}
    for u, targets in graph.items():
        for v in targets:
            reverse[v].add(u)
    components = _strong_components(members, graph, reverse)
    owner = {node: i for i, comp in enumerate(components) for node in comp}
    children = {i: set() for i in range(len(components))}
    for u, targets in edges.items():
        children[owner[u]].update(owner[v] for v in targets if owner[u] != owner[v])
    indegree = [0] * len(components)
    rank = [0] * len(components)
    for targets in children.values():
        for child in targets:
            indegree[child] += 1
    queue = deque(i for i, count in enumerate(indegree) if not count)
    while queue:
        parent = queue.popleft()
        for child in children[parent]:
            rank[child] = max(rank[child], rank[parent] + 1)
            indegree[child] -= 1
            if not indegree[child]:
                queue.append(child)
    if max(rank, default=0) < 2:
        return [group], []
    levels = defaultdict(set)
    for i, comp in enumerate(components):
        levels[rank[i]].update(comp)
    pending, groups, decisions = [sorted(levels)], [], []
    while pending:
        span = pending.pop()
        nodes = set.union(*(levels[k] for k in span))
        cuts = []
        if len(nodes) > limit:
            left = set()
            for idx, k in enumerate(span[:-1], 1):
                left.update(levels[k])
                right = nodes - left
                boundary = sum(bool(edges[n] & right) for n in left)
                if boundary and min(len(left), len(right)) >= minimum:
                    cuts.append((max(0, len(left)-limit, len(right)-limit), boundary,
                                 abs(len(left)-len(right)), idx))
        if not cuts:
            groups.append(tuple(sorted(nodes)))
            continue
        _, width, _, idx = min(cuts)
        pending.extend((span[:idx], span[idx:]))
        decisions.append({'phase': 'dag_stage_bottleneck_split', 'node_ids': sorted(nodes),
                          'interface_count': width, 'reason': 'Forward stage handoff; retain SCCs and parallel tracks.'})
    return sorted(groups), decisions
