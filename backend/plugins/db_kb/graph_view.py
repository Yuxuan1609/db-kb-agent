"""Bounded, read-only graph projection for the knowledge workbench.

Selection and geometry inputs are presentation decisions. They do not add
lineage, change Domain membership or write layout metadata into source assets.
"""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy

from .asset_model import _resolve_basis
from .asset_projection import PROJECTION_VERSION, StaleCatalogError, _basis, _brief, asset_fingerprint, node_identity
from .topology_layout import compute_topology_layout

MAX_DISPLAY = 100
MAX_HIDDEN = 500
POLICY_ID = "pinned-focus-anchor-neighborhood/1"
_STAGES = {"upstream", "reference", "intermediate", "result", "unknown"}
_BASIS_ORDER = {"verified": 0, "direct": 1, "inferred": 2, "pending": 3, "conflict": 4, "unknown": 5}


def _ids(values, name, assets, scope):
    if values is None:
        return set()
    if not isinstance(values, (list, tuple)) or any(not isinstance(v, str) or not v for v in values):
        raise ValueError(f"{name} must be a list of nonempty node IDs")
    result = set(values)
    unknown = result - assets.nodes.keys()
    if unknown:
        raise KeyError("Unknown node IDs: " + ", ".join(sorted(unknown)))
    outside = result - scope
    if outside:
        raise ValueError("Requested nodes are outside the Domain: " + ", ".join(sorted(outside)))
    return result


def _distances(scope, edges, seeds):
    """Undirected display proximity; hyperedges are visited once, never expanded."""
    incidence = defaultdict(list)
    for index, (_, endpoints) in enumerate(edges):
        for node in endpoints:
            incidence[node].append(index)
    distances = {node: 0 for node in seeds}
    pending = deque(sorted(seeds))
    visited_edges = set()
    while pending:
        node = pending.popleft()
        for index in incidence[node]:
            if index in visited_edges:
                continue
            visited_edges.add(index)
            for other in sorted(edges[index][1]):
                if other in scope and other not in distances:
                    distances[other] = distances[node] + 1
                    pending.append(other)
    return distances


def _has_conflict(raw):
    if raw.get("basis") in {"conflict", "pending"} or raw.get("semantic_gap"):
        return True
    return any(isinstance(row, dict) and (row.get("basis") in {"conflict", "pending"} or row.get("semantic_gap"))
               for key in ("fields", "mappings", "field_mappings") for row in (raw.get(key) or []))


