"""Presentation budgets must preserve identities and honest graph boundaries."""
from copy import deepcopy
from pathlib import Path

import pytest

from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge
from plugins.db_kb.asset_projection import StaleCatalogError, asset_fingerprint
from plugins.db_kb.graph_view import build_graph_view


def graph(count=114, *, edges=(), associations=()):
    nodes = {f"n{i:04}": DataObjectNode({
        "node_id": f"n{i:04}", "object": {"type": "table", "name": f"table_{i}"},
        "domain_ids": ["domain"], "fields": [],
    }) for i in range(count)}
    records = {f"e{i}": ObjectRelationEdge({"edge_id": f"e{i}", "kind": "lineage",
               "from_node_id": a, "to_node_id": b}) for i, (a, b) in enumerate(edges)}
    records.update({f"a{i}": ObjectRelationEdge({"edge_id": f"a{i}", "kind": "association",
                    "node_ids": list(ids)}) for i, ids in enumerate(associations)})
    return KnowledgeAssets(root=Path.cwd(), metadata={"kb_id": "graph", "format_version": "0.2",
        "domains": {"domain": {"name": "示例域", "entry_node_ids": ["n0000"]}}},
        nodes=nodes, edges=records, texts={}, source_versions={}, occurrences={},
        domain_index={"domain": set(nodes)}, text_target_index={}, evidence_index={})


def displayed(view):
    return {node["node_id"] for node in view["nodes"] if node["display"]["state"] == "shown"}


def test_realistic_domain_budget_and_lightweight_immutable_projection():
    assets = graph()
    assets.nodes["n0000"].raw["fields"] = [{"name": "secret_payload", "evidence": ["large"]}]
    before = deepcopy(assets)
    view = build_graph_view(assets, domain="domain")
    assert view["budget"]["display_count"] == 100
    assert view["budget"]["hidden_count"] == 14
    assert view["budget"]["omitted_count"] == 0
    assert len(displayed(view)) == 100
    assert all("raw" not in node and "blocks" not in node and "fields" not in node for node in view["nodes"])
    assert "texts" not in view and "sources" not in view
    assert assets == before
    assert view["catalog_fingerprint"] == asset_fingerprint(assets)


def test_focus_promotes_hidden_node_and_keeps_pins_with_stable_order():
    assets = graph(edges=[("n0113", "n0112")])
    first = build_graph_view(assets, domain="domain")
    assert "n0113" not in displayed(first)
    view = build_graph_view(assets, domain="domain", focus_node_ids=["n0113"], pinned_node_ids=["n0109"])
    assert {"n0113", "n0112", "n0109", "n0000"} <= displayed(view)
    by_id = {n["node_id"]: n for n in view["nodes"]}
    assert by_id["n0113"]["display"]["reason_code"] == "focus"
    assert by_id["n0109"]["display"]["reason_code"] == "pinned"
    assets.nodes = dict(reversed(list(assets.nodes.items())))
    assets.edges = dict(reversed(list(assets.edges.items())))
    assert build_graph_view(assets, domain="domain", pinned_node_ids=["n0109", "n0109"],
                            focus_node_ids=["n0113"]) == view


def test_hidden_boundary_edges_are_returned_but_layout_uses_shown_subset():
    assets = graph(edges=[("n0000", "n0113"), ("n0113", "n0000")])
    pins = [f"n{i:04}" for i in range(100)]
    view = build_graph_view(assets, domain="domain", pinned_node_ids=pins)
    assert len(view["edges"]) == 2
    assert all(set(e["node_ids"]) <= {n["node_id"] for n in view["nodes"]} for e in view["edges"])
    by_id = {n["node_id"]: n for n in view["nodes"]}
    assert "layout" not in by_id["n0113"]
    assert by_id["n0000"]["layout"]["in_cycle"] is False
    assert set(n for layer in view["layers"] for n in layer["node_ids"]) == set(pins)


