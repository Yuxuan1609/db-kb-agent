"""Dimension D1 Subsystem: Intra-Shard Directed Dataflow Graph Clarity (`D1_dataflow_clarity`).

Builds a directed dataflow subgraph for each Shard and evaluates:
1. `anchor_convergence_ratio`: active tables converging toward the shard's outcome anchor(s),
   penalizing shards that pack too many unrelated terminal outcome anchors together.
2. `internal_step_closure_ratio`: preservation of `internal_chain_node` links and
   intra-file SQL logical unit step chains (`intra_file_step_edges`) within the same shard.
3. `non_hub_connectedness`: largest connected component concentration after stripping
   `global_hub_upstream` tables and pure DDL co-occurrence.
4. `dag_acyclicity_score`: acyclicity of the intra-shard table lineage graph.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from .base import DimensionEvaluator
from .boundaries import produced_hubs, stage_handoffs


def _tarjan_scc_cycle_edges(nodes: list[str], adj: dict[str, set[str]]) -> int:
    """Count directed edges whose endpoints belong to the same non-trivial SCC (size >= 2)."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[set[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = index
        lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: set[str] = set()
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.add(w)
                if w == v:
                    break
            if len(comp) >= 2:
                sccs.append(comp)

    for n in nodes:
        if n not in indices:
            strongconnect(n)

    cycle_edges = 0
    for comp in sccs:
        for u in comp:
            for v in adj.get(u, ()):
                if v in comp and u != v:
                    cycle_edges += 1
    return cycle_edges


