"""Multi-Algorithm & Variant Evaluation and Ranking Engine (`pareto_plus_borda_median_rank`).

Orchestrates the pluggable D1-D4 dimension evaluators, dynamically adapts active dimensions
when extrinsic reference data (D4) is absent (general domain mode), and ranks candidate
algorithm variants via Hard Gates -> epsilon-tolerant ordinal ranks -> Pareto frontier
tiers -> weighted Borda & minimax worst-dimension rank tie-breaking.
"""
from __future__ import annotations

import statistics
from typing import Any

from .base import (
    DimensionEvaluator,
    build_partition_view,
    evaluate_hard_gates,
    load_phase2_config,
)
from .d1_dataflow import D1DataflowClarityEvaluator
from .d2_boundary import D2BoundaryInterfaceEvaluator
from .d3_balance_duplication import D3BalanceDuplicationEvaluator
from .d4_external_calibration import D4ExternalCalibrationEvaluator


def default_evaluators() -> dict[str, DimensionEvaluator]:
    """Return the default modular D1-D4 evaluator registry."""
    instances: list[DimensionEvaluator] = [
        D1DataflowClarityEvaluator(),
        D2BoundaryInterfaceEvaluator(),
        D3BalanceDuplicationEvaluator(),
        D4ExternalCalibrationEvaluator(),
    ]
    return {ev.dimension_id: ev for ev in instances}


def compute_epsilon_ranks(
    scores_by_id: dict[str, float],
    *,
    epsilon: float = 0.015,
) -> dict[str, float]:
    """Compute 1-based fractional ordinal ranks (1.0 = highest score) with epsilon tie-clustering.

    Variants whose scores within a cluster differ by at most `epsilon` from the cluster
    leader receive the average rank of that tied group.
    """
    if not scores_by_id:
        return {}
    ordered = sorted(scores_by_id.items(), key=lambda kv: (-kv[1], kv[0]))
    groups: list[list[tuple[str, float]]] = []
    for vid, score in ordered:
        if not groups:
            groups.append([(vid, score)])
            continue
        leader_score = groups[-1][0][1]
        if abs(leader_score - score) <= epsilon + 1e-12:
            groups[-1].append((vid, score))
        else:
            groups.append([(vid, score)])

    ranks: dict[str, float] = {}
    cursor = 1
    for grp in groups:
        k = len(grp)
        avg_rank = cursor + (k - 1) / 2.0
        for vid, _ in grp:
            ranks[vid] = round(avg_rank, 4)
        cursor += k
    return ranks


def compute_pareto_tiers(
    rank_vectors: dict[str, dict[str, float]],
    active_dimensions: list[str],
) -> dict[str, int]:
    """Assign Pareto frontier tiers (1 = non-dominated frontier) over rank vectors (lower is better)."""
    remaining = set(rank_vectors.keys())
    tiers: dict[str, int] = {}
    current_tier = 1

    def dominates(a: str, b: str) -> bool:
        vec_a = rank_vectors[a]
        vec_b = rank_vectors[b]
        all_le = all(vec_a[d] <= vec_b[d] for d in active_dimensions)
        strictly_lt = any(vec_a[d] < vec_b[d] for d in active_dimensions)
        return all_le and strictly_lt

    while remaining:
        frontier = {
            cand for cand in remaining
            if not any(dominates(other, cand) for other in remaining if other != cand)
        }
        if not frontier:
            frontier = set(remaining)
        for cand in frontier:
            tiers[cand] = current_tier
        remaining -= frontier
        current_tier += 1

    return tiers


