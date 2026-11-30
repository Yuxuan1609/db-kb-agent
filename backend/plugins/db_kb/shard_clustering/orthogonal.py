"""Two experimental controls with different membership decisions and common output contracts."""
from collections import defaultdict, deque
from itertools import combinations

from .anchor_relation_profile import _run_candidate
from .stages import bind_groups


def _flow_edges(struct):
    hubs = struct['hub_support_nodes']
    return [(u, v) for u in struct['active_targets'] for v in struct['core_forward'][u]
            if v in struct['active_targets'] and ((u in hubs) == (v in hubs))]


def _basins(struct, signals, parameters):
    # Seed each terminal flow, then assign upstream nodes to the nearest
    # reachable sink. Stable seed identity breaks ties at real branch points.
    nodes = set(struct['active_targets'])
    forward, reverse = defaultdict(set), defaultdict(set)
    for u, v in _flow_edges(struct):
        forward[u].add(v)
        reverse[v].add(u)
    terminals = sorted(n for n in nodes if not forward[n])
    batches = defaultdict(list)
    for n in terminals:
        writers = tuple(sorted(struct['transform_written_by_fams'][n]))
        parents = tuple(sorted(struct['all_upstreams'][n]))
        batches[(writers, parents) if writers and parents else (n,)].append(n)
    groups = {min(batch): set(batch) for batch in batches.values()}
    visited = set(terminals)
    queue = deque(sorted((seed, n) for seed, batch in groups.items() for n in batch))
    while queue:
        seed, node = queue.popleft()
        for parent in sorted(reverse[node] - visited):
            visited.add(parent)
            groups[seed].add(parent)
            queue.append((seed, parent))
    remaining = nodes - visited
    cycles = bind_groups([(n,) for n in sorted(remaining)],
                         [(u, v) for u, v in _flow_edges(struct) if u in remaining and v in remaining])
    return sorted([tuple(sorted(g)) for g in groups.values()] + cycles), []


def _domain_first(struct, signals, parameters):
    nodes = sorted(struct['active_targets'])
    weights = {channel: parameters[name] for channel, name in
               [('D', 'database_weight'), ('T', 'text_weight'), ('P', 'path_weight')]}
    links = []
    for a, b in combinations(nodes, 2):
        if (a in struct['hub_support_nodes']) != (b in struct['hub_support_nodes']):
            continue
        values = signals['pairs'][a, b]
        similarity = sum(w * values[c] for c, w in weights.items()) / (sum(weights.values()) or 1)
        if similarity >= parameters['domain_floor']:
            links.append((a, b))
    domains = bind_groups([(n,) for n in nodes], links)
    edges = _flow_edges(struct)
    groups = []
    for domain in domains:
        members = set(domain)
        internal = [(a, b) for a, b in edges if a in members and b in members]
        for f in struct['transform_fams']:
            siblings = sorted(members & struct['writes_by_fam'][f])
            internal.extend(zip(siblings, siblings[1:]))
        groups.extend(bind_groups([(n,) for n in domain], internal))
    return sorted(groups), domains


def anchor_basin_strategy(projection, *, parameters=None, rng=None, features=None):
    return _run_candidate(projection, parameters, features, _basins, 'anchor_basin')


def domain_first_strategy(projection, *, parameters=None, rng=None, features=None):
    return _run_candidate(projection, parameters, features, _domain_first, 'domain_first')
