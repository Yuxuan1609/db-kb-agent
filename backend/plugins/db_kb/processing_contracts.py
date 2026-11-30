"""Shared, versioned contracts for the offline M0-M3 processing flow."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


LEGACY_SCHEMA_VERSION = "1.0"
PLAN_SCHEMA_VERSION = "2.0"
PATCH_SCHEMA_VERSION = "2.0"
SUPPORTED_PLAN_VERSIONS = (LEGACY_SCHEMA_VERSION, PLAN_SCHEMA_VERSION)
# Existing prepare entry points opt into the new plan after building its assets.
SCHEMA_VERSION = LEGACY_SCHEMA_VERSION


def patch_schema_version(plan: dict) -> str:
    version = plan.get("schema_version")
    if version not in SUPPORTED_PLAN_VERSIONS:
        raise ValueError("Unsupported processing plan schema_version")
    return PATCH_SCHEMA_VERSION if version == PLAN_SCHEMA_VERSION else LEGACY_SCHEMA_VERSION


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def stable_id(prefix: str, value: Any) -> str:
    return f"{prefix}_{canonical_hash(value)[:24]}"


def file_fingerprints(root: Path | str) -> dict[str, str]:
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            if not path.resolve().is_relative_to(root):
                raise ValueError(f"Source file escapes its root: {path}")
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def catalog_fingerprint(root: Path | str) -> str:
    return canonical_hash(file_fingerprints(root))


def compute_plan_id(plan: dict) -> str:
    return stable_id("plan", {k: v for k, v in plan.items() if k != "plan_id"})


def validate_processing_plan(plan: dict, assets) -> None:
    """Check ownership against the actual catalog, not a task's self declaration."""
    if plan.get("schema_version") not in SUPPORTED_PLAN_VERSIONS:
        raise ValueError("Unsupported processing plan schema_version")
    if plan["schema_version"] == LEGACY_SCHEMA_VERSION and any(
        node.raw.get("object", {}).get("type") == "temp_pipeline" for node in assets.nodes.values()
    ):
        raise ValueError("Pipeline assets require processing plan schema_version 2.0")
    if plan.get("plan_id") != compute_plan_id(plan):
        raise ValueError("Processing plan content does not match plan_id")
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("Processing plan tasks must be a list")
    ids = [task.get("shard_id") for task in tasks]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("Task IDs must be unique non-empty strings")
    limit = plan.get('parameters', {}).get('max_execution_shards')
    if limit is not None and (type(limit) is not int or limit < 1 or len(tasks) > limit):
        raise ValueError('Processing plan exceeds or has an invalid execution shard limit')
    ownership = plan.get("ownership", {})
    for kind, records, key in (
        ("nodes", assets.nodes, "owned_node_ids"),
        ("edges", assets.edges, "owned_edge_ids"),
        ("texts", assets.texts, "owned_text_ids"),
    ):
        actual = {}
        for task in tasks:
            owned = task.get(key)
            if not isinstance(owned, list):
                raise ValueError(f"Task {key} must be a list")
            for asset_id in owned:
                if asset_id not in records:
                    raise ValueError(f"Unknown owned {kind} asset: {asset_id}")
                if asset_id in actual:
                    raise ValueError(f"Multiple writers for {kind} asset: {asset_id}")
                actual[asset_id] = task["shard_id"]
        if set(actual) != set(records):
            raise ValueError(f"Incomplete ownership for {kind}: {sorted(set(records) - set(actual))}")
        if ownership.get(kind) != actual:
            raise ValueError(f"Ownership index does not match task declarations: {kind}")


def make_patch_template(plan: dict, shard_id: str) -> dict:
    if shard_id not in {t["shard_id"] for t in plan["tasks"]}:
        raise ValueError(f"Unknown task: {shard_id}")
    version = patch_schema_version(plan)
    patch = {
        "schema_version": version,
        "plan_id": plan["plan_id"],
        "baseline_fingerprint": plan["baseline_fingerprint"],
        "source_fingerprint": plan["source_fingerprint"],
        "shard_id": shard_id,
        "patch_id": "",
        "nodes_semantic": {},
        "edges_semantic": {},
        "texts_draft": [],
        "structure_proposals": [],
        "issues": [],
    }
    if version == PATCH_SCHEMA_VERSION:
        patch["pipeline_details"] = {}
    return patch


def finalize_patch(patch: dict) -> dict:
    """Assign a content identity after the caller fills an empty template."""
    result = dict(patch)
    result["patch_id"] = stable_id("patch", {k: v for k, v in result.items() if k != "patch_id"})
    return result
