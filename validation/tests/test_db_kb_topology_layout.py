"""Synthetic acceptance graphs for the v1 topology specification (A01-A25)."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from itertools import combinations
from pathlib import Path
import random
import time

import pytest

from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge
from plugins.db_kb.topology_layout import compute_topology_layout


def graph(lineage=(), associations=(), *, isolated=(), stages=None, domains=None):
    stages = stages or {}
    ids = set(isolated) | set(stages)
    for pair in lineage:
        ids.update(pair)
    for endpoints in associations:
        ids.update(endpoints)
    nodes = {}
    for node in sorted(ids):
        raw = {"node_id": node, "fields": [{"field_id": "id", "name": "id"}]}
        if node in stages:
            raw["position"] = {"stage": stages[node], "basis": "verified"}
        nodes[node] = DataObjectNode(raw)
    edges = {
        f"l{i}": ObjectRelationEdge({"edge_id": f"l{i}", "kind": "lineage", "from_node_id": a, "to_node_id": b})
        for i, (a, b) in enumerate(lineage)
    }
    edges.update({
        f"a{i}": ObjectRelationEdge({"edge_id": f"a{i}", "kind": "association", "node_ids": list(pair)})
        for i, pair in enumerate(associations)
    })
    return KnowledgeAssets(
        root=Path.cwd(), metadata={"kb_id": "synthetic", "format_version": "0.2", "domains": {d: {} for d in domains or {}}},
        nodes=nodes, edges=edges, texts={}, source_versions={}, occurrences={},
        domain_index={d: set(ns) for d, ns in (domains or {}).items()}, text_target_index={}, evidence_index={},
    )


def assert_invariants(topo):
    """Check SCC/WCC claims independently using reachability on the original edges."""
    nodes = {n["node_id"]: n for n in topo["nodes"]}
    ordered = [nid for layer in topo["layers"] for nid in layer["node_ids"]]
    assert sorted(ordered) == sorted(nodes)
    assert len(ordered) == len(set(ordered))
    forward = {n: set() for n in nodes}
    undirected = {n: set() for n in nodes}
    incident = set()
    for edge in topo["edges"]:
        ends = edge["node_ids"]
        assert set(ends) <= nodes.keys()
        incident.update(ends)
        for a, b in combinations(ends, 2):
            undirected[a].add(b)
            undirected[b].add(a)
        if edge["kind"] == "lineage":
            forward[edge["from_node_id"]].add(edge["to_node_id"])
    reach = {}
    for start in nodes:
        seen, todo = set(), list(forward[start])
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(forward[node] - seen)
        reach[start] = seen
    comps, unseen = [], set(incident)
    while unseen:
        pending, comp = [min(unseen)], set()
        while pending:
            n = pending.pop()
            if n not in comp:
                comp.add(n)
                pending.extend(undirected[n] - comp)
        unseen -= comp
        comps.append(comp)
    comps.sort(key=lambda c: (-len(c), min(c)))
    expected_component = {n: i for i, c in enumerate(comps) for n in c}
    for nid, node in nodes.items():
        layout = node["layout"]
        assert layout["in_cycle"] == (nid in reach[nid])
        assert layout["component_rank"] == expected_component.get(nid, len(comps))
        assert node["blocks"]["meta"]["layout"] == layout
        assert node["blocks"]["meta"]["position"] == node["position"]
        if node["position"]["declared_stage"] != "unknown":
            assert node["position"]["stage"] == node["position"]["declared_stage"]
        assert layout["layout_source"] != "cycle_fallback"
        for other in forward[nid]:
            if nid in reach[other]:
                assert layout["group_id"] == nodes[other]["layout"]["group_id"]
                assert layout["layer_index"] == nodes[other]["layout"]["layer_index"]
            else:
                assert layout["layer_index"] < nodes[other]["layout"]["layer_index"]
    group_layers = defaultdict(set)
    for i, layer in enumerate(topo["layers"]):
        assert layer["layer_index"] == i
        components, groups = [], defaultdict(list)
        for j, nid in enumerate(layer["node_ids"]):
            layout = nodes[nid]["layout"]
            assert layout["layer_index"] == i
            components.append(layout["component_rank"])
            groups[layout["group_id"]].append(j)
            group_layers[layout["group_id"]].add(i)
        assert components == sorted(components)
        for indices in groups.values():
            assert indices == list(range(indices[0], indices[-1] + 1))
    assert all(len(indices) == 1 for indices in group_layers.values())


def view(assets, domain=None):
    topo = assets.topology(domain=domain)
    assert_invariants(topo)
    return topo, {n["node_id"]: n["layout"] for n in topo["nodes"]}


def chain(*ids):
    return list(zip(ids, ids[1:]))


def test_topology_supernode_scc_does_not_block_downstream_dag():
    topo, n = view(graph([("A", "B"), ("B", "A"), ("B", "C"), ("C", "D")]))
    assert [n[x]["layer_index"] for x in "ABCD"] == [0, 0, 1, 2]
    assert [n[x]["layout_source"] for x in "ABCD"] == ["supernode_scc"] * 2 + ["graph_sort"] * 2


def test_topology_multiple_sccs_preserve_dag_order():
    _, n = view(graph(chain(*"ABCDE") + [("B", "A"), ("D", "C")]))
    assert [n[x]["layer_index"] for x in "ABCDE"] == [0, 0, 1, 1, 2]


@pytest.mark.parametrize("downstream", [False, True])
def test_topology_self_loop_is_cycle_without_degree_inflation(downstream):
    topo, n = view(graph([("A", "A")] + ([("A", "B")] if downstream else [])))
    assert n["A"]["in_cycle"] is True
    assert n["A"]["in_degree"] == 0
    assert n["A"]["out_degree"] == int(downstream)
    assert n["A"]["layout_source"] == "supernode_scc"
    assert len(topo["edges"]) == 1 + downstream


def test_topology_source_tightening_places_late_source_before_consumer():
    topo, n = view(graph(chain("S0", "M1", "M2", "R3") + [("D", "R3")], stages={"D": "reference"}))
    assert n["D"]["layer_index"] == 2 and n["R3"]["layer_index"] == 3
    d = next(x for x in topo["nodes"] if x["node_id"] == "D")
    assert d["position"]["stage"] == "reference" and d["position"]["basis"] == "verified"
    assert n["D"]["layout_source"] == "graph_sort"


def test_topology_source_tightening_respects_earliest_consumer():
    _, n = view(graph(chain("S0", "M1", "M2", "R3") + [("D", "R3"), ("D", "M1")]))
    assert n["D"]["layer_index"] == 0


def test_topology_source_tightening_does_not_shift_non_source_chain():
    _, n = view(graph(chain("S0", "M1", "M2", "M3", "R4") + chain("X", "Y", "R4")))
    assert [n[x]["layer_index"] for x in ("X", "Y", "R4")] == [0, 1, 4]


def test_topology_source_scc_tightens_as_a_whole():
    _, n = view(graph(chain("S0", "M1", "M2", "M3", "R4") + [("A", "B"), ("B", "A"), ("B", "R4")]))
    assert n["A"]["layer_index"] == n["B"]["layer_index"] == 3


def test_topology_parallel_lineage_keeps_records_but_not_layout_weight():
    single, _ = view(graph([("A", "B")]))
    assets = graph([("A", "B")] * 2)
    assets.edges["l1"].raw["transformation_id"] = "another-process"
    topo, n = view(assets)
    assert topo["layers"] == single["layers"]
    assert len(topo["edges"]) == 2 and topo["edges"][1]["transformation_id"] == "another-process"
    assert n["A"]["out_degree"] == n["B"]["in_degree"] == 2


def test_topology_association_zero_anchor_uses_lower_median():
    topo, n = view(graph(associations=[("U", "V")], stages={"U": "upstream", "V": "result"}))
    assert topo["layers"][0]["node_ids"] == ["U", "V"]
    assert n["U"]["group_id"] == n["V"]["group_id"]
    assert n["U"]["layout_source"] == "association_group" and n["U"]["anchor_group_id"] is None


def test_topology_association_anchor_propagates_through_group():
    _, n = view(graph(chain("S", "M1", "M2", "V"), [("U", "W"), ("W", "V")], stages={"U": "reference", "W": "reference"}))
    assert n["U"]["layer_index"] == n["W"]["layer_index"] == 2
    assert n["U"]["anchor_group_id"] == n["W"]["anchor_group_id"] == "scc:V"


def test_topology_association_multiple_anchors_is_deterministic():
    edges = chain("S", "A", "M", "B") + [("M", "C")]
    assoc = [("U", a) for a in "ABC"]
    topo, n = view(graph(edges, assoc))
    repeated, _ = view(graph(edges, assoc + [("U", "A")] * 4))
    assert n["U"]["anchor_group_id"] == "scc:B" and n["U"]["layer_index"] == 3
    assert topo["layers"] == repeated["layers"]
    assert [x["layout"] for x in topo["nodes"]] == [x["layout"] for x in repeated["nodes"]]


def test_topology_association_even_anchor_tie_and_mixed_stages():
    _, n = view(graph(chain("S", "A", "M", "B"), [("U", "V"), ("U", "A"), ("V", "B")], stages={"U": "reference", "V": "unknown"}))
    assert n["U"]["layer_index"] == n["V"]["layer_index"] == 1
    assert n["U"]["anchor_group_id"] == "scc:A"


def test_topology_association_same_layer_attaches_without_splitting_scc():
    topo, n = view(graph([("A", "B"), ("B", "A")], [("U", "A"), ("V", "B"), ("R", "A")], stages={"R": "reference"}))
    assert topo["layers"][0]["node_ids"] == ["R", "A", "B", "U", "V"]
    assert len({n[x]["group_id"] for x in "RUV"}) == 3


def test_topology_association_between_lineage_nodes_does_not_merge_sccs():
    _, n = view(graph(chain(*"ABC"), [("A", "C")]))
    assert [n[x]["layer_index"] for x in "ABC"] == [0, 1, 2]


@pytest.mark.parametrize("edges", [[], [("S", "W")], [("A", "U"), ("B", "V"), ("C", "W")]])
def test_topology_association_hyperedge_uses_all_endpoints(edges):
    topo, n = view(graph(edges, [("U", "V", "W")]))
    reordered, _ = view(graph(edges, [("W", "U", "V")]))
    assert topo["layers"] == reordered["layers"]
    assert len({n[x]["component_rank"] for x in "UVW"}) == 1
    assert topo["edges"][-1]["node_ids"] == ["U", "V", "W"]
    assert len({n[x]["group_id"] for x in "UVW"}) == (1 if not edges else 2 if len(edges) == 1 else 3)
    if len(edges) == 1:
        assert n["U"]["anchor_group_id"] == n["V"]["anchor_group_id"] == "scc:W"


def test_topology_wcc_blocks_prevent_interleaving():
    edges = [("A1", "A5"), ("A3", "A5"), ("A2", "A6"), ("A4", "A6")]
    topo, _ = view(graph(edges, isolated=["A0"]))
    assert topo["layers"][0]["node_ids"] == ["A1", "A3", "A2", "A4", "A0"]
    larger, _ = view(graph(edges + [("A6", "A7")], isolated=["A0"]))
    assert larger["layers"][0]["node_ids"] == ["A2", "A4", "A1", "A3"]


def test_topology_block_barycenter_reduces_fixture_crossings():
    edges = [("A", "D"), ("B", "C"), ("A", "C")]
    topo, _ = view(graph(edges, stages={x: "intermediate" for x in "ABCD"}))
    def crossings(right):
        left = ["A", "B"]
        return sum(a != c and b != d and (left.index(a)-left.index(c)) * (right.index(b)-right.index(d)) < 0
                   for (a, b), (c, d) in combinations(edges, 2))
    assert topo["layers"][0]["node_ids"] == ["A", "B"]
    assert crossings(["C", "D"]) == 1
    assert topo["layers"][1]["node_ids"] == ["D", "C"]
    assert crossings(topo["layers"][1]["node_ids"]) == 0


def test_topology_barycenter_does_not_split_scc_members():
    topo, n = view(graph([("P", "A"), ("Q", "B"), ("A", "B"), ("B", "A"), ("P", "Z"), ("Z", "R")]))
    row = topo["layers"][n["A"]["layer_index"]]["node_ids"]
    assert abs(row.index("A") - row.index("B")) == 1


@pytest.mark.parametrize("stages,expected", [({}, []), ({"R": "result"}, [["R"]]),
    ({"U": "upstream", "D": "reference", "X": "unknown", "R": "result"}, [["U", "D"], ["X"], ["R"]])])
def test_topology_isolated_fallback_and_empty_graph(stages, expected):
    topo, n = view(graph(stages=stages))
    assert [x["node_ids"] for x in topo["layers"]] == expected
    assert all(x["layout_source"] in {"stage_verified", "fallback_unknown"} for x in n.values())


def test_topology_domain_filter_recomputes_cycles_and_anchors():
    assets = graph(chain(*"ABC") + [("C", "A")], [("U", "A", "C")], domains={"partial": ["A", "B", "U"], "empty": []})
    full, full_n = view(assets)
    assert full_n["A"]["in_cycle"] and full_n["U"]["anchor_group_id"] == "scc:A"
    partial, n = view(assets, "partial")
    assert len(partial["edges"]) == 1
    assert not n["A"]["in_cycle"] and n["U"]["group_kind"] == "isolated"
    assert view(assets, "empty")[0]["nodes"] == []
    assert view(assets, "")[0] == {**full, "domain": ""}
    with pytest.raises(KeyError):
        assets.topology("missing")


def test_topology_layout_is_stable_under_input_permutations():
    assets = graph(chain(*"ABCDE") + [("B", "A"), ("C", "D"), ("X", "Y")], [("U", "C", "E"), ("V", "U")], isolated=["Z"])
    original, _ = view(assets)
    rng = random.Random(7)
    for _ in range(8):
        nodes, edges = list(assets.nodes.items()), list(assets.edges.items())
        rng.shuffle(nodes)
        rng.shuffle(edges)
        assets.nodes, assets.edges = dict(nodes), dict(edges)
        for edge in assets.edges.values():
            if edge.raw["kind"] == "association":
                rng.shuffle(edge.raw["node_ids"])
        result, _ = view(assets)
        assert result["layers"] == original["layers"]
        assert [(n["node_id"], n["position"], n["layout"]) for n in result["nodes"]] == [
            (n["node_id"], n["position"], n["layout"]) for n in original["nodes"]]


def test_topology_layout_does_not_mutate_assets_or_lose_records():
    assets = graph([("A", "A"), ("A", "B")] * 2, [("B", "U", "V")], isolated=["Z"])
    before = deepcopy((assets.nodes, assets.edges, assets.metadata))
    topo, _ = view(assets)
    view(assets)
    assert (assets.nodes, assets.edges, assets.metadata) == before
    assert {n["node_id"] for n in topo["nodes"]} == assets.nodes.keys()
    assert {e["edge_id"] for e in topo["edges"]} == assets.edges.keys()


@pytest.mark.parametrize("cycle", [False, True])
def test_topology_long_chain_and_large_cycle_avoid_recursion_limit(cycle, record_property):
    ids = [f"n{i:04}" for i in range(2000)]
    edges = chain(*ids) + ([(ids[-1], ids[0])] if cycle else [])
    start = time.perf_counter()
    result = compute_topology_layout(dict.fromkeys(ids, "unknown"), edges, [])
    record_property("layout_seconds", time.perf_counter() - start)
    assert sorted(n for row in result.layers for n in row) == ids
    assert len(result.layers) == (1 if cycle else len(ids))
    assert all(n["in_cycle"] == cycle for n in result.nodes.values())
    if not cycle:
        assert [result.nodes[n]["layer_index"] for n in ids] == list(range(2000))


@pytest.mark.parametrize("cycle", [False, True])
def test_topology_association_cycle_is_not_lineage_cycle(cycle):
    _, n = view(graph(associations=chain(*"UVW") + ([("W", "U")] if cycle else [])))
    assert all(x["layout_source"] == "association_group" and not x["in_cycle"] for x in n.values())
    assert len({x["group_id"] for x in n.values()}) == 1


def test_topology_isolated_stage_fallback_uses_view_height():
    topo, n = view(graph(chain("S0", "M1", "M2", "M3", "R4"), stages={"U": "upstream", "D": "reference", "X": "unknown", "R": "result"}))
    assert [n[x]["layer_index"] for x in "UDXR"] == [0, 0, 2, 4]
    assert topo["layers"][0]["node_ids"][-2:] == ["U", "D"]


def test_topology_random_graphs_satisfy_independent_reachability_checks():
    rng = random.Random(23)
    for _ in range(30):
        ids = list("ABCDEFGH")
        edges = [(a, b) for a in ids for b in ids if rng.random() < 0.11]
        associations = [rng.sample(ids, 3) for _ in range(2)]
        view(graph(edges, associations, isolated=ids))
