"""Dimension D2 Subsystem: Inter-Shard Boundary & Interface Clarity (`D2_boundary_interface`).

Evaluates the quality of boundaries between Shards:
1. `weighted_lineage_cut_cleanliness`: penalizes cutting tight single-family lineage chains
   across different shards while allowing clean stage cuts at cross-family interface anchors.
2. `interface_table_explicitness`: measures whether cross-shard upstream boundary tables
   are true cross-family/documented interface tables with explicit schema or doc support.
3. `quotient_dag_acyclicity`: measures whether the shard-level quotient graph forms a
   clean waterfall DAG without bidirectional coupling cycles.
"""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from typing import Any

from .base import DimensionEvaluator
from .boundaries import produced_hubs, stage_handoffs
from .d1_dataflow import _tarjan_scc_cycle_edges


class D2BoundaryInterfaceEvaluator(DimensionEvaluator):
    """Intrinsic evaluator for inter-shard boundary cleanliness and quotient DAG structure."""

    dimension_id = "D2_boundary_interface"
    is_intrinsic = True

    def evaluate(
        self,
        partition_view: dict[str, Any],
        context: dict[str, Any],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        d2_cfg = config.get("boundary_interface_clarity", {})
        weights = d2_cfg.get("weights", {})
        w_cut = float(weights.get("weighted_lineage_cut_cleanliness", 0.40))
        w_iface = float(weights.get("interface_table_explicitness", 0.35))
        w_qdag = float(weights.get("quotient_dag_acyclicity", 0.25))

        exempt_tiers = set(
            d2_cfg.get(
                "exempt_from_cut_penalty_tiers",
                [
                    "global_hub_upstream",
                    "domain_specific_upstream",
                    "shared_outcome_or_mart_anchor",
                    "stage_interface_anchor",
                ],
            )
        )

        profiles = partition_view["profiles_by_lid"]
        owners_by_lid = partition_view["owners_by_lid"]
        hubs = produced_hubs(partition_view, config)
        handoffs = {(via, sa, sb) for _, _, via, sa, sb in stage_handoffs(partition_view, config)}
        core_edges = [
            e for e in partition_view["directed_lineage_edges"]
            if e["is_core_to_core"]
        ]

        total_core_edges = len(core_edges)
        internal_edges = 0
        cross_shard_edges = 0
        unexpected_tight_cuts = 0.0
        explicit_interface_cuts = 0
        hub_cuts = 0
        business_cut_shards = set()

        quotient_adj: dict[str, set[str]] = defaultdict(set)
        cut_diagnostics: list[dict[str, Any]] = []

        for edge in core_edges:
            u = edge["from_logical_node_id"]
            v = edge["to_logical_node_id"]
            u_owners = set(owners_by_lid.get(u, ()))
            v_owners = set(owners_by_lid.get(v, ()))
            if not u_owners or not v_owners:
                continue
            if u_owners & v_owners:
                internal_edges += 1
                continue

            cross_shard_edges += 1
            for sa in u_owners:
                for sb in v_owners:
                    if sa != sb:
                        quotient_adj[sa].add(sb)

            p_u = profiles[u]
            p_v = profiles[v]
            if u in hubs:
                hub_cuts += 1
                continue
            business_cut_shards.update(u_owners | v_owners)
            is_cross_family_boundary = bool(p_u["external_reader_family_ids"]) and not (
                set(p_u["written_by_family_ids"]) & set(p_v["written_by_family_ids"])
            )
            is_pipe_boundary = (
                p_u.get("object_kind") == "temp_pipeline"
                and bool((p_u.get("pipeline_meta") or {}).get("output_steps") or (p_u.get("pipeline_meta") or {}).get("structure_fingerprint"))
            )
            has_interface_spec = (
                p_u["doc_mention_count"] > 0
                or (p_u["field_count"] > 0 and len(p_u["transformation_logical_unit_ids"]) == 1)
                or is_pipe_boundary
            )
            is_clean_stage_anchor = (
                (p_u["role_tier"] in exempt_tiers and is_cross_family_boundary)
                or any((u, sa, sb) in handoffs for sa in u_owners for sb in v_owners)
            )

            if is_clean_stage_anchor:
                unexpected_tight_cuts += 0.20
            else:
                unexpected_tight_cuts += 1.0

            if has_interface_spec:
                explicit_interface_cuts += 1

            if len(cut_diagnostics) < 25:
                cut_diagnostics.append({
                    "from_table": p_u["canonical_name"],
                    "to_table": p_v["canonical_name"],
                    "from_tier": p_u["role_tier"],
                    "is_cross_family_boundary": is_cross_family_boundary,
                    "has_interface_spec": has_interface_spec,
                })

        cut_cleanliness = (
            max(0.0, 1.0 - (unexpected_tight_cuts / total_core_edges))
            if total_core_edges > 0
            else 1.0
        )
        business_cuts = cross_shard_edges - hub_cuts
        interface_explicitness = explicit_interface_cuts / business_cuts if business_cuts else 1.0
        table_limit = config.get('size_and_duplication_soft_metrics', {}).get('per_shard_active_core_tables', {}).get('max_comfort', 15)
        uncut_overload = []
        for shard in partition_view['shards']:
            if shard['shard_id'] in business_cut_shards:
                continue
            members = set(shard['active_core_member_ids'])
            eff_load = max(float(len(members)), float(shard.get('effective_core_units', len(members))))
            if eff_load > table_limit and any(
                members.intersection(profiles[u]['core_upstream_node_ids'])
                and members.intersection(profiles[u]['core_downstream_node_ids']) for u in members
            ):
                uncut_overload.append(shard['shard_id'])
                interface_explicitness = min(interface_explicitness, table_limit / eff_load)

        # Quotient graph acyclicity (bidirectional shard pairs + cycle ratio)
        connected_pairs = 0
        bidirectional_pairs = 0
        shard_ids = [s["shard_id"] for s in partition_view["shards"]]
        for sa, sb in combinations(shard_ids, 2):
            ab = sb in quotient_adj.get(sa, ())
            ba = sa in quotient_adj.get(sb, ())
            if ab or ba:
                connected_pairs += 1
                if ab and ba:
                    bidirectional_pairs += 1

        quotient_edges=sum(len(v) for v in quotient_adj.values())
        cycle_edges=_tarjan_scc_cycle_edges(shard_ids,quotient_adj)
        quotient_acyclicity=1.0-cycle_edges/max(1,quotient_edges)
        # A concrete closed walk, rather than only a pairwise cycle count.
        witnesses=[]
        def visit(node,path):
            if node in path:
                witnesses.append(path[path.index(node):]+[node]);return True
            if node in visited:return False
            visited.add(node)
            return any(visit(child,path+[node]) for child in sorted(quotient_adj[node]))
        visited=set()
        for sid in sorted(shard_ids):
            if visit(sid,[]):break

        w_sum = max(1e-9, w_cut + w_iface + w_qdag)
        d2_score = (
            w_cut * cut_cleanliness
            + w_iface * interface_explicitness
            + w_qdag * quotient_acyclicity
        ) / w_sum

        return {
            "dimension_id": self.dimension_id,
            "is_intrinsic": self.is_intrinsic,
            "status": "evaluated",
            "score": round(d2_score, 6),
            "sub_metrics": {
                "weighted_lineage_cut_cleanliness": round(cut_cleanliness, 6),
                "interface_table_explicitness": round(interface_explicitness, 6),
                "quotient_dag_acyclicity": round(quotient_acyclicity, 6),
                "total_core_lineage_edges": total_core_edges,
                "internal_core_lineage_edges": internal_edges,
                "cross_shard_core_lineage_edges": cross_shard_edges,
                "produced_hub_readonly_cuts": hub_cuts,
                "uncut_overloaded_shards": uncut_overload,
                "connected_shard_pairs": connected_pairs,
                "bidirectional_shard_pairs": bidirectional_pairs,
                "quotient_directed_edges": quotient_edges,
                "quotient_cycle_edges": cycle_edges,
            },
            "sample_cut_diagnostics": cut_diagnostics,
            "quotient_cycle_witnesses": witnesses,
        }
