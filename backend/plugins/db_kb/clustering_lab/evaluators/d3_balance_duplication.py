"""Dimension D3 Subsystem: Workload Balance & Inter-Shard Duplication Soft Metrics
(`D3_balance_and_duplication`).

Uses comfort-zone hinge functions so partitions within healthy operational bounds receive
full credit (1.0) without forcing artificial equal-sized buckets, while penalizing:
1. Extreme shard count or per-shard table/unit/character overload;
2. Excessive non-anchor singleton shards or giant super-shards (Gini & largest share);
3. Excessive inter-shard duplication of `table_transformation` SQL logical units,
   script families, and specific documents (exempting `ddl_definition`, `routine_definition`,
   and `query_or_check` units).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .base import DimensionEvaluator, comfort_hinge_score


def _duplication_rate(lists_per_shard: list[list[str]]) -> float:
    total_refs = sum(len(items) for items in lists_per_shard)
    unique_refs = len({item for items in lists_per_shard for item in items})
    if unique_refs == 0:
        return 0.0
    return max(0.0, (total_refs - unique_refs) / unique_refs)


def _gini(values: list[ int | float ]) -> float:
    non_neg = sorted(max(0.0, float(v)) for v in values)
    n = len(non_neg)
    total = sum(non_neg)
    if n <= 1 or total <= 0:
        return 0.0
    weighted_sum = sum((i + 1) * val for i, val in enumerate(non_neg))
    return max(0.0, (2.0 * weighted_sum) / (n * total) - (n + 1.0) / n)


class D3BalanceDuplicationEvaluator(DimensionEvaluator):
    """Intrinsic evaluator for shard size/balance comfort zones and stratified duplication."""

    dimension_id = "D3_balance_and_duplication"
    is_intrinsic = True

    def evaluate(
        self,
        partition_view: dict[str, Any],
        context: dict[str, Any],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        d3_cfg = config.get("size_and_duplication_soft_metrics", {})
        shards = partition_view["shards"]
        shard_count = len(shards)
        n_active_total = len(partition_view["active_core_lids"])
        profiles = partition_view["profiles_by_lid"]

        if shard_count == 0:
            return {
                "dimension_id": self.dimension_id,
                "is_intrinsic": self.is_intrinsic,
                "status": "evaluated",
                "score": 0.0,
                "sub_metrics": {},
            }

        # 1. Shard count & per-shard capacity comfort scores
        cnt_cfg = d3_cfg.get("shard_count_comfort_zone", {})
        target_range = cnt_cfg.get("target_range", [12, 28])
        if n_active_total >= 30:
            low_k, high_k = float(target_range[0]), float(target_range[1])
        else:
            # Proportional comfort range for small synthetic cases
            low_k = max(1.0, round(n_active_total * 0.15))
            high_k = max(low_k + 1.0, round(n_active_total * 0.65))

        shard_count_score = comfort_hinge_score(shard_count, low_k, high_k)

        tbl_cfg = d3_cfg.get("per_shard_active_core_tables", {})
        lu_cfg = d3_cfg.get("per_shard_transformation_logical_units", {})
        chr_cfg = d3_cfg.get("per_shard_evidence_chars", {})

        min_tbl = float(tbl_cfg.get("min_comfort", 2)) if n_active_total >= 10 else 1.0
        max_tbl = float(tbl_cfg.get("max_comfort", 15))
        min_lu = float(lu_cfg.get("min_comfort", 3)) if n_active_total >= 10 else 1.0
        max_lu = float(lu_cfg.get("max_comfort", 65))
        min_chr = float(chr_cfg.get("min_comfort", 1500)) if n_active_total >= 10 else 50.0
        max_chr = float(chr_cfg.get("max_comfort", 120000))
        hard_cap_chr = float(chr_cfg.get("hard_cap_warning", 200000))

        tbl_scores = []
        lu_scores = []
        chr_scores = []
        non_anchor_singletons = 0
        active_counts = []
        effective_units_list = []
        char_counts = []
        overloads = []

        for s in shards:
            a_ids = s["active_core_member_ids"]
            pipe_ids = s.get("pipeline_member_ids", [])
            n_a = len(a_ids)
            eff_units = float(s.get("effective_core_units", n_a))
            active_counts.append(n_a)
            effective_units_list.append(eff_units)
            char_counts.append(int(s["total_evidence_chars"]))
            members = set(a_ids)
            transforms = s['transformation_logical_unit_ids']
            writers = {fid for uid in transforms for fid in partition_view['lu_by_id'][uid]['family_ids']}
            causes = []
            if len(transforms) > max_lu and len(writers) > 1:
                causes.append('multi_family_unit_overload')
            if eff_units > max_tbl and any(
                members.intersection(profiles[u]['core_upstream_node_ids'])
                and members.intersection(profiles[u]['core_downstream_node_ids']) for u in members
            ):
                causes.append('multi_stage_table_overload')
            if s["total_evidence_chars"] > hard_cap_chr or (
                s["total_evidence_chars"] > max_chr and eff_units > max_tbl
            ):
                causes.append('evidence_char_overload')
            if causes:
                overloads.append({
                    'shard_id': s['shard_id'],
                    'causes': causes,
                    'active_tables': n_a,
                    'pipeline_nodes': len(pipe_ids),
                    'effective_core_units': eff_units,
                    'writing_families': len(writers),
                    'transformation_units': len(transforms),
                    'total_evidence_chars': int(s['total_evidence_chars']),
                })

            # Check if a 1-table shard is a standalone independent outcome anchor or a macro temp_pipeline shard
            is_standalone_single_anchor = bool(pipe_ids) or (
                n_a == 1
                and profiles[a_ids[0]]["is_outcome_anchor_candidate"]
                and len(profiles[a_ids[0]]["core_upstream_node_ids"]) == 0
                and len(profiles[a_ids[0]]["core_downstream_node_ids"]) == 0
            )
            if n_a <= 1 and not is_standalone_single_anchor:
                non_anchor_singletons += 1

            eff_min_tbl = 1.0 if is_standalone_single_anchor else min_tbl
            tbl_scores.append(comfort_hinge_score(eff_units, eff_min_tbl, max_tbl))
            lu_scores.append(
                comfort_hinge_score(len(s["transformation_logical_unit_ids"]), min_lu, max_lu)
            )
            chr_scores.append(
                comfort_hinge_score(s["total_evidence_chars"], min_chr, max_chr)
            )

        max_shard_chars = max(char_counts) if char_counts else 0
        peak_chr_comfort = comfort_hinge_score(
            max_shard_chars, None, hard_cap_chr, scale_high=hard_cap_chr
        )
        avg_tbl_comfort = sum(tbl_scores) / shard_count
        avg_lu_comfort = sum(lu_scores) / shard_count
        avg_chr_comfort = 0.65 * (sum(chr_scores) / shard_count) + 0.35 * peak_chr_comfort
        capacity_comfort_score = (
            0.30 * shard_count_score
            + 0.30 * avg_tbl_comfort
            + 0.25 * avg_lu_comfort
            + 0.15 * avg_chr_comfort
        )

        # 2. Tail distribution balance
        tail_cfg = d3_cfg.get("tail_distribution", {})
        max_sing_comfort = float(tail_cfg.get("max_non_anchor_singleton_ratio_comfort", 0.15))
        max_share_comfort = float(tail_cfg.get("max_largest_shard_core_share_comfort", 0.18))
        if n_active_total < 20:
            max_share_comfort = max(max_share_comfort, 0.60)
        max_gini_comfort = float(tail_cfg.get("max_gini_coefficient_comfort", 0.48))

        non_anchor_singleton_ratio = non_anchor_singletons / shard_count
        total_eff_units = max(1.0, sum(effective_units_list))
        total_chars = sum(char_counts)
        unit_share = max(effective_units_list) / total_eff_units if effective_units_list else 0.0
        char_share = (max(char_counts) / total_chars) if total_chars > 0 else 0.0
        largest_core_share = max(unit_share, char_share)
        gini_val = (
            0.5 * _gini(effective_units_list) + 0.5 * _gini(char_counts)
            if total_chars > 0
            else _gini(effective_units_list)
        )

        sing_score = comfort_hinge_score(
            non_anchor_singleton_ratio, None, max_sing_comfort, scale_high=0.35
        )
        share_score = comfort_hinge_score(
            largest_core_share, None, max_share_comfort, scale_high=0.25
        )
        gini_score = comfort_hinge_score(
            gini_val, None, max_gini_comfort, scale_high=0.30
        )
        tail_balance_score = (
            0.40 * sing_score + 0.35 * share_score + 0.25 * gini_score
        )

        # 3. Stratified Inter-Shard Duplication Soft Penalty
        dup_cfg = d3_cfg.get("duplication_policy", {})
        trans_dup_max = float(dup_cfg.get("transformation_logical_unit_dup_comfort_max", 0.15))
        trans_dup_power = float(dup_cfg.get("transformation_logical_unit_dup_penalty_power", 1.5))
        fam_dup_max = float(dup_cfg.get("script_family_dup_comfort_max", 0.28))
        doc_dup_max = float(dup_cfg.get("specific_document_dup_comfort_max", 0.30))

        trans_lu_dup = _duplication_rate([s["transformation_logical_unit_ids"] for s in shards])
        whole_fam_lu_dup = _duplication_rate([s["whole_family_logical_unit_ids"] for s in shards])
        fam_dup = _duplication_rate([s["family_ids"] for s in shards])
        # A shared file is not repeated work when all its transformation units
        # are demonstrably routed once, to disjoint subsets of the consumers.
        slices = defaultdict(list)
        all_units = defaultdict(set)
        for uid, lu in partition_view['lu_by_id'].items():
            if lu['unit_type'] == 'table_transformation':
                for fid in lu['family_ids']:
                    all_units[fid].add(uid)
        for shard in shards:
            for fid in shard['family_ids']:
                slices[fid].append(all_units[fid].intersection(shard['transformation_logical_unit_ids']))
        exempt = {fid for fid, parts in slices.items()
                  if len(parts) > 1 and all(parts) and set.union(*parts) == all_units[fid]
                  and sum(map(len, parts)) == len(all_units[fid])}
        effective_family_dup = max(0.0, fam_dup - sum(len(slices[f]) - 1 for f in exempt) / max(1, len(slices)))
        doc_dup = _duplication_rate([s["document_ids"] for s in shards])

        # Exempt SQL logical unit types (tracked for diagnostic visibility only)
        ddl_lu_dup = _duplication_rate([s["ddl_logical_unit_ids"] for s in shards])
        routine_lu_dup = _duplication_rate([s["routine_logical_unit_ids"] for s in shards])
        query_lu_dup = _duplication_rate([s["query_logical_unit_ids"] for s in shards])

        trans_dup_score = comfort_hinge_score(
            trans_lu_dup, None, trans_dup_max, power=trans_dup_power, scale_high=0.45
        )
        fam_dup_score = comfort_hinge_score(
            effective_family_dup, None, fam_dup_max, scale_high=0.50
        )
        doc_dup_score = comfort_hinge_score(
            doc_dup, None, doc_dup_max, scale_high=0.60
        )
        duplication_comfort_score = (
            0.55 * trans_dup_score + 0.25 * fam_dup_score + 0.20 * doc_dup_score
        )

        d3_score = (
            0.35 * capacity_comfort_score
            + 0.25 * tail_balance_score
            + 0.40 * duplication_comfort_score
        )

        return {
            "dimension_id": self.dimension_id,
            "is_intrinsic": self.is_intrinsic,
            "status": "evaluated",
            "score": round(d3_score, 6),
            "sub_metrics": {
                "capacity_comfort_score": round(capacity_comfort_score, 6),
                "shard_count": shard_count,
                "shard_count_comfort_score": round(shard_count_score, 6),
                "per_shard_table_comfort_score": round(avg_tbl_comfort, 6),
                "per_shard_transform_unit_comfort_score": round(avg_lu_comfort, 6),
                "per_shard_chars_comfort_score": round(avg_chr_comfort, 6),
                "peak_shard_chars_comfort_score": round(peak_chr_comfort, 6),
                "max_shard_evidence_chars": max_shard_chars,
                "tail_balance_score": round(tail_balance_score, 6),
                "non_anchor_singleton_ratio": round(non_anchor_singleton_ratio, 6),
                "largest_shard_core_share": round(largest_core_share, 6),
                "active_core_gini_coefficient": round(gini_val, 6),
                "duplication_comfort_score": round(duplication_comfort_score, 6),
                "transformation_logical_unit_dup_rate": round(trans_lu_dup, 6),
                "whole_family_logical_unit_dup_rate_baseline": round(whole_fam_lu_dup, 6),
                "script_family_dup_rate": round(fam_dup, 6),
                "effective_script_family_dup_rate": round(effective_family_dup, 6),
                "document_dup_rate": round(doc_dup, 6),
                "exempt_ddl_logical_unit_dup_rate": round(ddl_lu_dup, 6),
                "exempt_routine_logical_unit_dup_rate": round(routine_lu_dup, 6),
                "exempt_query_logical_unit_dup_rate": round(query_lu_dup, 6),
            },
            "per_shard_diagnostics": overloads,
            "disjointly_routed_family_ids": sorted(exempt),
        }
