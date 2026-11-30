"""Base contracts, configuration loader, unified PartitionView builder, and Layer 0 Hard Gates
for the modular D1-D4 Shard evaluation subsystem.

Each dimension D1-D4 implements `DimensionEvaluator` so individual subsystems can be
refined, replaced, or ablated independently. D1-D3 are intrinsic (domain-universal,
zero external labels required); D4 is extrinsic and optional (active only when manual
calibration judgments or external reference mappings are supplied).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from copy import deepcopy
import math
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "phase2_eval_ranking_config.yaml"


class DimensionEvaluator(ABC):
    """Pluggable interface for a single evaluation dimension (D1, D2, D3, or D4)."""

    dimension_id: str = ""
    is_intrinsic: bool = True

    def is_available(self, context: dict[str, Any]) -> bool:
        """Return whether this dimension can be evaluated given the supplied context."""
        return True

    @abstractmethod
    def evaluate(
        self,
        partition_view: dict[str, Any],
        context: dict[str, Any],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Compute the dimension score in [0, 1], sub-metrics, and diagnostics."""
        raise NotImplementedError


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = deepcopy(v)
    return merged


def load_phase2_config(config_or_path: dict[str, Any] | str | Path | None = None) -> dict[str, Any]:
    """Load the standalone Phase 2 YAML configuration, optionally merging overrides."""
    default_cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    if config_or_path is None:
        return default_cfg
    if isinstance(config_or_path, (str, Path)):
        custom = yaml.safe_load(Path(config_or_path).read_text(encoding="utf-8"))
        return _deep_merge(default_cfg, custom or {})
    if isinstance(config_or_path, dict):
        return _deep_merge(default_cfg, config_or_path)
    raise ValueError("config_or_path must be a mapping, path, or None")


def comfort_hinge_score(
    value: float,
    min_comfort: float | None = None,
    max_comfort: float | None = None,
    *,
    power: float = 1.0,
    scale_low: float | None = None,
    scale_high: float | None = None,
) -> float:
    """Compute a soft comfort-zone score in [0.0, 1.0].

    Returns 1.0 inside `[min_comfort, max_comfort]` and decays smoothly outside the interval.
    """
    penalty = 0.0
    if min_comfort is not None and value < min_comfort:
        denom = scale_low if scale_low and scale_low > 0 else max(abs(min_comfort), 1e-6)
        penalty += ((min_comfort - value) / denom) ** power
    if max_comfort is not None and value > max_comfort:
        denom = scale_high if scale_high and scale_high > 0 else max(abs(max_comfort), 1e-6)
        penalty += ((value - max_comfort) / denom) ** power
    return round(max(0.0, min(1.0, 1.0 - penalty)), 6)


