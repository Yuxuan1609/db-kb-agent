"""Dimension D4 Subsystem: Optional Extrinsic Calibration & Reference Alignment
(`D4_concordance_and_reference`).

IMPORTANT SCOPE BOUNDARY:
- This dimension is strictly OPTIONAL and EXTRINSIC (`is_intrinsic = False`).
- It is only active when manual pair judgments (`judgments`) or the curated external
  reference mapping (`external_reference`, e.g., `To-send-整理成果`) are supplied in `context`.
- In general production domains where no pre-existing reference pack or manual calibration
  cards exist, `is_available(context)` returns `False`, and the Ranking engine automatically
  evaluates and ranks candidates using the universal intrinsic dimensions (D1, D2, D3).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .base import DimensionEvaluator


def _harmonic_purity_completeness(
    shards_items_labels: list[list[list[str]]],
) -> tuple[float, float, float]:
    """Compute weighted Purity, inverse-fragmentation Completeness, and their harmonic mean (F1).

    Each shard is a list of items, and each item has a list of reference category codes.
    Multi-label items count as matching a shard's dominant category if their label set
    intersects the shard's top-1 (or tied/co-occurring top-2) category.
    """
    shard_purities: list[tuple[int, float]] = []
    label_to_shard_counts: dict[str, Counter[int]] = defaultdict(Counter)

    for s_idx, items in enumerate(shards_items_labels):
        labeled_items = [lbls for lbls in items if lbls]
        if not labeled_items:
            continue
        label_freq: Counter[str] = Counter(c for lbls in labeled_items for c in lbls)
        top_labels = [lbl for lbl, _ in label_freq.most_common(2)]
        primary_set = set(top_labels[:1])
        # If many items in this shard are inherently dual-labeled with the same pair, allow top-2
        dual_items = sum(1 for lbls in labeled_items if len(set(lbls) & set(top_labels)) == 2)
        allowed_set = set(top_labels) if dual_items >= max(1, len(labeled_items) // 3) else primary_set

        matched = sum(1 for lbls in labeled_items if set(lbls) & allowed_set)
        shard_purities.append((len(labeled_items), matched / len(labeled_items)))

        for lbls in labeled_items:
            for c in lbls:
                label_to_shard_counts[c][s_idx] += 1

    if not shard_purities:
        return 1.0, 1.0, 1.0

    total_weight = sum(w for w, _ in shard_purities)
    purity = sum(w * p for w, p in shard_purities) / max(1, total_weight)

    # Completeness: for each reference category, what share of its items reside in its top-3 shards
    completeness_scores: list[tuple[int, float]] = []
    for _lbl, s_counter in label_to_shard_counts.items():
        total_lbl = sum(s_counter.values())
        top3_lbl = sum(cnt for _, cnt in s_counter.most_common(3))
        completeness_scores.append((total_lbl, top3_lbl / max(1, total_lbl)))

    total_lbl_weight = sum(w for w, _ in completeness_scores)
    completeness = (
        sum(w * c for w, c in completeness_scores) / max(1, total_lbl_weight)
        if total_lbl_weight > 0
        else 1.0
    )
    f1 = (2.0 * purity * completeness) / max(1e-9, purity + completeness)
    return purity, completeness, f1


class D4ExternalCalibrationEvaluator(DimensionEvaluator):
    """Extrinsic, optional evaluator for manual pair judgments and reference pack alignment."""

    dimension_id = "D4_concordance_and_reference"
    is_intrinsic = False

    def is_available(self, context: dict[str, Any]) -> bool:
        has_judgments = bool(context.get("judgments") and context["judgments"].get("pairs"))
        ext_ref = context.get("external_reference") or (
            context.get("phase1_bundle", {}).get("external_reference")
            if isinstance(context.get("phase1_bundle"), dict)
            else None
        )
        return bool(has_judgments or ext_ref)

    def evaluate(
        self,
        partition_view: dict[str, Any],
        context: dict[str, Any],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.is_available(context):
            return {
                "dimension_id": self.dimension_id,
                "is_intrinsic": self.is_intrinsic,
                "status": "skipped_no_external_reference",
                "score": None,
                "sub_metrics": {},
            }

        d4_cfg = config.get("concordance_and_robustness", {})
        judg_cfg = d4_cfg.get("pilot_pair_judgments", {})
        ref_cfg = d4_cfg.get("external_reference_alignment", {})

        w_judg = float(judg_cfg.get("weight_in_d4", 0.45))
        w_biz = float(ref_cfg.get("weight_business_scenario_purity_nmi", 0.35))
        w_proc = float(ref_cfg.get("weight_processing_stage_cohesion", 0.20))

        native_to_lid = partition_view["native_to_lid"]
        owners_by_lid = partition_view["owners_by_lid"]

        active_components: list[tuple[float, float]] = []
        sub_metrics: dict[str, Any] = {}

        # 1. Pairwise calibration judgments (if present)
        judgments = context.get("judgments")
        if judgments and judgments.get("pairs"):
            pairs = judgments["pairs"]
            matched_pairs = 0
            together_total = 0
            together_hit = 0
            separate_total = 0
            separate_hit = 0
            evaluated_pairs = 0

            for pair in pairs:
                left_lid = native_to_lid.get(pair["left"], pair["left"])
                right_lid = native_to_lid.get(pair["right"], pair["right"])
                l_owners = set(owners_by_lid.get(left_lid, ()))
                r_owners = set(owners_by_lid.get(right_lid, ()))
                if not l_owners and not r_owners:
                    continue
                evaluated_pairs += 1
                same_shard = bool(l_owners & r_owners)
                expected = pair["expected"]
                if expected == "together":
                    together_total += 1
                    if same_shard:
                        together_hit += 1
                        matched_pairs += 1
                elif expected == "separate":
                    separate_total += 1
                    if not same_shard:
                        separate_hit += 1
                        matched_pairs += 1

            concordance = matched_pairs / max(1, evaluated_pairs)
            sub_metrics["pilot_pair_concordance"] = round(concordance, 6)
            sub_metrics["pilot_together_recall"] = round(
                together_hit / max(1, together_total), 6
            )
            sub_metrics["pilot_separate_specificity"] = round(
                separate_hit / max(1, separate_total), 6
            )
            sub_metrics["pilot_evaluated_pair_count"] = evaluated_pairs
            active_components.append((w_judg, concordance))

        # 2. External reference mapping (`To-send-整理成果` read-only adapter, if present)
        ext_ref = context.get("external_reference") or (
            context.get("phase1_bundle", {}).get("external_reference")
            if isinstance(context.get("phase1_bundle"), dict)
            else None
        )
        if ext_ref:
            tbl_ref = ext_ref.get("logical_tables", {})
            lu_ref = ext_ref.get("sql_logical_units", {})

            shards_biz_labels: list[list[list[str]]] = []
            shards_proc_labels: list[list[list[str]]] = []

            for shard in partition_view["shards"]:
                s_biz: list[list[str]] = []
                s_proc: list[list[str]] = []
                for lid in shard["active_core_member_ids"]:
                    t_info = tbl_ref.get(lid)
                    if t_info:
                        s_biz.append(t_info.get("dim1_specific", []))
                        s_proc.append(t_info.get("dim2_core", []))
                for luid in shard["transformation_logical_unit_ids"]:
                    u_info = lu_ref.get(luid)
                    if u_info:
                        s_biz.append(u_info.get("dim1_specific", []))
                        s_proc.append(u_info.get("dim2_core", []))
                shards_biz_labels.append(s_biz)
                shards_proc_labels.append(s_proc)

            biz_purity, biz_comp, biz_f1 = _harmonic_purity_completeness(shards_biz_labels)
            proc_purity, proc_comp, proc_f1 = _harmonic_purity_completeness(shards_proc_labels)

            sub_metrics["business_scenario_purity"] = round(biz_purity, 6)
            sub_metrics["business_scenario_completeness"] = round(biz_comp, 6)
            sub_metrics["business_scenario_f1"] = round(biz_f1, 6)
            sub_metrics["processing_stage_purity"] = round(proc_purity, 6)
            sub_metrics["processing_stage_completeness"] = round(proc_comp, 6)
            sub_metrics["processing_stage_f1"] = round(proc_f1, 6)

            active_components.append((w_biz, biz_f1))
            active_components.append((w_proc, proc_f1))

        total_w = sum(w for w, _ in active_components)
        d4_score = sum(w * val for w, val in active_components) / max(1e-9, total_w)

        return {
            "dimension_id": self.dimension_id,
            "is_intrinsic": self.is_intrinsic,
            "status": "evaluated",
            "score": round(d4_score, 6),
            "sub_metrics": sub_metrics,
        }