def test_shown_scc_self_loop_and_association_are_preserved():
    assets = graph(6, edges=[("n0000", "n0001"), ("n0001", "n0000"), ("n0002", "n0002")],
                   associations=[("n0001", "n0003", "n0004")])
    view = build_graph_view(assets)
    by_id = {n["node_id"]: n for n in view["nodes"]}
    assert by_id["n0000"]["layout"]["group_id"] == by_id["n0001"]["layout"]["group_id"]
    assert by_id["n0002"]["layout"]["in_cycle"]
    assoc = next(e for e in view["edges"] if e["kind"] == "association")
    assert assoc["node_ids"] == ["n0001", "n0003", "n0004"]
    assert "from_node_id" not in assoc and "to_node_id" not in assoc
    assert by_id["n0005"]["basis"] == "unknown"


def test_large_scope_omissions_never_truncate_association_members():
    assets = graph(603, edges=[("n0000", "n0602")], associations=[list(f"n{i:04}" for i in range(603))])
    # Pin the first hundred so endpoint omissions are independent of proximity.
    view = build_graph_view(assets, pinned_node_ids=[f"n{i:04}" for i in range(100)])
    assert view["budget"]["display_count"] == 100
    assert view["budget"]["hidden_count"] == 500
    assert view["budget"]["omitted_count"] == 3
    assert not any(e["kind"] == "association" for e in view["edges"])
    assert view["edge_counts"]["omitted_count"] >= 1
    assert next(n for n in view["nodes"] if n["node_id"] == "n0000")["omitted_edge_count"] >= 1


@pytest.mark.parametrize("kwargs,error", [
    ({"domain": "missing"}, KeyError),
    ({"focus_node_ids": ["missing"]}, KeyError),
    ({"pinned_node_ids": "n0000"}, ValueError),
    ({"pinned_node_ids": [f"n{i:04}" for i in range(100)], "focus_node_ids": ["n0101"]}, ValueError),
    ({"expected_catalog_fingerprint": "old"}, StaleCatalogError),
])
def test_invalid_or_stale_request_is_explicit(kwargs, error):
    with pytest.raises(error):
        build_graph_view(graph(), **kwargs)


def test_domain_focus_does_not_silently_expand_scope_and_empty_domain_is_valid():
    assets = graph(3)
    assets.metadata["domains"]["subset"] = {"node_ids": ["n0000"]}
    assets.metadata["domains"]["empty"] = {}
    with pytest.raises(ValueError, match="outside"):
        build_graph_view(assets, domain="subset", focus_node_ids=["n0001"])
    view = build_graph_view(assets, domain="empty")
    assert view["budget"]["in_scope_total"] == 0
    assert view["nodes"] == view["edges"] == view["layers"] == view["groups"] == []


def test_domain_metadata_and_index_members_match_projection_membership():
    assets = graph(3)
    assets.metadata["domains"]["subset"] = {"node_ids": ["n0000"]}
    assets.domain_index["subset"] = {"n0001"}
    view = build_graph_view(assets, domain="subset")
    assert displayed(view) == {"n0000", "n0001"}


def test_domain_flows_count_actual_lineage_and_preview_is_bounded():
    assets = graph(3, edges=[("n0000", "n0001")], associations=[("n0000", "n0002")])
    assets.metadata["domains"] = {"a": {}, "b": {}}
    assets.domain_index = {"a": {"n0000"}, "b": {"n0001", "n0002"}}
    assets.nodes["n0002"].raw.update(position={"stage": "result", "basis": "verified"},
        verification={"locked": True}, fields=[{"name": f"f{i}", "data_type": "text", "evidence": ["secret"]} for i in range(9)])
    view = build_graph_view(assets)
    assert view["domain_flows"] == [{"from_domain_id": "a", "to_domain_id": "b", "edge_count": 1}]
    node = next(n for n in view["nodes"] if n["node_id"] == "n0002")
    assert node["locked"]
    assert node["field_count"] == 9 and len(node["field_preview"]) == 5
    assert all("evidence" not in field for field in node["field_preview"])


def test_isolated_layout_source_reuses_existing_stage_basis_vocabulary():
    assets = graph(1)
    assets.nodes["n0000"].raw["position"] = {"stage": "result", "basis": "verified"}
    assert build_graph_view(assets)["nodes"][0]["layout"]["layout_source"] == "stage_verified"