def evaluate_variant(
    variant_id: str,
    result: dict[str, Any],
    *,
    case: dict[str, Any],
    phase1_bundle: dict[str, Any],
    judgments: dict[str, Any] | None = None,
    external_reference: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    evaluators: dict[str, DimensionEvaluator] | None = None,
    include_extrinsic: bool = True,
    operational_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a single clustering variant across Hard Gates and modular dimensions D1-D4."""
    resolved_cfg = load_phase2_config(config)
    ev_registry = evaluators if evaluators is not None else default_evaluators()
    enabled_ids = resolved_cfg.get("ranking_protocol", {}).get(
        "enabled_evaluators", list(ev_registry.keys())
    )

    ext_ref = (
        external_reference
        if external_reference is not None
        else phase1_bundle.get("external_reference")
    )
    context = {
        "case": case,
        "phase1_bundle": phase1_bundle,
        "judgments": judgments if include_extrinsic else None,
        "external_reference": ext_ref if include_extrinsic else None,
        "operational_metrics": operational_metrics,
    }

    p_view = build_partition_view(
        case, result, phase1_bundle, operational_metrics=operational_metrics
    )
    gates = evaluate_hard_gates(p_view, resolved_cfg)

    dimensions_out: dict[str, dict[str, Any]] = {}
    for dim_id in enabled_ids:
        ev = ev_registry.get(dim_id)
        if ev is None:
            continue
        if not include_extrinsic and not ev.is_intrinsic:
            dimensions_out[dim_id] = {
                "dimension_id": dim_id,
                "is_intrinsic": ev.is_intrinsic,
                "status": "skipped_extrinsic_disabled",
                "score": None,
                "sub_metrics": {},
            }
            continue
        if not ev.is_available(context):
            dimensions_out[dim_id] = {
                "dimension_id": dim_id,
                "is_intrinsic": ev.is_intrinsic,
                "status": "skipped_unavailable_in_context",
                "score": None,
                "sub_metrics": {},
            }
            continue
        dimensions_out[dim_id] = ev.evaluate(p_view, context, resolved_cfg)

    return {
        "variant_id": variant_id,
        "case_id": case["case_id"],
        "shard_count": p_view["shard_count"],
        "hard_gates": gates,
        "dimensions": dimensions_out,
    }


def rank_variants(
    variants: dict[str, dict[str, Any]] | list[dict[str, Any]],
    *,
    case: dict[str, Any],
    phase1_bundle: dict[str, Any],
    judgments: dict[str, Any] | None = None,
    external_reference: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    evaluators: dict[str, DimensionEvaluator] | None = None,
    include_extrinsic: bool = True,
    source_partitions: dict[str, dict[str, Any]] | None = None,
    operational_reports: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate and rank multiple clustering algorithm variants using Pareto + Borda protocol."""
    resolved_cfg = load_phase2_config(config)
    rank_cfg = resolved_cfg.get("ranking_protocol", {})
    epsilon = float(rank_cfg.get("tie_tolerance_epsilon", 0.015))
    raw_weights = rank_cfg.get("dimension_rank_weights", {})

    if isinstance(variants, dict):
        items = [{"variant_id": k, "result": v} for k, v in variants.items()]
    else:
        items = list(variants)
    if source_partitions is not None and set(source_partitions) != {item['variant_id'] for item in items}:
        raise ValueError('Source partitions must cover exactly the evaluated variants')

    evaluated: list[dict[str, Any]] = []
    for item in items:
        vid = item["variant_id"]
        res = item["result"]
        op_metrics = (
            operational_reports.get(vid)
            if isinstance(operational_reports, dict)
            else item.get("operational_metrics")
        )
        ev_report = evaluate_variant(
            vid,
            res,
            case=case,
            phase1_bundle=phase1_bundle,
            judgments=judgments,
            external_reference=external_reference,
            config=resolved_cfg,
            evaluators=evaluators,
            include_extrinsic=include_extrinsic,
            operational_metrics=op_metrics,
        )
        if source_partitions is not None:
            source = source_partitions[vid]
            source_clusters = source.get('clusters')
            if not isinstance(source_clusters, list):
                raise ValueError('Source partition must contain clusters')
            ids=[c.get('cluster_id') for c in source_clusters]
            members=[n for c in source_clusters for n in c.get('member_ids',[])]
            if len(ids)!=len(set(ids)) or len(members)!=len(set(members)) or any(not c.get('member_ids') for c in source_clusters):
                raise ValueError('Source partition must have unique nonempty clusters and ownership')
            targets = set(case['target_node_ids'])
            projected = {c['cluster_id']: set(c['member_ids']) & targets for c in source_clusters
                         if set(c['member_ids']) & targets}
            actual = {c['cluster_id']: set(c['member_ids']) for c in res['clusters']}
            if projected != actual:
                raise ValueError('Metric projection differs from the source partition')
            count = len(source_clusters)
            ev_report['physical_metric_shard_count'] = ev_report['shard_count']
            ev_report['shard_count'] = count
            ev_report['hard_gates']['source_partition_shard_count'] = count
            if count > resolved_cfg.get('hard_gates', {}).get('max_core_shards', 50):
                ev_report['hard_gates']['violations'].append('source_partition_shard_count_exceeds_limit')
                ev_report['hard_gates']['passed'] = False
        evaluated.append(ev_report)

    qualified = [e for e in evaluated if e["hard_gates"]["passed"]]
    disqualified = [e for e in evaluated if not e["hard_gates"]["passed"]]

    # Determine active dimensions that produced valid numeric scores across qualified variants
    candidate_dims = rank_cfg.get("enabled_evaluators", list(raw_weights.keys()))
    active_dimensions = [
        d for d in candidate_dims
        if qualified and all(
            q["dimensions"].get(d, {}).get("score") is not None for q in qualified
        )
    ]

    # Renormalize weights across active dimensions (auto-handling general domain without D4)
    total_w = sum(float(raw_weights.get(d, 1.0)) for d in active_dimensions) or 1.0
    normalized_weights = {
        d: round(float(raw_weights.get(d, 1.0)) / total_w, 6)
        for d in active_dimensions
    }

    ranks_by_dim: dict[str, dict[str, float]] = {}
    for d in active_dimensions:
        scores_map = {q["variant_id"]: float(q["dimensions"][d]["score"]) for q in qualified}
        ranks_by_dim[d] = compute_epsilon_ranks(scores_map, epsilon=epsilon)

    rank_vectors: dict[str, dict[str, float]] = {
        q["variant_id"]: {d: ranks_by_dim[d][q["variant_id"]] for d in active_dimensions}
        for q in qualified
    }
    pareto_tiers = compute_pareto_tiers(rank_vectors, active_dimensions)

    standings: list[dict[str, Any]] = []
    for q in qualified:
        vid = q["variant_id"]
        r_vec = rank_vectors[vid]
        borda = sum(normalized_weights[d] * r_vec[d] for d in active_dimensions)
        med_rank = statistics.median(r_vec.values()) if r_vec else 1.0
        worst_rank = max(r_vec.values()) if r_vec else 1.0
        trans_dup = (
            q["dimensions"]
            .get("D3_balance_and_duplication", {})
            .get("sub_metrics", {})
            .get("transformation_logical_unit_dup_rate", 0.0)
        )
        standings.append({
            "variant_id": vid,
            "shard_count": q["shard_count"],
            "pareto_tier": pareto_tiers[vid],
            "weighted_borda_rank": round(borda, 4),
            "median_rank": round(med_rank, 4),
            "worst_dimension_rank": round(worst_rank, 4),
            "transformation_logical_unit_dup_rate": round(float(trans_dup), 4),
            "dimension_scores": {
                d: q["dimensions"][d]["score"] for d in active_dimensions
            },
            "dimension_ranks": r_vec,
        })

    standings.sort(
        key=lambda s: (
            s["pareto_tier"],
            s["weighted_borda_rank"],
            s["worst_dimension_rank"],
            s["transformation_logical_unit_dup_rate"],
            s["variant_id"],
        )
    )
    for idx, entry in enumerate(standings, start=1):
        entry["overall_priority_rank"] = idx

    return {
        "case_id": case["case_id"],
        "evaluation_mode": (
            "benchmark_with_extrinsic_D4"
            if "D4_concordance_and_reference" in active_dimensions
            else "intrinsic_only_D1_D2_D3"
        ),
        "active_dimensions": active_dimensions,
        "normalized_dimension_weights": normalized_weights,
        "tie_tolerance_epsilon": epsilon,
        "standings": standings,
        "disqualified": [
            {
                "variant_id": d["variant_id"],
                "shard_count": d["shard_count"],
                "violations": d["hard_gates"]["violations"],
            }
            for d in disqualified
        ],
        "variant_reports": {e["variant_id"]: e for e in evaluated},
    }


def render_ranking_markdown(ranking_report: dict[str, Any]) -> str:
    """Render a concise Markdown table summarizing multi-variant ranking results."""
    active_dims = ranking_report["active_dimensions"]
    short_names = {
        "D1_dataflow_clarity": "D1 流向清晰度",
        "D2_boundary_interface": "D2 边界接口",
        "D3_balance_and_duplication": "D3 平衡与低重",
        "D4_concordance_and_reference": "D4 外部参考校准",
    }
    lines = [
        f"### 多算法及变体 Ranking 汇总（模式：`{ranking_report['evaluation_mode']}`）",
        "",
        f"- 激活维度与归一化名次权重：`{ranking_report['normalized_dimension_weights']}`",
        f"- 并列容差阈值 $\\epsilon$：`{ranking_report['tie_tolerance_epsilon']}`",
        "",
    ]
    dim_headers = " | ".join(
        f"{short_names.get(d, d)} (Score / Rank)" for d in active_dims
    )
    lines.append(
        f"| 综合顺位 | 变体 ID | 分片数 | Pareto 层级 | Borda 加权名次 | 最差维度名次 | 加工单元重复率 | {dim_headers} |"
    )
    sep = " | ".join(["---"] * (7 + len(active_dims)))
    lines.append(f"| {sep} |")

    for row in ranking_report["standings"]:
        dim_cells = " | ".join(
            f"`{row['dimension_scores'][d]:.3f}` (#{row['dimension_ranks'][d]:g})"
            for d in active_dims
        )
        lines.append(
            f"| **#{row['overall_priority_rank']}** | `{row['variant_id']}` | {row['shard_count']} "
            f"| Tier {row['pareto_tier']} | `{row['weighted_borda_rank']:.3f}` "
            f"| #{row['worst_dimension_rank']:g} | `{row['transformation_logical_unit_dup_rate']:.3f}` | {dim_cells} |"
        )

    if ranking_report["disqualified"]:
        lines += ["", "#### 未通过 Hard Gates 的淘汰变体", ""]
        for dis in ranking_report["disqualified"]:
            lines.append(f"- `{dis['variant_id']}` (shards={dis['shard_count']}): {', '.join(dis['violations'])}")
    return "\n".join(lines) + "\n"