class D1DataflowClarityEvaluator(DimensionEvaluator):
    """Intrinsic evaluator for intra-shard directed dataflow structure clarity."""

    dimension_id = "D1_dataflow_clarity"
    is_intrinsic = True

    def evaluate(
        self,
        partition_view: dict[str, Any],
        context: dict[str, Any],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        d1_cfg = config.get("dataflow_graph_clarity", {})
        weights = d1_cfg.get("weights", {})
        w_conv = float(weights.get("anchor_convergence_ratio", 0.35))
        w_clos = float(weights.get("internal_step_closure_ratio", 0.30))
        w_conn = float(weights.get("non_hub_connectedness", 0.20))
        w_dag = float(weights.get("dag_acyclicity_score", 0.15))

        thresholds = d1_cfg.get("thresholds", {})
        max_anchors_comfort = int(thresholds.get("max_outcome_anchors_per_shard_comfort", 4))
        dilution_slope = float(thresholds.get("sink_dilution_penalty_slope", 0.15))

        profiles = partition_view["profiles_by_lid"]
        owners_by_lid = partition_view["owners_by_lid"]
        hubs = produced_hubs(partition_view, config)
        handoffs = stage_handoffs(partition_view, config)
        credited_steps = {(u, v) for u, v, _, _, _ in handoffs}
        table_limit = config.get('size_and_duplication_soft_metrics', {}).get('per_shard_active_core_tables', {}).get('max_comfort', 15)
        non_hub_upstreams = {
            lid for lid, p in profiles.items()
            if p["role_tier"] != "global_hub_upstream" and lid not in hubs
        }

        per_shard_diagnostics: list[dict[str, Any]] = []
        weighted_conv_sum = 0.0
        weighted_conn_sum = 0.0
        weighted_dag_sum = 0.0
        total_weight_nodes = 0

        for shard in partition_view["shards"]:
            sid = shard["shard_id"]
            active_nodes = shard["active_core_member_ids"]
            active_set = set(active_nodes)
            n_active = len(active_nodes)
            if n_active == 0:
                per_shard_diagnostics.append({
                    "shard_id": sid,
                    "active_core_count": 0,
                    "anchor_convergence": 1.0,
                    "non_hub_connectedness": 1.0,
                    "dag_acyclicity": 1.0,
                })
                continue

            # 1. Build intra-shard directed lineage graph on active_nodes
            forward_adj: dict[str, set[str]] = defaultdict(set)
            reverse_adj: dict[str, set[str]] = defaultdict(set)
            internal_edge_count = 0
            for u in active_nodes:
                for v in profiles[u]["core_downstream_node_ids"]:
                    if v in active_set and u != v:
                        forward_adj[u].add(v)
                        reverse_adj[v].add(u)
                        internal_edge_count += 1

            # Identify local sink anchors inside the shard (including terminal SCCs with no external outgoing edges)
            local_sinks = [
                u for u in active_nodes
                if len(forward_adj.get(u, ())) == 0
                and (profiles[u]["is_outcome_anchor_candidate"] or len(reverse_adj.get(u, ())) > 0)
            ]
            # Also include nodes in any non-trivial terminal SCC (where no edge leaves the SCC)
            if len(active_nodes) >= 2:
                scc_idx = 0
                scc_indices: dict[str, int] = {}
                scc_low: dict[str, int] = {}
                scc_stack: list[str] = []
                scc_on_stack: set[str] = set()
                nontrivial_sccs: list[set[str]] = []

                def _find_sccs(v: str) -> None:
                    nonlocal scc_idx
                    scc_indices[v] = scc_idx
                    scc_low[v] = scc_idx
                    scc_idx += 1
                    scc_stack.append(v)
                    scc_on_stack.add(v)
                    for w in forward_adj.get(v, ()):
                        if w not in scc_indices:
                            _find_sccs(w)
                            scc_low[v] = min(scc_low[v], scc_low[w])
                        elif w in scc_on_stack:
                            scc_low[v] = min(scc_low[v], scc_indices[w])
                    if scc_low[v] == scc_indices[v]:
                        comp: set[str] = set()
                        while True:
                            w = scc_stack.pop()
                            scc_on_stack.remove(w)
                            comp.add(w)
                            if w == v:
                                break
                        if len(comp) >= 2:
                            nontrivial_sccs.append(comp)

                for n_u in active_nodes:
                    if n_u not in scc_indices:
                        _find_sccs(n_u)
                for comp in nontrivial_sccs:
                    if not any((forward_adj.get(u, set()) - comp) for u in comp):
                        for u in sorted(comp):
                            if u not in local_sinks:
                                local_sinks.append(u)
            if not local_sinks:
                local_sinks = list(active_nodes)

            primary_anchors_in_shard = [
                u for u in active_nodes if profiles[u]["role_tier"] == "primary_outcome_anchor"
            ]

            # Reverse BFS from local_sinks to find all active nodes converging to them
            reachable_to_sinks: set[str] = set(local_sinks)
            queue = deque(local_sinks)
            while queue:
                curr = queue.popleft()
                for prev_node in reverse_adj.get(curr, ()):
                    if prev_node not in reachable_to_sinks:
                        reachable_to_sinks.add(prev_node)
                        queue.append(prev_node)

            raw_conv = len(reachable_to_sinks) / n_active

            # Check how many disconnected lineage components exist when multiple primary anchors are packed
            groups = set()
            for u in local_sinks:
                profile = profiles[u]
                if profile['core_downstream_node_ids'] or not profile['transformation_logical_unit_ids']:
                    continue
                writers = tuple(sorted({fid for lu in profile['transformation_logical_unit_ids']
                                        for fid in partition_view['lu_by_id'][lu]['family_ids']}))
                parents = tuple(sorted(set(profile['represented_upstream_node_ids']) & non_hub_upstreams))
                units = [partition_view['lu_by_id'][lu] for lu in profile['transformation_logical_unit_ids']]
                if len(units) == 1 and len(writers) == 1 and not profile['core_upstream_node_ids']:
                    # Parallel exports can have distinct physical inputs. Match one-hop
                    # output jobs from the same file with the same operation/input shape.
                    lu = units[0]
                    groups.add(('batch', writers, lu['source_version_id'], tuple(lu['op_types']),
                                len(lu['canonical_read_tables'])))
                else:
                    groups.add((writers, parents) if writers and parents else (u,))
            excess_anchors = max(0, len(groups) - max_anchors_comfort)
            dilution_factor = max(0.15, 1.0 - dilution_slope * excess_anchors)
            shard_conv = raw_conv * dilution_factor
            has_multiple_steps = any(reverse_adj.get(u) and forward_adj.get(u) for u in active_nodes)
            eff_active = max(float(n_active), float(shard.get("effective_core_units", n_active)))
            if has_multiple_steps and eff_active > table_limit:
                shard_conv *= table_limit / eff_active

            # 2. Build non-hub undirected connectivity graph on active_nodes
            undir_adj: dict[str, set[str]] = defaultdict(set)
            business_nodes = active_set - hubs
            for u in business_nodes:
                for v in forward_adj.get(u, set()) & business_nodes:
                    undir_adj[u].add(v)
                    undir_adj[v].add(u)

            # Shared non-hub input or the very same logical operation is flow
            # evidence. Merely sharing a file/family is not connectivity.
            by_shared_token: dict[str, list[str]] = defaultdict(list)
            for u in business_nodes:
                p_u = profiles[u]
                for up_id in p_u["represented_upstream_node_ids"]:
                    if up_id in non_hub_upstreams:
                        by_shared_token[f"up:{up_id}"].append(u)
                for luid in p_u["transformation_logical_unit_ids"]:
                    by_shared_token[f"unit:{luid}"].append(u)

            for group_nodes in by_shared_token.values():
                if len(group_nodes) > 1:
                    first = group_nodes[0]
                    for other in group_nodes[1:]:
                        undir_adj[first].add(other)
                        undir_adj[other].add(first)

            # Find largest connected component in `undir_adj`
            visited: set[str] = set()
            max_comp_size = 0
            comp_count = 0
            for u in business_nodes:
                if u in visited:
                    continue
                comp_count += 1
                comp_q = deque([u])
                visited.add(u)
                c_size = 0
                while comp_q:
                    curr = comp_q.popleft()
                    c_size += 1
                    for nxt in undir_adj.get(curr, ()):
                        if nxt not in visited:
                            visited.add(nxt)
                            comp_q.append(nxt)
                max_comp_size = max(max_comp_size, c_size)

            shard_conn = max_comp_size / len(business_nodes) if business_nodes else 1.0
            # Penalize shards that pack multiple disconnected components with no non-hub link
            # A flat, repeated export job may still be convenient to process as
            # one batch. Report that separately; it does not create graph edges.
            batch_jobs=set(); flat_batch=not internal_edge_count
            for u in business_nodes:
                operations=[partition_view['lu_by_id'][lu] for lu in profiles[u]['transformation_logical_unit_ids']]
                if len(operations)!=1 or not operations[0]['canonical_read_tables']:
                    flat_batch=False;continue
                op=operations[0]
                batch_jobs.add((tuple(op['family_ids']),op['source_version_id'],tuple(op['op_types'])))
            flat_batch=flat_batch and len(batch_jobs)==1
            if comp_count > 1 and len(primary_anchors_in_shard) > 1 and not flat_batch:
                shard_conv *= shard_conn

            # 3. DAG acyclicity inside the shard
            cycle_edges = _tarjan_scc_cycle_edges(active_nodes, forward_adj)
            shard_dag = 1.0 - (cycle_edges / max(1, internal_edge_count))

            weighted_conv_sum += shard_conv * n_active
            weighted_conn_sum += shard_conn * n_active
            weighted_dag_sum += shard_dag * n_active
            total_weight_nodes += n_active

            per_shard_diagnostics.append({
                "shard_id": sid,
                "active_core_count": n_active,
                "pipeline_member_count": len(shard.get("pipeline_member_ids", [])),
                "effective_core_units": shard.get("effective_core_units", float(n_active)),
                "primary_anchor_count": len(primary_anchors_in_shard),
                "cohesive_anchor_groups": len(groups),
                "excluded_produced_hubs": sorted(active_set & hubs),
                "internal_lineage_edges": internal_edge_count,
                "non_hub_component_count": comp_count,
                "parallel_batch_work_convenience": bool(flat_batch and n_active>1),
                "connectivity_basis": "lineage_shared_nonhub_input_or_same_operation_not_family",
                "anchor_convergence": round(shard_conv, 4),
                "non_hub_connectedness": round(shard_conn, 4),
                "dag_acyclicity": round(shard_dag, 4),
            })

        overall_conv = weighted_conv_sum / max(1, total_weight_nodes)
        overall_conn = weighted_conn_sum / max(1, total_weight_nodes)
        overall_dag = weighted_dag_sum / max(1, total_weight_nodes)

        # 4. Internal step closure ratio (table-level internal_chain_node + intra-file logical unit step edges)
        internal_nodes = [
            lid for lid, p in profiles.items()
            if p["is_core_target"] and p["role_tier"] == "internal_chain_node"
        ]
        chain_links_total = 0
        chain_links_closed = 0
        for lid in internal_nodes:
            u_owners = set(owners_by_lid.get(lid, ()))
            neighbors = set(profiles[lid]["core_upstream_node_ids"]) | set(profiles[lid]["core_downstream_node_ids"])
            for nb in neighbors:
                chain_links_total += 1
                if u_owners & set(owners_by_lid.get(nb, ())):
                    chain_links_closed += 1
        table_chain_closure = (
            chain_links_closed / chain_links_total if chain_links_total > 0 else 1.0
        )

        lu_owners: dict[str, set[str]] = defaultdict(set)
        for shard in partition_view["shards"]:
            sid = shard["shard_id"]
            for luid in shard["routed_logical_unit_ids"]:
                lu_owners[luid].add(sid)

        step_edges = partition_view["intra_file_step_edges"]
        active_step_edges = 0
        closed_step_edges = 0
        for edge in step_edges:
            u_lu = edge["from_logical_unit_id"]
            v_lu = edge["to_logical_unit_id"]
            if lu_owners.get(u_lu) and lu_owners.get(v_lu):
                active_step_edges += 1
                if lu_owners[u_lu] & lu_owners[v_lu] or (u_lu, v_lu) in credited_steps:
                    closed_step_edges += 1
        lu_step_closure = (
            closed_step_edges / active_step_edges if active_step_edges > 0 else 1.0
        )

        overall_closure = 0.5 * table_chain_closure + 0.5 * lu_step_closure

        w_sum = max(1e-9, w_conv + w_clos + w_conn + w_dag)
        d1_score = (
            w_conv * overall_conv
            + w_clos * overall_closure
            + w_conn * overall_conn
            + w_dag * overall_dag
        ) / w_sum

        return {
            "dimension_id": self.dimension_id,
            "is_intrinsic": self.is_intrinsic,
            "status": "evaluated",
            "score": round(d1_score, 6),
            "sub_metrics": {
                "anchor_convergence_ratio": round(overall_conv, 6),
                "internal_step_closure_ratio": round(overall_closure, 6),
                "table_internal_chain_closure": round(table_chain_closure, 6),
                "logical_unit_intra_file_step_closure": round(lu_step_closure, 6),
                "credited_stage_handoffs": len(credited_steps),
                "non_hub_connectedness": round(overall_conn, 6),
                "dag_acyclicity_score": round(overall_dag, 6),
            },
            "per_shard_diagnostics": per_shard_diagnostics,
        }
