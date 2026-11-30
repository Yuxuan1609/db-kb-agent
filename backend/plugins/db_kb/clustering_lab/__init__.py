"""Offline, algorithm-neutral clustering experiments; never publishes assets."""

from .case import prepare_case
from .contracts import load_case, validate_result
from .embeddings import encode_case_profiles
from .evaluators import (
    D1DataflowClarityEvaluator,
    D2BoundaryInterfaceEvaluator,
    D3BalanceDuplicationEvaluator,
    D4ExternalCalibrationEvaluator,
    DimensionEvaluator,
    build_partition_view,
    evaluate_hard_gates,
    evaluate_variant,
    load_phase2_config,
    rank_variants,
    render_ranking_markdown,
)
from .fact_enrichment import (
    build_phase1_enrichment_bundle,
    build_sql_logical_units,
    extract_candidate_outcome_anchors,
    map_external_reference,
    recover_sql_statement_roles,
)
from .runner import baseline_replay, run_experiment

__all__ = [
    "prepare_case",
    "load_case",
    "validate_result",
    "encode_case_profiles",
    "baseline_replay",
    "run_experiment",
    "recover_sql_statement_roles",
    "build_sql_logical_units",
    "extract_candidate_outcome_anchors",
    "map_external_reference",
    "build_phase1_enrichment_bundle",
    "DimensionEvaluator",
    "D1DataflowClarityEvaluator",
    "D2BoundaryInterfaceEvaluator",
    "D3BalanceDuplicationEvaluator",
    "D4ExternalCalibrationEvaluator",
    "build_partition_view",
    "evaluate_hard_gates",
    "evaluate_variant",
    "load_phase2_config",
    "rank_variants",
    "render_ranking_markdown",
]
