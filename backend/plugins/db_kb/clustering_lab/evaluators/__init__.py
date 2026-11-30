"""Modular D1-D4 Shard Evaluation & Multi-Variant Ranking Subsystems."""
from __future__ import annotations

from .base import (
    DimensionEvaluator,
    build_partition_view,
    comfort_hinge_score,
    evaluate_hard_gates,
    load_phase2_config,
)
from .d1_dataflow import D1DataflowClarityEvaluator
from .d2_boundary import D2BoundaryInterfaceEvaluator
from .d3_balance_duplication import D3BalanceDuplicationEvaluator
from .d4_external_calibration import D4ExternalCalibrationEvaluator
from .ranking import (
    compute_epsilon_ranks,
    compute_pareto_tiers,
    default_evaluators,
    evaluate_variant,
    rank_variants,
    render_ranking_markdown,
)

__all__ = [
    "DimensionEvaluator",
    "build_partition_view",
    "comfort_hinge_score",
    "evaluate_hard_gates",
    "load_phase2_config",
    "D1DataflowClarityEvaluator",
    "D2BoundaryInterfaceEvaluator",
    "D3BalanceDuplicationEvaluator",
    "D4ExternalCalibrationEvaluator",
    "compute_epsilon_ranks",
    "compute_pareto_tiers",
    "default_evaluators",
    "evaluate_variant",
    "rank_variants",
    "render_ranking_markdown",
]
