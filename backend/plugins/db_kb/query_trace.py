"""Existing proof view adapters, preserving field aliases and overwrite barriers."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from types import SimpleNamespace

from .asset_projection import _semantic
from .processing_contracts import canonical_hash


def _field_query_graph(assets, pid, graph):
    """Adapt declared field aliases only in a query view, preserving physical names."""
    from .pipeline_graph import structural_fingerprint
    adapted, remaps, identities = deepcopy(graph), {}, []
    for lid, record in adapted["records"].items():
        nid = record.get("external_node_id")
        if nid not in assets.nodes:
            continue
        raw = assets.nodes[nid].raw
        physical = str(record.get("physical_name") or "").casefold()
        variants = raw.get("object", {}).get("physical_variants", [])
        origins = {row.get("original_node_id") for row in variants if isinstance(row, dict)
                   and str(row.get("fully_qualified_name") or "").casefold() == physical}
        if str(raw.get("object", {}).get("fully_qualified_name") or "").casefold() == physical:
            origins.add(nid)
        aliases = raw.get("extensions", {}).get("db_kb", {}).get("logical", {}).get("field_aliases", [])
        for field in record.get("fields", []):
            old = field["field_id"]
            matches = {alias["field_id"] for alias in aliases if alias.get("original_node_id") in origins
                       and old == alias.get("original_field_id")}
            if len(matches) > 1:
                raise ValueError("Ambiguous physical field alias in a pipeline query")
            canonical = next(iter(matches)) if matches else old
            if canonical != old:
                remaps[lid, old] = canonical
                field["physical_field_id"] = old
                field["field_id"] = canonical
                identities.append({"pipeline_node_id": pid, "local_id": lid, "node_id": nid,
                                   "physical_name": record.get("physical_name"),
                                   "physical_field_id": old, "canonical_field_id": canonical})
    for record in adapted["records"].values():
        for mapping in record.get("semantic", {}).get("field_mappings", []):
            for field, local in (("from_field", "from_local_id"), ("to_field", "to_local_id")):
                key = mapping.get(local), mapping.get(field)
                if key in remaps:
                    mapping["physical_" + field] = mapping[field]
                    mapping[field] = remaps[key]
    adapted["structure_fingerprint"] = structural_fingerprint(adapted)
    return adapted, identities


def _exact_view(assets, depth, edge_ids, max_nodes, max_internal_records, max_states, field_mode):
    """Pre-bound candidate expansion, retaining barriers from excluded branches."""
    from .asset_model import DataObjectNode
    nodes = set(depth)
    selected_edges, pipelines, reasons, field_identities = {}, {}, set(), []
    records_used, states = 0, 0
    for eid in sorted(edge_ids):
        edge = assets.edges[eid]
        raw = edge.raw
        if raw.get("lineage_level", "direct") != "direct":
            continue
        if depth[raw["to_node_id"]] <= depth[raw["from_node_id"]]:
            reasons.add("nonmonotonic_macro_branch")
            continue
        selected_edges[eid] = edge
        fields = len(assets.nodes[raw["to_node_id"]].raw.get("fields", [])) or 1
        states += 2 * (fields if field_mode else 1) * max(1, len(raw.get("direct_step_refs") or raw.get("evidence") or []))
    for pid, graph in sorted(assets.pipeline_subgraphs.items()):
        if pid not in nodes:
            continue
        externals = {row["external_node_id"] for row in graph["boundaries"]}
        count = len(graph["records"])
        fields = sum(len(row.get("fields", [])) or 1 for row in graph["records"].values())
        starts = sum(row["direction"] == "input" for row in graph["boundaries"])
        cost = 2 * max(1, starts) * (fields if field_mode else count)
        if len(nodes | externals) > max_nodes or records_used + count > max_internal_records or states + cost > max_states:
            reasons.add("internal_search_budget")
            continue
        nodes.update(externals)
        records_used += count
        states += cost
        if field_mode:
            pipelines[pid], aliases = _field_query_graph(assets, pid, graph)
            field_identities.extend(aliases)
        else:
            pipelines[pid] = graph
    if states > max_states:
        reasons.add("max_states")
        return None, reasons, states, field_identities
    # trace_assets derives overwrite barriers from incoming branches as well as
    # node write_step_refs. Pruning those branches must not erase a real barrier.
    barrier_rows = defaultdict(list)
    for graph in assets.pipeline_subgraphs.values():
        for boundary in graph.get("boundaries", []):
            nid = boundary["external_node_id"]
            if boundary["direction"] != "output" or nid not in nodes:
                continue
            step = graph["records"][boundary["step_id"]]
            if step.get("full_overwrite") and step.get("source_offsets"):
                barrier_rows[nid].append({"full_overwrite": True, "source_version_id": step["source_version_id"],
                    "source_offsets": step["source_offsets"],
                    "physical_target": graph["records"][boundary["local_id"]].get("physical_name")})
    for edge in assets.edges.values():
        nid = edge.raw.get("to_node_id")
        if nid in nodes:
            barrier_rows[nid].extend(row for row in edge.raw.get("direct_step_refs", []) if row.get("full_overwrite"))
    view_nodes = {}
    for nid in nodes:
        raw = deepcopy(assets.nodes[nid].raw)
        if barrier_rows[nid]:
            raw["write_step_refs"] = [*raw.get("write_step_refs", []), *deepcopy(barrier_rows[nid])]
        view_nodes[nid] = DataObjectNode(raw)
    return SimpleNamespace(nodes=view_nodes, edges=selected_edges, pipeline_subgraphs=pipelines), reasons, states, field_identities


def _trace_rows(result):
    segments, paths, evidence = [], [], {}
    for index, segment in enumerate(result.get("segments", [])):
        row = {key: segment[key] for key in ("kind", "edge_id", "pipeline_node_id", "from_node_id", "to_node_id", "source_version_id", "input_physical_name", "output_physical_name", "input_source_offset", "output_source_offset", "from_field", "to_field") if key in segment}
        row["segment_index"] = index
        row["internal_path_count"] = len(segment.get("path", []))
        row["field_path_count"] = len(segment.get("field_path", []))
        segments.append(row)
        for key in ("path", "field_path"):
            for part in segment.get(key, []):
                paths.append({"segment_index": index, "path_kind": key, **_semantic(part)})
    for ref in result.get("evidence", []):
        row = {key: ref[key] for key in ("source_version_id", "unit_id", "char_range") if key in ref}
        locator = ref.get("locator") or {}
        row["locator"] = {key: locator[key] for key in ("lines", "columns", "statement_index", "anchor", "part", "page") if key in locator}
        if locator.get("anchors"):
            row["anchor_count"] = len(locator["anchors"])
        evidence[canonical_hash(row)] = row
    return segments, paths, [evidence[key] for key in sorted(evidence)]
