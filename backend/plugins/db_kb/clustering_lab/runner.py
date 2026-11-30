"""Isolated experiment runs with replaceable Python strategies and audit records."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import inspect
import logging
import platform
from pathlib import Path
import random
import time

from .contracts import fingerprint, load_case, separate, validate_result, write_json
from .embeddings import encode_case_profiles
from .evaluation import evaluate
from .features import project_features, restore_result, validate_feature_set

logger = logging.getLogger(__name__)


def baseline_replay(case, *, parameters, rng, features):
    return deepcopy(case["baseline"])


def run_experiment(case_root, output, *, strategy=baseline_replay, algorithm_id="baseline_replay",
                   algorithm_version="1", parameters=None, seed=0, judgments=None, features=None,
                   feature_set=None, trial=None, max_clusters=None, allow_unassigned=False,
                   experiment_metadata=None):
    """Strategy returns the common result contract, never a processing plan.

    rng is a local Random; strategies using numpy/other RNGs must seed those from
    it and record additional library/runtime requirements in their parameters.
    """
    if not algorithm_id or not algorithm_version or type(seed) is not int:
        raise ValueError("Algorithm identity/version and an integer seed are required")
    if type(allow_unassigned) is not bool:
        raise ValueError("allow_unassigned must be a boolean")
    experiment_metadata = deepcopy({} if experiment_metadata is None else experiment_metadata)
    version_keys = {'fact_enrichment_version', 'phase2_eval_version', 'experiment_round_id'}
    if not isinstance(experiment_metadata, dict) or (experiment_metadata and (
        set(experiment_metadata) != version_keys
        or any(not isinstance(v, str) or not v.strip() for v in experiment_metadata.values())
    )):
        raise ValueError("Experiment metadata requires all three nonempty version identifiers")
    output = separate(output, case_root)
    case = load_case(case_root)
    parameters = deepcopy({} if parameters is None else parameters)
    if not isinstance(parameters, dict):
        raise ValueError("Algorithm parameters must be a mapping")
    algorithm_input = case
    if (feature_set is None) != (trial is None):
        raise ValueError("Controlled trials require both a feature set and trial specification")
    if trial is not None:
        validate_feature_set(feature_set, case)
        algorithm_input = project_features(feature_set, trial["channels"])
        if trial.get("projection_id") != algorithm_input["projection_id"]:
            raise ValueError("Trial projection mismatch")
        if strategy is baseline_replay:
            raise ValueError("Baseline replay cannot stand in for a controlled algorithm")
        if trial.get("fusion") not in {"direct", "coarse_domain"}:
            raise ValueError("Unknown fusion policy")
        if "fusion" in parameters and parameters["fusion"] != trial["fusion"]:
            raise ValueError("Trial and algorithm fusion policies disagree")
        parameters["fusion"] = trial["fusion"]
        if trial.get("embedding") not in {"disabled", "available"}:
            raise ValueError("Resolve the planned embedding configuration before running a trial")
    features = deepcopy(features if features is not None else encode_case_profiles(algorithm_input, "unused"))
    if features.get("case_id") != case["case_id"]:
        raise ValueError("Embedding features belong to a different case")
    if trial is not None and features.get("projection_id") != algorithm_input["projection_id"]:
        raise ValueError("Embedding features belong to a different channel projection")
    if trial is not None and trial["embedding"] != features.get("status"):
        raise ValueError("Trial embedding policy and supplied features disagree")
    try:
        source_hash = fingerprint(inspect.getsource(strategy))
    except (OSError, TypeError):
        source_hash = None
    manifest = {"case_id": case["case_id"], "algorithm_id": algorithm_id,
                "algorithm_version": algorithm_version, "strategy_source_fingerprint": source_hash,
                "parameters": parameters, "seed": seed, "features_fingerprint": fingerprint(features),
                "input_scope": "controlled_projection" if trial is not None else "full_case_audit",
                "max_clusters": max_clusters, "allow_unassigned": allow_unassigned,
                "schema_alignment": feature_set['preprocessing'].get('schema_alignment') if feature_set else None,
                "trial": deepcopy(trial), "projection_id": algorithm_input.get("projection_id"),
                "judgments_fingerprint": fingerprint(judgments) if judgments is not None else None,
                "python_version": platform.python_version(), "platform": platform.platform(),
                "started_at": datetime.now(timezone.utc).isoformat(), "status": "running",
                **experiment_metadata}
    fingerprint(manifest)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "manifest.json", manifest)
    started = time.monotonic()
    try:
        write_json(output / "features.json", features)
        if trial is not None:
            write_json(output / "projection.json", algorithm_input)
        if judgments is not None:
            write_json(output / "judgments.json", judgments)
        # An algorithm may enrich its local copy without changing the comparison case.
        result = strategy(deepcopy(algorithm_input), parameters=deepcopy(parameters), rng=random.Random(seed), features=deepcopy(features))
        manifest['natural_core_clusters'] = len(result['clusters'])
        natural = restore_result(result, feature_set, trial['channels']) if trial is not None else deepcopy(result)
        validate_result(natural, case, allow_unassigned=allow_unassigned)
        write_json(output / 'natural_result.json', {'case_id': case['case_id'], 'result': natural})
        if max_clusters is not None:
            if trial is None:
                raise ValueError('Count convergence requires a controlled feature projection')
            from ..shard_clustering.capacity import limit_clusters
            result = limit_clusters(result, algorithm_input, max_clusters)
        if trial is not None:
            result = restore_result(result, feature_set, trial["channels"])
        validate_result(result, case, allow_unassigned=allow_unassigned)
        report = evaluate(case, result, judgments, allow_unassigned=allow_unassigned)
        if load_case(case_root)["case_id"] != case["case_id"]:
            raise ValueError("Case changed during experiment")
        write_json(output / "result.json", {"case_id": case["case_id"], "result": result})
        write_json(output / "evaluation.json", report)
        manifest.update(status="completed", result_fingerprint=fingerprint(result))
        logger.info("clustering_experiment_completed algorithm=%s clusters=%s case=%s",
                    algorithm_id, report["cluster_count"], case["case_id"])
    except Exception as exc:
        manifest.update(status="failed", error={"type": type(exc).__name__, "message": str(exc)})
        logger.error("clustering_experiment_failed algorithm=%s error=%s", algorithm_id, type(exc).__name__)
        raise
    finally:
        manifest["elapsed_seconds"] = round(time.monotonic() - started, 6)
        manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(output / "manifest.json", manifest)
    return report
