"""Deterministic, view-local graph layout; never changes asset records.

Only lineage SCCs constrain horizontal ranks. Association groups and WCCs
provide presentation preferences after the directed ranks have been fixed.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from heapq import heapify, heappop, heappush
from typing import Iterable, Mapping


_STAGE_ORDER = {
    "upstream": 0, "reference": 1, "intermediate": 2, "unknown": 2, "result": 3,
}


@dataclass
class TopologyLayout:
    layers: list[list[str]]
    stages: dict[str, str]
    nodes: dict[str, dict]
    analysis: dict[str, dict] = field(default_factory=dict)


class _DisjointSet:
    def __init__(self, nodes: Iterable[str]):
        self.parent = {n: n for n in nodes}
        self.size = dict.fromkeys(self.parent, 1)

    def find(self, node: str) -> str:
        while node != self.parent[node]:
            self.parent[node] = self.parent[self.parent[node]]
            node = self.parent[node]
        return node

    def union(self, a: str, b: str) -> None:
        a, b = self.find(a), self.find(b)
        if a == b:
            return
        if (self.size[a], a) < (self.size[b], b):
            a, b = b, a
        self.parent[b] = a
        self.size[a] += self.size[b]

    def components(self, nodes: Iterable[str]) -> list[tuple[str, ...]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for node in sorted(nodes):
            groups[self.find(node)].append(node)
        return sorted(tuple(members) for members in groups.values())


def _strong_components(
    participants: set[str], forward: Mapping[str, set[str]], reverse: Mapping[str, set[str]],
) -> list[tuple[str, ...]]:
    """Iterative Kosaraju: no process-wide recursion setting, even on long chains."""
    seen: set[str] = set()
    finished: list[str] = []
    for start in sorted(participants):
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(sorted(forward[start])))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                finished.append(node)
                stack.pop()
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(sorted(forward[child]))))
    seen.clear()
    groups = []
    for start in reversed(finished):
        if start in seen:
            continue
        seen.add(start)
        pending = [start]
        members = []
        while pending:
            node = pending.pop()
            members.append(node)
            for other in sorted(reverse[node], reverse=True):
                if other not in seen:
                    seen.add(other)
                    pending.append(other)
        groups.append(tuple(sorted(members)))
    return sorted(groups)


def _fallback_rank(stage: str, height: int) -> int:
    if stage in ("upstream", "reference"):
        return 0
    if stage == "result":
        return height if height > 0 else 2
    return height // 2 if height > 0 else 1


def compute_topology_layout(
    declared_stages: Mapping[str, str],
    lineage_edges: Iterable[tuple[str, str]],
    association_edges: Iterable[Iterable[str]],
) -> TopologyLayout:
    """Lay out an already validated and domain-filtered view.

    Public degrees count non-self lineage records. Algorithms use unique
    neighbors. ``layout_source=None`` leaves isolated-node basis resolution to
    the asset model; all other decisions are independent of asset enrichment.
    """
    node_ids = sorted(declared_stages)
    forward = {n: set() for n in node_ids}
    reverse = {n: set() for n in node_ids}
    in_degree = dict.fromkeys(node_ids, 0)
    out_degree = dict.fromkeys(node_ids, 0)
    participants: set[str] = set()
    self_loops: set[str] = set()
    connected: set[str] = set()
    wcc = _DisjointSet(node_ids)
    for a, b in lineage_edges:
        participants.update((a, b))
        connected.update((a, b))
        wcc.union(a, b)
        if a == b:
            self_loops.add(a)
        else:
            forward[a].add(b)
            reverse[b].add(a)
            out_degree[a] += 1
            in_degree[b] += 1

    associations = sorted({tuple(sorted(set(edge))) for edge in association_edges})
    association_nodes: set[str] = set()
    for endpoints in associations:
        connected.update(endpoints)
        association_nodes.update(set(endpoints) - participants)
        for other in endpoints[1:]:
            wcc.union(endpoints[0], other)

    members: dict[str, tuple[str, ...]] = {}
    group_of: dict[str, str] = {}
    kinds: dict[str, str] = {}
    cyclic: set[str] = set()
    for component in _strong_components(participants, forward, reverse):
        group = "scc:" + component[0]
        members[group] = component
        kinds[group] = "lineage_scc"
        group_of.update((n, group) for n in component)
        if len(component) > 1 or component[0] in self_loops:
            cyclic.update(component)

    successors = {g: set() for g in members}
    predecessors = {g: set() for g in members}
    for a in sorted(participants):
        for b in forward[a]:
            left, right = group_of[a], group_of[b]
            if left != right:
                successors[left].add(right)
                predecessors[right].add(left)
    remaining = {g: len(pred) for g, pred in predecessors.items()}
    ready = [g for g in members if not remaining[g]]
    heapify(ready)
    fwd = dict.fromkeys(members, 0)
    visited = 0
    while ready:
        group = heappop(ready)
        visited += 1
        for following in sorted(successors[group]):
            fwd[following] = max(fwd[following], fwd[group] + 1)
            remaining[following] -= 1
            if not remaining[following]:
                heappush(ready, following)
    if visited != len(members):
        raise RuntimeError("SCC condensation unexpectedly contains a directed cycle")
    ranks = dict(fwd)
    for group in fwd:
        if not predecessors[group] and successors[group]:
            ranks[group] = min(fwd[v] - 1 for v in successors[group])
    height = max(ranks.values(), default=0)

    assoc_sets = _DisjointSet(association_nodes)
    for endpoints in associations:
        pure = [n for n in endpoints if n in association_nodes]
        for other in pure[1:]:
            assoc_sets.union(pure[0], other)
    for component in assoc_sets.components(association_nodes):
        group = "assoc:" + component[0]
        members[group] = component
        kinds[group] = "association"
        group_of.update((n, group) for n in component)
    anchors: dict[str, set[str]] = defaultdict(set)
    for endpoints in associations:
        pure = [n for n in endpoints if n in association_nodes]
        if pure:
            anchors[group_of[pure[0]]].update(
                group_of[n] for n in endpoints if n in participants
            )
    chosen: dict[str, str] = {}
    reasons: dict[str, str] = {}
    for group in sorted(members):
        if kinds[group] != "association":
            continue
        candidates = sorted(anchors[group], key=lambda g: (ranks[g], g))
        if candidates:
            median_rank = ranks[candidates[(len(candidates) - 1) // 2]]
            anchor = next(g for g in candidates if ranks[g] == median_rank)
            chosen[group] = anchor
            offset = int(all(declared_stages[n] in ("upstream", "reference") for n in members[group]))
            ranks[group] = max(0, ranks[anchor] - offset)
            reasons[group] = (
                f"关联组从 {len(candidates)} 个候选血缘 SCC 中按层号下中位数及 ID 选择 "
                f"{anchor}（原始层 {ranks[anchor]}），前移偏好 {offset} 层；不产生血缘约束"
            )
        else:
            preferred = sorted(_fallback_rank(declared_stages[n], height) for n in members[group])
            ranks[group] = preferred[(len(preferred) - 1) // 2]
            reasons[group] = "无血缘锚点，按组内声明阶段的兜底层下中位数归置，保留各成员阶段"
    for node in node_ids:
        if node not in connected:
            group = "isolated:" + node
            members[group] = (node,)
            kinds[group] = "isolated"
            group_of[node] = group
            ranks[group] = _fallback_rank(declared_stages[node], height)

    stages = dict(declared_stages)
    for node in participants:
        if stages[node] == "unknown":
            if node in cyclic:
                stages[node] = "intermediate"
            elif not in_degree[node] and out_degree[node]:
                stages[node] = "upstream"
            elif in_degree[node] and not out_degree[node]:
                stages[node] = "result"
            else:
                stages[node] = "intermediate"
    for group, nodes in list(members.items()):
        if kinds[group] == "lineage_scc":
            def internal_key(n: str) -> tuple:
                local_net = sum(group_of[v] == group for v in forward[n]) - sum(
                    group_of[v] == group for v in reverse[n]
                )
                return (_STAGE_ORDER[declared_stages[n]], -local_net,
                        -(len(forward[n]) - len(reverse[n])), n)
            members[group] = tuple(sorted(nodes, key=internal_key))
        else:
            members[group] = tuple(sorted(nodes, key=lambda n: (_STAGE_ORDER[declared_stages[n]], n)))

    components = sorted(wcc.components(connected), key=lambda c: (-len(c), c[0]))
    component_rank = {n: i for i, comp in enumerate(components) for n in comp}
    component_rank.update((n, len(components)) for n in node_ids if n not in connected)
    rank_map = {rank: i for i, rank in enumerate(sorted(set(ranks.values())))}
    layers: list[list[str]] = [[] for _ in rank_map]
    block_of = {g: chosen[g] if g in chosen and ranks[g] == ranks[chosen[g]] else g for g in members}
    block_groups: dict[str, list[str]] = defaultdict(list)
    for group, block in block_of.items():
        block_groups[block].append(group)
    blocks: dict[str, tuple[str, ...]] = {}
    for block, groups in block_groups.items():
        before = sorted(
            (g for g in groups if g != block and all(declared_stages[n] in ("upstream", "reference") for n in members[g])),
            key=lambda g: min(members[g]),
        )
        before_set = set(before)
        after = sorted((g for g in groups if g != block and g not in before_set), key=lambda g: min(members[g]))
        blocks[block] = tuple(n for g in [*before, block, *after] for n in members[g])
    incoming: dict[str, set[str]] = defaultdict(set)
    for node in sorted(participants):
        a = block_of[group_of[node]]
        for following in forward[node]:
            b = block_of[group_of[following]]
            if a != b:
                incoming[b].add(a)
    buckets: dict[tuple[int, int], list[str]] = defaultdict(list)
    for block, nodes in blocks.items():
        buckets[(rank_map[ranks[block]], component_rank[nodes[0]])].append(block)
    centers: dict[str, Fraction] = {}
    for (layer, _component), bucket in sorted(buckets.items()):
        def initial_key(b: str) -> tuple:
            return (min(_STAGE_ORDER[stages[n]] for n in blocks[b]), min(blocks[b]))
        bucket.sort(key=initial_key)
        count = sum(len(blocks[b]) for b in bucket)
        start = 0
        barycenters = {}
        for block in bucket:
            initial_center = Fraction(2 * start + len(blocks[block]), 2 * count)
            parents = incoming[block]
            barycenters[block] = (
                sum((centers[p] for p in sorted(parents)), Fraction()) / len(parents)
                if parents else initial_center
            )
            start += len(blocks[block])
        bucket.sort(key=lambda b: (barycenters[b], *initial_key(b)))
        start = 0
        for block in bucket:
            centers[block] = Fraction(2 * start + len(blocks[block]), 2 * count)
            layers[layer].extend(blocks[block])
            start += len(blocks[block])

    output = {}
    for node in node_ids:
        group = group_of[node]
        kind = kinds[group]
        reason = reasons.get(group, "阶段兜底归置")
        source = None
        label = ""
        if kind == "lineage_scc":
            if node in cyclic:
                source, label = "supernode_scc", "环内同层（SCC）"
                reason = f"血缘强连通分量 {group} 共 {len(members[group])} 个节点，同列展示并保留环边"
                if node in self_loops:
                    reason += "；含自环，自环不计入公开入度/出度"
            else:
                source, label = "graph_sort", "血缘图拓扑排序"
                reason = f"由凝聚 DAG 定层（非自环血缘入度 {in_degree[node]} → 出度 {out_degree[node]}）"
            if ranks[group] != fwd[group]:
                reason += f"；源超节点由原始层 {fwd[group]} 右移至 {ranks[group]}，贴近最早消费者"
        elif kind == "association":
            source = "association_anchor" if group in chosen else "association_group"
            label = "关联吸附" if group in chosen else "关联成组"
        layer = rank_map[ranks[group]]
        output[node] = {
            "layer_index": layer, "layout_source": source, "layout_source_label": label,
            "layout_reason": f"{reason}；原始层 {ranks[group]} → 展示列 L{layer}",
            "in_degree": in_degree[node], "out_degree": out_degree[node], "in_cycle": node in cyclic,
            "component_rank": component_rank[node], "group_id": group, "group_kind": kind,
            "anchor_group_id": chosen.get(group),
        }
    analysis = {
        node: {
            "raw_rank": ranks[group_of[node]],
            "earliest_rank": fwd.get(group_of[node]),
            "was_right_shifted_source": (
                group_of[node] in fwd and ranks[group_of[node]] > fwd[group_of[node]]
            ),
        }
        for node in node_ids
    }
    return TopologyLayout(layers=layers, stages=stages, nodes=output, analysis=analysis)