def build_graph_view(assets, *, domain=None, focus_node_ids=None, pinned_node_ids=None,
                     expected_catalog_fingerprint=None):
    """Return at most 100 shown and 500 hidden nodes from one Catalog snapshot.

    Pinned and focus nodes are required display members. Their union must fit
    the display budget; invalid requests are rejected rather than silently
    dropping a requested asset. Domain filters never change asset membership.
    Callers sharing a mutable workspace must hold its snapshot lock.
    """
    fingerprint = asset_fingerprint(assets)
    if expected_catalog_fingerprint is not None and expected_catalog_fingerprint != fingerprint:
        raise StaleCatalogError("Catalog changed; reload the graph view")
    domains = assets.metadata.get("domains") or {}
    if domain is not None and domain not in domains:
        raise KeyError(domain)
    if domain is None:
        scope = set(assets.nodes)
        domain_meta = {}
    else:
        domain_meta = domains[domain] if isinstance(domains[domain], dict) else {}
        scope = (set(assets.domain_index.get(domain) or []) | set(domain_meta.get("node_ids") or [])) & assets.nodes.keys()
    pinned = _ids(pinned_node_ids, "pinned_node_ids", assets, scope)
    focus = _ids(focus_node_ids, "focus_node_ids", assets, scope)
    if len(pinned | focus) > MAX_DISPLAY:
        raise ValueError("The combined pinned and focus node set exceeds the 100-node display budget")
    anchors = set(domain_meta.get("entry_node_ids") or []) & scope
    if domain is None:
        anchors = {nid for meta in domains.values() if isinstance(meta, dict)
                   for nid in meta.get("entry_node_ids", []) if nid in scope}
    scoped_edges = [(edge, edge.endpoints) for _, edge in sorted(assets.edges.items())
                    if edge.endpoints and edge.endpoints <= scope]
    distances = _distances(scope, scoped_edges, pinned | focus or anchors)

    def role(nid):
        raw = assets.nodes[nid].raw
        if nid in assets.pipeline_subgraphs or raw.get("object", {}).get("type") == "temp_pipeline":
            return "pipeline"
        stage = (raw.get("position") or {}).get("stage", "unknown")
        return stage if stage in _STAGES else "unknown"

    def category(nid):
        if nid in pinned:
            return 0, "pinned", "已固定显示"
        if nid in focus:
            return 1, "focus", "当前聚焦对象"
        if nid in anchors:
            return 2, "domain_entry", "业务域入口对象"
        if nid in distances:
            return 3, "near_selection", "与聚焦或入口对象关系邻近"
        if role(nid) == "result":
            return 4, "declared_result", "已声明的结果对象"
        return 5, "stable_order", "按角色、依据状态与稳定标识排序"

    ranked = sorted(scope, key=lambda nid: (
        category(nid)[0], distances.get(nid, len(scope) + 1),
        0 if role(nid) == "result" else 1,
        _BASIS_ORDER.get(_basis(assets.nodes[nid].raw), 6), nid,
    ))
    shown_ids = ranked[:MAX_DISPLAY]
    returned_ids = ranked[:MAX_DISPLAY + MAX_HIDDEN]
    shown, returned = set(shown_ids), set(returned_ids)
    included_edges = [(edge, endpoints) for edge, endpoints in scoped_edges if endpoints <= returned]
    layout_edges = [(edge, endpoints) for edge, endpoints in included_edges if endpoints <= shown]
    declared = {nid: (assets.nodes[nid].raw.get("position") or {}).get("stage", "unknown") for nid in shown_ids}
    declared = {nid: stage if stage in _STAGES else "unknown" for nid, stage in declared.items()}
    layout = compute_topology_layout(
        declared,
        ((edge.raw["from_node_id"], edge.raw["to_node_id"]) for edge, _ in layout_edges if edge.raw["kind"] == "lineage"),
        (endpoints for edge, endpoints in layout_edges if edge.raw["kind"] == "association"),
    )
    missing_edge_counts = defaultdict(int)
    for _, endpoints in scoped_edges:
        if not endpoints <= returned:
            for nid in endpoints & returned:
                missing_edge_counts[nid] += 1

    issue_ids = defaultdict(set)
    for tid, text in assets.texts.items():
        if text.raw.get("kind") != "issue":
            continue
        for link in text.raw.get("links") or []:
            if link.get("target_type") == "node" and link.get("target_id") in returned:
                issue_ids[link["target_id"]].add(tid)
    domain_membership = defaultdict(set)
    for did, meta in domains.items():
        for nid in set(assets.domain_index.get(did) or []) | set(meta.get("node_ids") or [] if isinstance(meta, dict) else []):
            domain_membership[nid].add(did)
    domain_flows = defaultdict(int)
    for edge in assets.edges.values():
        raw = edge.raw
        if raw["kind"] == "lineage":
            for source in domain_membership[raw["from_node_id"]]:
                for target in domain_membership[raw["to_node_id"]]:
                    if source != target:
                        domain_flows[(source, target)] += 1

    nodes = []
    for index, nid in enumerate(returned_ids):
        raw = assets.nodes[nid].raw
        _, reason, label = category(nid)
        row = {**node_identity(assets, nid), "domain_ids": list(raw.get("domain_ids") or []),
               "role": role(nid), "summary": _brief(raw.get("business_definition") or raw.get("summary"), 160),
               "has_conflict": _has_conflict(raw), "field_count": len(raw.get("fields") or []),
               "field_preview": [{key: deepcopy(field[key]) for key in ("field_id", "name", "data_type") if key in field}
                                 for field in (raw.get("fields") or [])[:5] if isinstance(field, dict)],
               "locked": bool((raw.get("verification") or {}).get("locked")), "issue_count": len(issue_ids[nid]),
               "omitted_edge_count": missing_edge_counts[nid],
               "display": {"state": "shown" if nid in shown else "hidden",
                           "reason_code": reason if nid in shown else "display_budget",
                           "reason_label": label if nid in shown else "超出本视图显示预算，可聚焦后显示",
                           "priority": len(scope) - index}}
        if nid in shown:
            info = deepcopy(layout.nodes[nid])
            if info["layout_source"] is None:
                position = raw.get("position") or {}
                position_basis, _ = _resolve_basis(position if "basis" in position else raw)
                info["layout_source"] = f"stage_{position_basis}" if declared[nid] != "unknown" else "fallback_unknown"
                info["layout_source_label"] = "声明阶段" if declared[nid] != "unknown" else "未知位置"
            row["layout"] = info
            row["stage"] = layout.stages[nid]
        nodes.append(row)
    edges = []
    for edge, endpoints in included_edges:
        raw = edge.raw
        row = {"edge_id": edge.edge_id, "kind": raw["kind"], "node_ids": sorted(endpoints),
               "basis": _basis(raw), "has_conflict": _has_conflict(raw),
               "title": _brief(raw.get("title") or raw.get("label") or raw.get("relationship"), 120)}
        if raw["kind"] == "lineage":
            row.update(from_node_id=raw["from_node_id"], to_node_id=raw["to_node_id"])
        edges.append(row)
    groups = {}
    for nid in shown_ids:
        meta = layout.nodes[nid]
        group = groups.setdefault(meta["group_id"], {
            "group_id": meta["group_id"], "kind": meta["group_kind"],
            "component_rank": meta["component_rank"], "node_ids": [],
            "anchor_group_id": meta["anchor_group_id"],
        })
        group["node_ids"].append(nid)
    return {
        "schema_version": "graph-view/1", "projection_version": PROJECTION_VERSION,
        "catalog_id": assets.catalog_id, "catalog_fingerprint": fingerprint,
        "domain": domain, "title": domain_meta.get("name") or domain_meta.get("title") or assets.metadata.get("title") or assets.catalog_id,
        "budget": {"max_display": MAX_DISPLAY, "max_hidden": MAX_HIDDEN,
                   "in_scope_total": len(scope), "display_count": len(shown),
                   "hidden_count": len(returned) - len(shown), "omitted_count": len(scope) - len(returned),
                   "policy_id": POLICY_ID, "policy_label": "固定与聚焦对象优先，其次业务域入口、关系邻近和已声明角色"},
        "nodes": nodes, "edges": edges,
        "layers": [{"index": i, "label": f"L{i}", "node_ids": ids} for i, ids in enumerate(layout.layers)],
        "groups": [groups[key] for key in sorted(groups)],
        "domain_flows_scope": "catalog",
        "domain_flows": [{"from_domain_id": source, "to_domain_id": target, "edge_count": count}
                         for (source, target), count in sorted(domain_flows.items())],
        "edge_counts": {"in_scope_total": len(scoped_edges), "returned": len(included_edges),
                        "omitted_count": len(scoped_edges) - len(included_edges)},
    }