def build_partition_view(
    case: dict[str, Any],
    result: dict[str, Any],
    phase1_bundle: dict[str, Any],
    *,
    operational_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize a clustering result and Phase 1 enrichment bundle into a unified PartitionView."""
    anchors_data = phase1_bundle["outcome_anchors"]
    logical_units_data = phase1_bundle["sql_logical_units"]

    profiles_by_lid: dict[str, dict[str, Any]] = {
        p["logical_node_id"]: p for p in anchors_data["table_profiles"]
    }
    native_to_lid: dict[str, str] = {}
    for lid, prof in profiles_by_lid.items():
        for nid in prof["native_ids"]:
            native_to_lid[nid] = lid
        native_to_lid[lid] = lid

    lu_by_id: dict[str, dict[str, Any]] = {
        lu["logical_unit_id"]: lu for lu in logical_units_data["logical_units"]
    }
    lu_ids_by_family: dict[str, list[str]] = defaultdict(list)
    lu_ids_by_stmt_unit = defaultdict(set)
    for lu in logical_units_data["logical_units"]:
        luid = lu["logical_unit_id"]
        for fid in lu["family_ids"]:
            lu_ids_by_family[fid].append(luid)
        for suid in lu["statement_unit_ids"]:
            lu_ids_by_stmt_unit[suid].add(luid)

    docs_by_id: dict[str, dict[str, Any]] = {d["document_id"]: d for d in case.get("documents", [])}
    units_by_id: dict[str, dict[str, Any]] = {u["unit_id"]: u for u in case.get("evidence_units", [])}
    fams_by_id: dict[str, dict[str, Any]] = {f["family_id"]: f for f in case.get("families", [])}

    shards: list[dict[str, Any]] = []
    owners_by_lid: dict[str, list[str]] = defaultdict(list)

    for cluster in result.get("clusters", []):
        cid = cluster["cluster_id"]
        raw_members = cluster.get("member_ids", [])
        logical_members = sorted({native_to_lid[m] for m in raw_members if m in native_to_lid})
        logical_member_set = set(logical_members)
        for lid in logical_members:
            owners_by_lid[lid].append(cid)

        # Associated upstream logical tables from lineage edges or family reads
        assoc_upstreams: set[str] = set()
        for lid in logical_members:
            prof = profiles_by_lid.get(lid)
            if prof:
                assoc_upstreams.update(prof["represented_upstream_node_ids"])
        assoc_upstreams -= logical_member_set

        fids = sorted(set(cluster.get("family_ids", [])))
        dids = sorted(set(cluster.get("document_ids", [])))
        euids = sorted(set(cluster.get("evidence_unit_ids", [])))

        # Resolve SQL Logical Units routed to this Shard:
        # 1. Explicit `sql_logical_unit_ids` if provided by a logical-unit-aware algorithm;
        # 2. Otherwise, target-aware logical unit routing from candidate family/statement units.
        if "sql_logical_unit_ids" in cluster:
            routed_lu_ids = sorted(set(cluster["sql_logical_unit_ids"]) & lu_by_id.keys())
        else:
            candidate_lu_ids = {
                luid for fid in fids for luid in lu_ids_by_family.get(fid, ())
            } | {
                luid for uid in euids for luid in lu_ids_by_stmt_unit[uid]
            }
            routed_lu_ids_set: set[str] = set()
            for luid in candidate_lu_ids:
                lu = lu_by_id[luid]
                eff_targets = set(lu.get("effective_target_node_ids") or lu["write_node_ids"])
                r_lids = set(lu["read_node_ids"])
                if eff_targets:
                    if eff_targets & logical_member_set:
                        routed_lu_ids_set.add(luid)
                elif not lu["canonical_write_tables"]:
                    if not r_lids or (r_lids & (logical_member_set | assoc_upstreams)):
                        routed_lu_ids_set.add(luid)
                elif set(lu["family_ids"]) & set(fids):
                    routed_lu_ids_set.add(luid)
            # Also include any logical unit that directly writes a member table even if family_ids was omitted
            for lid in logical_member_set:
                prof = profiles_by_lid.get(lid)
                if prof:
                    routed_lu_ids_set.update(prof["transformation_logical_unit_ids"])
                    routed_lu_ids_set.update(prof["ddl_logical_unit_ids"])
            routed_lu_ids = sorted(routed_lu_ids_set)

        whole_family_lu_ids = sorted({
            luid for fid in fids for luid in lu_ids_by_family.get(fid, ())
        })

        active_core_members = sorted(
            lid for lid in logical_members
            if profiles_by_lid[lid]["is_core_target"]
            and not profiles_by_lid[lid]["optional_or_deferred_candidate"]
        )
        optional_core_members = sorted(
            lid for lid in logical_members
            if profiles_by_lid[lid]["is_core_target"]
            and profiles_by_lid[lid]["optional_or_deferred_candidate"]
        )

        transform_lu_ids = [
            luid for luid in routed_lu_ids if lu_by_id[luid]["unit_type"] == "table_transformation"
        ]
        ddl_lu_ids = [
            luid for luid in routed_lu_ids if lu_by_id[luid]["unit_type"] == "ddl_definition"
        ]
        query_lu_ids = [
            luid for luid in routed_lu_ids if lu_by_id[luid]["unit_type"] == "query_or_check"
        ]
        routine_lu_ids = [
            luid for luid in routed_lu_ids if lu_by_id[luid]["unit_type"] == "routine_definition"
        ]

        sql_char_count = sum(lu_by_id[luid]["char_count"] for luid in routed_lu_ids)
        doc_char_count = sum(docs_by_id[did]["char_count"] for did in dids if did in docs_by_id)
        raw_summed_chars = sql_char_count + doc_char_count

        op_task = (
            operational_metrics.get("tasks", {}).get(cid)
            if isinstance(operational_metrics, dict)
            else None
        )
        if op_task and op_task.get("source_range_union_chars") is not None:
            effective_chars = int(op_task["source_range_union_chars"])
        elif cluster.get("source_range_union_chars") is not None:
            effective_chars = int(cluster["source_range_union_chars"])
        else:
            effective_chars = raw_summed_chars

        pipeline_members = sorted(
            lid for lid in active_core_members
            if profiles_by_lid[lid].get("object_kind") == "temp_pipeline"
        )
        physical_core_members = sorted(
            lid for lid in active_core_members
            if profiles_by_lid[lid].get("object_kind") != "temp_pipeline"
        )
        pipe_unit_weight = sum(
            max(
                2.0,
                min(
                    8.0,
                    round(
                        float(
                            ((profiles_by_lid[lid].get("pipeline_meta") or {}).get("cost") or {}).get(
                                "explanation_step_count", 4
                            )
                        )
                        / 4.0,
                        2,
                    ),
                ),
            )
            for lid in pipeline_members
        )
        raw_target_set = set(case.get("target_node_ids", []))
        raw_core_count = len(set(raw_members) & raw_target_set)
        replica_extra_weight = 0.5 * max(0, raw_core_count - len(logical_members))
        effective_core_units = round(
            float(len(physical_core_members)) + pipe_unit_weight + replica_extra_weight,
            2,
        )

        shards.append({
            "shard_id": cid,
            "physical_member_ids": sorted(set(raw_members)),
            "logical_member_ids": logical_members,
            "active_core_member_ids": active_core_members,
            "optional_core_member_ids": optional_core_members,
            "pipeline_member_ids": pipeline_members,
            "physical_core_member_ids": physical_core_members,
            "effective_core_units": effective_core_units,
            "associated_upstream_ids": sorted(assoc_upstreams),
            "family_ids": fids,
            "document_ids": dids,
            "evidence_unit_ids": euids,
            "routed_logical_unit_ids": routed_lu_ids,
            "whole_family_logical_unit_ids": whole_family_lu_ids,
            "transformation_logical_unit_ids": transform_lu_ids,
            "ddl_logical_unit_ids": ddl_lu_ids,
            "query_logical_unit_ids": query_lu_ids,
            "routine_logical_unit_ids": routine_lu_ids,
            "raw_summed_unit_chars": raw_summed_chars,
            "source_range_union_chars": effective_chars,
            "total_evidence_chars": effective_chars,
        })

    all_core_lids = sorted(
        lid for lid, p in profiles_by_lid.items() if p["is_core_target"]
    )
    active_core_lids = sorted(
        lid for lid, p in profiles_by_lid.items()
        if p["is_core_target"] and not p["optional_or_deferred_candidate"]
    )
    optional_core_lids = sorted(
        lid for lid, p in profiles_by_lid.items()
        if p["is_core_target"] and p["optional_or_deferred_candidate"]
    )
    assigned_core_lids = sorted(set(owners_by_lid.keys()) & set(all_core_lids))
    assigned_active_core_lids = sorted(set(owners_by_lid.keys()) & set(active_core_lids))
    shared_core_lids = sorted(
        lid for lid in assigned_core_lids if len(owners_by_lid[lid]) > 1
    )

    return {
        "case_id": case["case_id"],
        "shard_count": len(shards),
        "shards": shards,
        "profiles_by_lid": profiles_by_lid,
        "native_to_lid": native_to_lid,
        "lu_by_id": lu_by_id,
        "docs_by_id": docs_by_id,
        "units_by_id": units_by_id,
        "fams_by_id": fams_by_id,
        "owners_by_lid": dict(owners_by_lid),
        "all_core_lids": all_core_lids,
        "active_core_lids": active_core_lids,
        "optional_core_lids": optional_core_lids,
        "assigned_core_lids": assigned_core_lids,
        "assigned_active_core_lids": assigned_active_core_lids,
        "unassigned_active_core_lids": sorted(set(active_core_lids) - set(assigned_active_core_lids)),
        "unassigned_optional_core_lids": sorted(set(optional_core_lids) - set(assigned_core_lids)),
        "shared_core_lids": shared_core_lids,
        "directed_lineage_edges": anchors_data["directed_lineage_edges"],
        "intra_file_step_edges": logical_units_data["intra_file_step_edges"],
    }


def evaluate_hard_gates(
    partition_view: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate Layer 0 hard validity gates."""
    gates_cfg = config.get("hard_gates", {})
    shard_count = partition_view["shard_count"]
    active_core = partition_view["active_core_lids"]
    assigned_active = partition_view["assigned_active_core_lids"]
    all_core = partition_view["all_core_lids"]
    shared_core = partition_view["shared_core_lids"]
    owners_by_lid = partition_view["owners_by_lid"]
    profiles = partition_view["profiles_by_lid"]

    violations: list[str] = []

    if shard_count == 0:
        violations.append("zero_shards")
    if shard_count > gates_cfg.get('max_core_shards', 50):
        violations.append('core_shard_count_exceeds_limit')
    if gates_cfg.get("reject_single_giant_cluster", True) and len(active_core) > 1 and shard_count <= 1:
        violations.append("single_giant_cluster_extreme")
    if gates_cfg.get("reject_all_singleton_clusters", True) and len(active_core) > 2:
        if shard_count >= len(active_core) and all(len(s["logical_member_ids"]) <= 1 for s in partition_view["shards"]):
            violations.append("all_singleton_clusters_extreme")

    active_cov = len(assigned_active) / max(1, len(active_core))
    min_cov = float(gates_cfg.get("min_active_core_coverage_ratio", 0.95))
    if active_cov + 1e-9 < min_cov:
        violations.append(f"active_core_coverage_below_gate ({active_cov:.4f} < {min_cov:.4f})")

    if gates_cfg.get("require_unique_owner_for_primary_anchors", True):
        # Count physical/native primary anchor multi-ownership (true duplicate assignment vs pre-alignment schema twins)
        physical_owners: dict[str, list[str]] = defaultdict(list)
        for s in partition_view["shards"]:
            for m_id in s["physical_member_ids"]:
                physical_owners[m_id].append(s["shard_id"])
        multi_owned_strict = [
            lid for lid in shared_core
            if profiles[lid]["requires_unique_shard"]
            and any(len(physical_owners.get(nid, ())) > 1 for nid in profiles[lid]["native_ids"])
        ]
        if multi_owned_strict:
            violations.append(f"primary_anchor_or_internal_node_has_multiple_owners ({len(multi_owned_strict)})")

    shared_ratio = len(shared_core) / max(1, len(all_core))
    max_shared = float(gates_cfg.get("max_shared_core_table_ratio", 0.25))
    if shared_ratio - 1e-9 > max_shared:
        violations.append(f"shared_core_table_ratio_exceeds_gate ({shared_ratio:.4f} > {max_shared:.4f})")

    if gates_cfg.get("require_evidence_locator_integrity", True):
        known_units = set(partition_view["units_by_id"].keys())
        unknown_units = {
            uid
            for s in partition_view["shards"]
            for uid in s["evidence_unit_ids"]
            if uid not in known_units
        }
        if unknown_units:
            violations.append(f"unknown_evidence_unit_ids ({len(unknown_units)})")

    return {
        "passed": len(violations) == 0,
        "violations": violations,
        "active_core_coverage_ratio": round(active_cov, 4),
        "shared_core_table_ratio": round(shared_ratio, 4),
        "optional_unassigned_core_count": len(partition_view["unassigned_optional_core_lids"]),
    }
