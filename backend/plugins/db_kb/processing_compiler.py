"""Validate semantic task patches and publish a separate, loadable catalog.

This is the offline M3 compiler. It does not dispatch agents, execute scripts,
approve structural proposals, or replace the input catalog.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory, gettempdir
from typing import Any, Iterable

import yaml

from .asset_loader import load_knowledge_assets
from .processing_contracts import (
    canonical_hash, catalog_fingerprint, compute_plan_id, finalize_patch, validate_processing_plan,
    PATCH_SCHEMA_VERSION, SUPPORTED_PLAN_VERSIONS, patch_schema_version,
)
from .processing_evidence import FrozenEvidence
from .reactive_graph import (
    detect_edge_lock_diffs, detect_node_lock_diffs, detect_text_lock_diffs,
    normalize_verification_record,
)


_PATCH_FIELDS = {
    "schema_version", "patch_id", "plan_id", "baseline_fingerprint", "source_fingerprint",
    "shard_id", "nodes_semantic", "edges_semantic", "texts_draft", "structure_proposals", "issues",
}
_NODE_FIELDS = {"title", "business_definition", "effect_outlook", "basis", "evidence", "key_fields_semantic"}
_FIELD_FIELDS = {"field_id", "comment", "usage_note", "semantic_gap", "basis", "evidence"}
_EDGE_FIELDS = {"summary", "effect_outlook", "cardinality", "basis", "evidence", "field_mappings", "join_keys"}
_TEXT_FIELDS = {"text_id", "title", "body", "kind", "status", "basis", "evidence", "claims", "links"}
_CLAIM_FIELDS = {"claim_id", "statement", "text", "basis", "evidence", "note"}
_MAPPING_FIELDS = {"from_field", "to_field", "basis", "note", "evidence"}
_LINK_FIELDS = {"target_type", "target_id", "role"}
_PIPELINE_FIELDS = {"summary", "basis", "evidence", "key_fields_semantic", "field_mappings"}
_LOCAL_MAPPING_FIELDS = _MAPPING_FIELDS | {"from_local_id", "to_local_id"}
_SEMANTIC_BASES = {"direct", "inferred", "pending", "conflict", "unknown", "inferred_from_join"}
_RECEIPT = "compilation_report.json"
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


class PatchValidationError(ValueError):
    """A failed compile has a machine-readable cause and never publishes output."""

    def __init__(self, code: str, message: str, **context: Any):
        super().__init__(message)
        self.code = code
        self.context = context

    def as_dict(self) -> dict[str, Any]:
        return {"status": "rejected", "code": self.code, "message": str(self), **self.context}


def _fail(code: str, message: str, **context: Any) -> None:
    raise PatchValidationError(code, message, **context)


def _mapping(value: Any, label: str) -> dict:
    if not isinstance(value, dict):
        _fail("invalid_shape", f"{label} must be a mapping")
    return value


def _list(value: Any, label: str) -> list:
    if not isinstance(value, list):
        _fail("invalid_shape", f"{label} must be a list")
    return value


def _whitelist(value: dict, allowed: set[str], label: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        _fail("forbidden_field", f"{label} contains unsupported fields: {sorted(unknown)}; "
              f"allowed fields: {sorted(allowed)}")


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail("invalid_shape", f"{label} must be a non-empty string")
    return value


def _evidence(value: dict, evidence: FrozenEvidence, label: str) -> None:
    if "evidence" not in value:
        return
    for ref in _list(value["evidence"], f"{label}.evidence"):
        try:
            evidence.validate(_mapping(ref, f"{label}.evidence item"))
        except (ValueError, KeyError, OSError) as exc:
            _fail("invalid_evidence", f"{label}: {exc}")


def _nested_evidence(value):
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "evidence" and isinstance(nested, list):
                yield from nested
            elif key != "evidence":
                yield from _nested_evidence(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _nested_evidence(nested)


def _basis(value: dict, old: dict, label: str) -> None:
    if "basis" not in value:
        return
    basis = value["basis"]
    if basis == "verified" and old.get("basis") == "verified":
        return
    if not isinstance(basis, str) or basis not in _SEMANTIC_BASES:
        _fail("invalid_basis", f"{label}: semantic patches cannot newly assert basis={basis!r}")


def _require_support(value: dict, old: dict, fields: set[str], label: str, inherited: list | None = None) -> None:
    changed = [key for key in fields & value.keys() if value[key] != old.get(key)]
    unsupported = [key for key in changed if not (
        value.get("evidence") or inherited
        or (isinstance(value[key], dict) and value[key].get("evidence"))
    )]
    if unsupported:
        _fail("missing_evidence", f"{label}: changed semantic fields require evidence: {sorted(unsupported)}")


def _strings(value: dict, fields: set[str], label: str) -> None:
    for key in fields & value.keys():
        _nonempty(value[key], f"{label}.{key}")


def _file_map(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).as_posix() != _RECEIPT
    }


def _semantic_files(files: dict) -> dict:
    return {path: digest for path, digest in files.items()
            if path != "INDEX.md" and not path.startswith(("views/", "checks/"))}


def _refresh_views(assets, context):
    from .asset_views import write_asset_views

    try:
        write_asset_views(assets, publication=context)
    except Exception as exc:
        # Presentation failure must not discard a successfully validated semantic
        # transaction. Its explicit status allows a later deterministic refresh.
        return {"status": "failed", "error_type": type(exc).__name__, "error": str(exc)}
    return {"status": "ready"}


def refresh_compiled_views(catalog_root: str | Path) -> dict[str, Any]:
    """Retry generated views without accepting changed semantic catalog content."""
    root = Path(catalog_root).resolve()
    receipt_path = root / _RECEIPT
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    expected = receipt.get("output_files")
    if not isinstance(expected, dict) or not receipt.get("request_fingerprint"):
        _fail("invalid_output", "View refresh requires an offline compilation receipt")
    current = _file_map(root)
    if _semantic_files(expected) != _semantic_files(current):
        _fail("stale_output", "Semantic catalog changed after compilation; views cannot refresh its receipt")
    assets = load_knowledge_assets(root)
    receipt["view_status"] = _refresh_views(assets, receipt.get("view_context", {}))
    files = _file_map(root)
    if _semantic_files(current) != _semantic_files(files):
        _fail("stale_output", "Semantic catalog changed during view refresh")
    receipt["output_files"] = files
    receipt["output_fingerprint"] = canonical_hash(files)
    temporary = receipt_path.with_name(receipt_path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(receipt_path)
    finally:
        temporary.unlink(missing_ok=True)
    return {**receipt, "status": "views_refreshed" if receipt["view_status"]["status"] == "ready" else "views_pending"}


def _field_reference(reference: Any, nodes: dict[str, dict], label: str,
                     expected_node_id: str | None = None) -> tuple[str, str]:
    reference = _nonempty(reference, label)
    if expected_node_id is not None and any(
        f.get("field_id") == reference for f in nodes[expected_node_id].get("fields", [])
    ):
        return expected_node_id, reference
    matches = [(nid, reference[len(nid) + len(separator):])
               for nid in nodes for separator in ("#field.", ".")
               if reference.startswith(nid + separator)]
    matches.sort(key=lambda pair: len(pair[0]), reverse=True)
    for nid, field_id in matches:
        if expected_node_id is not None and nid != expected_node_id:
            continue
        if any(f.get("field_id") == field_id for f in nodes[nid].get("fields", [])):
            return nid, field_id
    _fail("invalid_reference", f"{label}: unknown field {reference}")


def _mapping_key(mapping: dict, edge: dict, nodes: dict) -> tuple[str, str]:
    """Resolve legacy qualified names at the edge boundary, then use local IDs."""
    if edge["kind"] == "lineage":
        left, ff = _field_reference(mapping.get("from_field"), nodes, "from_field", edge["from_node_id"])
        right, tf = _field_reference(mapping.get("to_field"), nodes, "to_field", edge["to_node_id"])
        return ff, tf
    left, ff = _field_reference(mapping.get("from_field"), nodes, "from_field")
    right, tf = _field_reference(mapping.get("to_field"), nodes, "to_field")
    if not {left, right} <= set(edge["node_ids"]):
        _fail("invalid_reference", f"Field mapping endpoints do not match association {edge['edge_id']}")
    # Association mappings have no directed endpoint context. Retain identities.
    return f"{left}.{ff}", f"{right}.{tf}"


def _join_key(reference, endpoints: set[str], nodes: dict):
    if isinstance(reference, str):
        matching_endpoints = sorted(
            nid for nid in endpoints
            if any(f.get('field_id') == reference for f in nodes[nid].get('fields', []))
        )
        if len(matching_endpoints) == len(endpoints):
            return reference
        if len(matching_endpoints) == 1:
            return {matching_endpoints[0]: reference}
        nid, field_id = _field_reference(reference, nodes, 'join_keys')
        if nid not in endpoints:
            _fail('invalid_reference', f'Join key outside edge: {reference}')
        return {nid: field_id}
    reference = _mapping(reference, 'join_keys item')
    if not reference or set(reference) - (endpoints | {'field', 'column'}):
        _fail('invalid_reference', 'Join key must reference edge endpoints or a shared field')
    normalized = {}
    for key, value in reference.items():
        targets = endpoints if key in {'field', 'column'} else {key}
        fields = {_field_reference(value, nodes, 'join_keys', nid)[1] for nid in targets}
        if len(fields) != 1:
            _fail('invalid_reference', 'Shared join key must have the same local field ID')
        normalized[key] = fields.pop()
    return normalized


def _merge_values(old: dict, incoming: dict, *, label: str, report: dict,
                  evidence: list | None = None) -> None:
    """Merge semantic properties, retaining changed confirmed values as conflicts."""
    for key, proposed in incoming.items():
        previous = old.get(key)
        if key == "evidence":
            merged = deepcopy(previous or [])
            for ref in proposed:
                if ref not in merged:
                    merged.append(deepcopy(ref))
            if merged != previous:
                report["changes"].append({"target": label, "field": key, "before": previous, "after": merged})
                old[key] = merged
            continue
        if previous == proposed:
            continue
        verified = (
            old.get("basis") == "verified" and key not in {"field_mappings", "claims"}
        ) or (isinstance(previous, dict) and previous.get("basis") == "verified")
        if previous not in (None, "", [], {}) and verified:
            report["conflicts"].append({
                "target": label, "field": key, "status": "pending",
                "reason": "existing_verified_value", "existing": deepcopy(previous),
                "proposed": deepcopy(proposed), "existing_evidence": deepcopy(old.get("evidence", [])),
                "proposed_evidence": deepcopy(evidence or incoming.get("evidence", [])),
            })
            continue
        report["changes"].append({"target": label, "field": key, "before": deepcopy(previous), "after": deepcopy(proposed)})
        old[key] = deepcopy(proposed)


def _nested_effect(value: dict, old: dict, evidence: FrozenEvidence, label: str) -> None:
    if "effect_outlook" not in value:
        return
    effect = value["effect_outlook"]
    if isinstance(effect, str):
        _nonempty(effect, f"{label}.effect_outlook")
        return
    effect = _mapping(effect, f"{label}.effect_outlook")
    _whitelist(effect, {"text", "basis", "evidence"}, f"{label}.effect_outlook")
    _nonempty(effect.get("text"), f"{label}.effect_outlook.text")
    _basis(effect, old.get("effect_outlook") if isinstance(old.get("effect_outlook"), dict) else {}, label)
    _evidence(effect, evidence, label)


def _read_patch(value: dict | str | Path) -> dict:
    if isinstance(value, (str, Path)):
        path = Path(value)
        try:
            value = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        except (OSError, yaml.YAMLError) as exc:
            _fail("invalid_patch", f"Cannot read patch {path}: {exc}")
    return deepcopy(_mapping(value, "patch"))


def _prepare_patches(plan: dict, patches: Iterable[dict | str | Path]) -> list[dict]:
    unique = {}
    by_task = {}
    task_ids = {task["shard_id"] for task in plan["tasks"]}
    version = patch_schema_version(plan)
    allowed = _PATCH_FIELDS | ({"pipeline_details"} if version == PATCH_SCHEMA_VERSION else set())
    for value in patches:
        patch = _read_patch(value)
        _whitelist(patch, allowed, "patch")
        patch_id = _nonempty(patch.get("patch_id"), "patch_id")
        if patch_id != finalize_patch(patch)["patch_id"]:
            _fail("invalid_patch_id", "Patch content does not match patch_id; finalize the patch after editing")
        if patch.get("schema_version") != version:
            _fail("unsupported_schema", f"Patch schema_version must match plan version {version!r}", patch_id=patch_id)
        for key in ("plan_id", "baseline_fingerprint", "source_fingerprint"):
            if patch.get(key) != plan[key]:
                _fail("stale_patch", f"Patch {patch_id} does not match {key}", patch_id=patch_id)
        shard_id = patch.get("shard_id")
        if shard_id not in task_ids:
            _fail("unknown_task", f"Unknown shard_id: {shard_id}", patch_id=patch_id)
        if patch_id in unique:
            if patch != unique[patch_id]:
                _fail("patch_id_reused", f"Patch ID {patch_id} was reused for different content")
            continue
        if shard_id in by_task:
            _fail("duplicate_task_patch", f"Provide one selected patch per task: {shard_id}")
        unique[patch_id] = patch
        by_task[shard_id] = patch_id
    return [unique[key] for key in sorted(unique)]


def _apply_patch(patch: dict, plan: dict, nodes: dict, edges: dict, texts: dict,
                 evidence: FrozenEvidence, report: dict) -> None:
    shard_id = patch["shard_id"]

    def owned(kind: str, asset_id: str) -> None:
        if plan["ownership"][kind].get(asset_id) != shard_id:
            _fail("ownership_violation", f"Task {shard_id} does not own {kind}/{asset_id}", patch_id=patch["patch_id"])

    for nid, value in _mapping(patch.get("nodes_semantic", {}), "nodes_semantic").items():
        owned("nodes", nid)
        if nid not in nodes:
            _fail("invalid_reference", f"Unknown node {nid}")
        value = _mapping(value, f"node {nid}")
        _whitelist(value, _NODE_FIELDS, f"node {nid}")
        current = nodes[nid]
        _basis(value, current, f"node {nid}")
        _strings(value, {"title", "business_definition"}, f"node {nid}")
        _evidence(value, evidence, f"node {nid}")
        _nested_effect(value, current, evidence, f"node {nid}")
        _require_support(value, current, _NODE_FIELDS - {"key_fields_semantic", "evidence"}, f"node {nid}")
        fields = {field["field_id"]: field for field in current.get("fields", [])}
        seen_fields = set()
        for field in _list(value.get("key_fields_semantic", []), "key_fields_semantic"):
            field = _mapping(field, "key_fields_semantic item")
            _whitelist(field, _FIELD_FIELDS, "key_fields_semantic item")
            fid = _nonempty(field.get("field_id"), "field_id")
            if fid not in fields or fid in seen_fields:
                _fail("invalid_reference", f"Unknown or duplicate field {nid}.{fid}")
            seen_fields.add(fid)
            _basis(field, fields[fid], f"field {nid}.{fid}")
            _strings(field, {"comment", "usage_note", "semantic_gap"}, f"field {nid}.{fid}")
            _evidence(field, evidence, f"field {nid}.{fid}")
            _require_support(field, fields[fid], _FIELD_FIELDS - {"field_id", "evidence"}, f"field {nid}.{fid}", value.get("evidence"))
            _merge_values(fields[fid], {k: v for k, v in field.items() if k != "field_id"},
                          label=f"field:{nid}.{fid}", report=report, evidence=value.get("evidence"))
        _merge_values(current, {k: v for k, v in value.items() if k != "key_fields_semantic"},
                      label=f"node:{nid}", report=report)

    for eid, value in _mapping(patch.get("edges_semantic", {}), "edges_semantic").items():
        owned("edges", eid)
        if eid not in edges:
            _fail("invalid_reference", f"Unknown edge {eid}")
        value = _mapping(value, f"edge {eid}")
        _whitelist(value, _EDGE_FIELDS, f"edge {eid}")
        current = edges[eid]
        _basis(value, current, f"edge {eid}")
        _strings(value, {"summary"}, f"edge {eid}")
        if "cardinality" in value and (
            not isinstance(value["cardinality"], str)
            or value["cardinality"] not in {"1:1", "1:N", "N:1", "N:M", "unknown"}
        ):
            _fail("invalid_shape", f"Unsupported cardinality on edge {eid}: {value['cardinality']!r}; "
                  "allowed values: 1:1, 1:N, N:1, N:M, unknown")
        _evidence(value, evidence, f"edge {eid}")
        _nested_effect(value, current, evidence, f"edge {eid}")
        _require_support(value, current, _EDGE_FIELDS - {"field_mappings", "evidence"}, f"edge {eid}")
        if "field_mappings" in value:
            merged = deepcopy(current.get("field_mappings", []))
            mapping_index = {}
            for mapping in merged:
                key = _mapping_key(mapping, current, nodes)
                if key in mapping_index:
                    _fail("invalid_reference", f"Duplicate existing field mapping on edge {eid}: {key}")
                mapping_index[key] = mapping
                verification = normalize_verification_record(mapping.get('verification'))
                if not (verification and verification['locked']):
                    mapping['from_field'], mapping['to_field'] = key
            seen = set()
            for mapping in _list(value["field_mappings"], "field_mappings"):
                mapping = _mapping(mapping, "field_mappings item")
                _whitelist(mapping, _MAPPING_FIELDS, "field_mappings item")
                key = _mapping_key(mapping, current, nodes)
                if key in seen:
                    _fail("invalid_reference", f"Duplicate field mapping on edge {eid}: {key}")
                seen.add(key)
                old = mapping_index.get(key, {})
                mapping = {**mapping, 'from_field': old.get('from_field', key[0]),
                           'to_field': old.get('to_field', key[1])}
                _basis(mapping, old, f"edge {eid} field mapping")
                _evidence(mapping, evidence, f"edge {eid} field mapping")
                _strings(mapping, {"note"}, f"edge {eid} field mapping")
                _require_support(mapping, old, _MAPPING_FIELDS - {"evidence"}, f"edge {eid} field mapping", value.get("evidence"))
                if key not in mapping_index:
                    old = {"from_field": key[0], "to_field": key[1]}
                    merged.append(old)
                    mapping_index[key] = old
                _merge_values(old, mapping, label=f"edge:{eid}/mapping:{key[0]}->{key[1]}", report=report,
                              evidence=value.get("evidence"))
            value = {**value, "field_mappings": merged}
        if "join_keys" in value:
            endpoints = {current["from_node_id"], current["to_node_id"]} if current["kind"] == "lineage" else set(current["node_ids"])
            value = {**value, 'join_keys': [_join_key(ref, endpoints, nodes)
                                           for ref in _list(value['join_keys'], 'join_keys')]}
        _merge_values(current, value, label=f"edge:{eid}", report=report)

    seen_texts = set()
    for value in _list(patch.get("texts_draft", []), "texts_draft"):
        value = _mapping(value, "texts_draft item")
        _whitelist(value, _TEXT_FIELDS, "texts_draft item")
        tid = _nonempty(value.get("text_id"), "text_id")
        owned("texts", tid)
        if tid not in texts or tid in seen_texts:
            _fail("invalid_reference", f"Unknown or duplicate preallocated text {tid}")
        seen_texts.add(tid)
        current = texts[tid]
        if "kind" in value and value["kind"] != current["kind"]:
            _fail("forbidden_field", f"Text kind is fixed by candidate identity: {tid}")
        _basis(value, current, f"text {tid}")
        _strings(value, {"title", "body", "status"}, f"text {tid}")
        _evidence(value, evidence, f"text {tid}")
        _require_support(value, current, _TEXT_FIELDS - {"text_id", "kind", "evidence", "claims"}, f"text {tid}")
        if "claims" in value:
            merged = deepcopy(current.get("claims", []))
            by_id = {c["claim_id"]: c for c in merged}
            seen_claims = set()
            for claim in _list(value["claims"], "claims"):
                claim = _mapping(claim, "claim")
                _whitelist(claim, _CLAIM_FIELDS, "claim")
                cid = _nonempty(claim.get("claim_id"), "claim_id")
                _nonempty(claim.get("statement") or claim.get("text"), f"claim {cid} statement")
                if cid in seen_claims:
                    _fail("invalid_reference", f"Duplicate claim_id {cid} in text {tid}")
                seen_claims.add(cid)
                old = by_id.get(cid, {})
                if "text" in claim and "statement" in claim and claim["text"] != claim["statement"]:
                    _fail("invalid_shape", f"Conflicting statement/text in claim {cid}")
                if "text" in old and "statement" not in old and "statement" in claim:
                    claim = {**claim, "text": claim["statement"]}
                    del claim["statement"]
                elif "statement" in old and "text" not in old and "text" in claim:
                    claim = {**claim, "statement": claim["text"]}
                    del claim["text"]
                _basis(claim, old, f"text {tid} claim {cid}")
                _evidence(claim, evidence, f"text {tid} claim {cid}")
                _require_support(claim, old, _CLAIM_FIELDS - {"evidence", "claim_id"}, f"text {tid} claim {cid}", value.get("evidence"))
                if cid not in by_id:
                    old = {"claim_id": cid}
                    merged.append(old)
                    by_id[cid] = old
                _merge_values(old, claim, label=f"text:{tid}/claim:{cid}", report=report, evidence=value.get("evidence"))
            value = {**value, "claims": merged}
        if "links" in value:
            for link in _list(value["links"], "links"):
                _whitelist(_mapping(link, "text link"), _LINK_FIELDS, "text link")
        _merge_values(current, {k: v for k, v in value.items() if k not in {"text_id", "kind"}},
                      label=f"text:{tid}", report=report)

    for name in ("structure_proposals", "issues"):
        for item in _list(patch.get(name, []), name):
            item = _mapping(item, f"{name} item")
            _evidence(item, evidence, name)
            report[name].append({"shard_id": shard_id, "patch_id": patch["patch_id"], "status": "pending", "proposal": deepcopy(item)})


def _check_local_lock(old: dict, new: dict, label: str) -> None:
    verification = normalize_verification_record(old.get("verification"))
    if verification and verification["locked"] and old != new:
        _fail("locked_asset_change", f"Offline compilation cannot modify locked {label}")


def _read_pipeline_subgraphs(root: Path, nodes: dict) -> dict:
    subgraphs = {}
    for nid, node in nodes.items():
        obj = node.get("object", {})
        if obj.get("type") != "temp_pipeline":
            continue
        relative = _nonempty(obj.get("subgraph_ref"), f"pipeline {nid} subgraph_ref")
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            _fail("invalid_reference", f"Pipeline {nid} subgraph escapes catalog")
        subgraph = json.loads(path.read_text(encoding="utf-8"))
        if subgraph.get("pipeline_node_id") != nid:
            _fail("invalid_reference", f"Pipeline identity mismatch for {nid}")
        subgraphs[nid] = subgraph
    return subgraphs


def _local_field_semantics(record: dict, value: dict, evidence: FrozenEvidence,
                           label: str, report: dict) -> list:
    registered = {field["field_id"]: field for field in record.get("fields", [])}
    merged = deepcopy(record.get("semantic", {}).get("key_fields_semantic", []))
    by_id = {field["field_id"]: field for field in merged}
    seen = set()
    for field in _list(value["key_fields_semantic"], f"{label}.key_fields_semantic"):
        field = _mapping(field, "local field semantic")
        _whitelist(field, _FIELD_FIELDS, "local field semantic")
        fid = _nonempty(field.get("field_id"), "field_id")
        if fid not in registered or fid in seen:
            _fail("invalid_reference", f"Unknown or duplicate local field {label}.{fid}")
        seen.add(fid)
        old = by_id.get(fid, {key: deepcopy(item) for key, item in registered[fid].items()
                             if key in _FIELD_FIELDS})
        _basis(field, old, f"{label}.{fid}")
        _strings(field, {"comment", "usage_note", "semantic_gap"}, f"{label}.{fid}")
        _evidence(field, evidence, f"{label}.{fid}")
        _require_support(field, old, _FIELD_FIELDS - {"field_id", "evidence"}, label, value.get("evidence"))
        proposed = deepcopy(old)
        _merge_values(proposed, field, label=f"{label}/field:{fid}", report=report,
                      evidence=value.get("evidence"))
        _check_local_lock(old, proposed, f"{label}.{fid}")
        _check_local_lock(registered[fid], {**registered[fid], **proposed}, f"{label}.{fid}")
        if fid in by_id:
            old.clear()
            old.update(proposed)
        else:
            merged.append(proposed)
            by_id[fid] = proposed
    return merged


def _local_mapping_key(mapping: dict, record: dict, records: dict, label: str) -> tuple:
    if record.get("kind") != "step":
        _fail("invalid_reference", f"Field mappings require a step record: {label}")
    source = _nonempty(mapping.get("from_local_id"), "from_local_id")
    target = _nonempty(mapping.get("to_local_id"), "to_local_id")
    if source not in record.get("read_local_ids", []) or target != record.get("write_local_id"):
        _fail("invalid_reference", f"Local mapping endpoints do not belong to step {label}")
    for lid, key in ((source, "from_field"), (target, "to_field")):
        fid = _nonempty(mapping.get(key), key)
        if lid not in records or fid not in {field["field_id"] for field in records[lid].get("fields", [])}:
            _fail("invalid_reference", f"Unknown local field {lid}.{fid}")
    return source, mapping["from_field"], target, mapping["to_field"]


def _local_mappings(record: dict, records: dict, value: dict, evidence: FrozenEvidence,
                    label: str, report: dict) -> list:
    merged = deepcopy(record.get("semantic", {}).get("field_mappings", []))
    by_key = {_local_mapping_key(item, record, records, label): item for item in merged}
    if len(by_key) != len(merged):
        _fail("invalid_reference", f"Duplicate existing local mappings for {label}")
    seen = set()
    for mapping in _list(value["field_mappings"], f"{label}.field_mappings"):
        mapping = _mapping(mapping, "local field mapping")
        _whitelist(mapping, _LOCAL_MAPPING_FIELDS, "local field mapping")
        key = _local_mapping_key(mapping, record, records, label)
        if key in seen:
            _fail("invalid_reference", f"Duplicate local field mapping for {label}: {key}")
        seen.add(key)
        old = by_key.get(key, {})
        _basis(mapping, old, label)
        _strings(mapping, {"note"}, label)
        _evidence(mapping, evidence, label)
        _require_support(mapping, old, _LOCAL_MAPPING_FIELDS - {"evidence"}, label, value.get("evidence"))
        proposed = deepcopy(old)
        _merge_values(proposed, mapping, label=f"{label}/mapping:{key}", report=report,
                      evidence=value.get("evidence"))
        _check_local_lock(old, proposed, f"{label}/mapping:{key}")
        if key in by_key:
            old.clear()
            old.update(proposed)
        else:
            merged.append(proposed)
            by_key[key] = proposed
    return merged


def _apply_pipeline_details(patch: dict, plan: dict, nodes: dict, subgraphs: dict,
                            evidence: FrozenEvidence, report: dict) -> None:
    for nid, details in _mapping(patch.get("pipeline_details", {}), "pipeline_details").items():
        if plan["ownership"]["nodes"].get(nid) != patch["shard_id"]:
            _fail("ownership_violation", f"Task {patch['shard_id']} does not own pipeline {nid}")
        if nid not in subgraphs:
            _fail("invalid_reference", f"Unknown pipeline {nid}")
        records = subgraphs[nid]["records"]
        original = deepcopy(subgraphs[nid])
        for lid, value in _mapping(details, f"pipeline {nid}").items():
            label = f"pipeline:{nid}/{lid}"
            if lid not in records:
                _fail("invalid_reference", f"Unknown pipeline record {label}")
            value = _mapping(value, label)
            _whitelist(value, _PIPELINE_FIELDS, label)
            record = records[lid]
            refs = list(_nested_evidence(value))
            if refs and not any(isinstance(ref, dict) and ref.get("source_version_id") == record["source_version_id"]
                                for ref in refs):
                _fail("invalid_evidence", f"Pipeline semantic evidence must include its own source version: {label}")
            old = record.get("semantic", {})
            _basis(value, old, label)
            _strings(value, {"summary"}, label)
            _evidence(value, evidence, label)
            _require_support(value, old, {"summary", "basis"}, label)
            if "key_fields_semantic" in value:
                value = {**value, "key_fields_semantic": _local_field_semantics(
                    record, value, evidence, label, report)}
            if "field_mappings" in value:
                value = {**value, "field_mappings": _local_mappings(
                    record, records, value, evidence, label, report)}
            proposed = deepcopy(old)
            _merge_values(proposed, value, label=label, report=report)
            _check_local_lock(old, proposed, label)
            _check_local_lock(record, {**record, "semantic": proposed}, label)
            record["semantic"] = proposed
        verification = normalize_verification_record(nodes[nid].get("verification"))
        if verification and verification["locked"] and original != subgraphs[nid]:
            _fail("locked_asset_change", f"Offline compilation cannot modify locked pipeline {nid}")


def _write_assets(root: Path, nodes: dict, edges: dict, texts: dict) -> None:
    for relative, key, values in (("graph/nodes.yaml", "nodes", nodes), ("graph/edges.yaml", "edges", edges)):
        path = root / relative
        original = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        original[key] = [values[k] for k in sorted(values)]
        path.write_text(yaml.dump(original, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False), encoding="utf-8")
    for path in sorted((root / "texts").glob("*.md")):
        # The loader has already checked the original frontmatter and unique IDs.
        front = re.match(r"\A---\s*\n(.*?)\n---(?:\n|$)", path.read_text(encoding="utf-8"), re.DOTALL)
        raw = yaml.load(front.group(1), Loader=_YAML_LOADER)
        value = deepcopy(texts[raw["text_id"]])
        body = value.pop("body", "")
        path.write_text("---\n" + yaml.dump(value, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False) + "---\n" + body.rstrip() + "\n", encoding="utf-8")


def compile_semantic_patches(
    bundle_root: str | Path,
    patches: Iterable[dict | str | Path],
    output_root: str | Path | None = None,
    *,
    preview: bool = False,
    view_context: dict | None = None,
    fast_check: bool = False,
    preloaded: tuple | None = None,
) -> dict[str, Any]:
    """Validate all patches, then publish a new catalog or return a dry-run report.

    Only one selected patch per task is accepted in a batch. Identical patch
    retries are deduplicated. Structural proposals are retained for a separate
    coordinated change, never applied as semantic edits.
    """
    bundle_root = Path(bundle_root).resolve()
    try:
        if preloaded is not None:
            plan, catalog_root, assets = preloaded
        else:
            plan = json.loads((bundle_root / "processing_plan.json").read_text(encoding="utf-8"))
            catalog_root = (bundle_root / plan["candidate_catalog"]).resolve()
            if not catalog_root.is_relative_to(bundle_root):
                _fail("invalid_plan", "Candidate catalog must stay inside its processing bundle")
            if plan.get("schema_version") not in SUPPORTED_PLAN_VERSIONS or plan.get("plan_id") != compute_plan_id(plan):
                _fail("invalid_plan", "Processing plan identity or schema is invalid")
            if catalog_fingerprint(catalog_root) != plan["baseline_fingerprint"]:
                _fail("stale_baseline", "Candidate catalog changed after task planning")
            assets = load_knowledge_assets(catalog_root)
            validate_processing_plan(plan, assets)
    except PatchValidationError:
        raise
    except (ValueError, KeyError, OSError, TypeError) as exc:
        _fail("invalid_plan", f"Cannot validate processing bundle: {exc}")
    selected = _prepare_patches(plan, patches)
    request = {"plan_id": plan["plan_id"], "patches": selected}
    if view_context is not None:
        request["view_context"] = view_context
    request_fingerprint = canonical_hash(request)
    output = Path(output_root).resolve() if output_root is not None else None
    if not preview and output is None:
        _fail("invalid_output", "output_root is required unless preview=True")
    if output is not None:
        if output == bundle_root or output.is_relative_to(catalog_root) or catalog_root.is_relative_to(output):
            _fail("invalid_output", "Output cannot replace or contain the input catalog")
        if output.exists() and not preview:
            receipt_path = output / _RECEIPT
            if receipt_path.is_file():
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if receipt.get("request_fingerprint") == request_fingerprint and receipt.get("output_files") == _file_map(output):
                    return {**receipt, "status": "already_applied"}
            _fail("output_exists", f"Output already exists or differs from this compile: {output}")
    report = {
        "schema_version": "1.0", "status": "preview" if preview else "compiled",
        "plan_id": plan["plan_id"], "baseline_fingerprint": plan["baseline_fingerprint"],
        "source_fingerprint": plan["source_fingerprint"], "request_fingerprint": request_fingerprint,
        "patch_ids": [p["patch_id"] for p in selected], "task_ids": [p["shard_id"] for p in selected],
        "changes": [], "conflicts": [], "structure_proposals": [], "issues": [],
        "view_context": deepcopy(view_context) if view_context is not None else {
            "active_shards": [task["shard_id"] for task in plan["tasks"]], "deferred_shards": [],
            "missing_shards": sorted({task["shard_id"] for task in plan["tasks"]} - {p["shard_id"] for p in selected})},
    }
    nodes = {nid: deepcopy(n.raw) for nid, n in assets.nodes.items()}
    edges = {eid: deepcopy(e.raw) for eid, e in assets.edges.items()}
    texts = {tid: {**deepcopy(t.raw), "body": t.body} for tid, t in assets.texts.items()}
    try:
        subgraphs = (deepcopy(assets.pipeline_subgraphs) if preloaded is not None and hasattr(assets, "pipeline_subgraphs")
                     else _read_pipeline_subgraphs(catalog_root, nodes))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        _fail("invalid_plan", f"Cannot read pipeline structures: {exc}")
    evidence = FrozenEvidence(catalog_root)
    for patch in selected:
        _apply_patch(patch, plan, nodes, edges, texts, evidence, report)
        _apply_pipeline_details(patch, plan, nodes, subgraphs, evidence, report)
    # Offline publication has no interactive confirmation channel. Apply the
    # same lock boundary as the live workspace before preview or publication.
    lock_diffs = []
    for nid, node in assets.nodes.items():
        lock_diffs.extend(detect_node_lock_diffs(nid, node.raw, nodes[nid]))
    for eid, edge in assets.edges.items():
        lock_diffs.extend(detect_edge_lock_diffs(eid, edge.raw, edges[eid]))
    for tid, text in assets.texts.items():
        lock_diffs.extend(detect_text_lock_diffs(tid, text.raw, text.body, texts[tid], texts[tid]['body']))
    if lock_diffs:
        _fail('locked_asset_change', 'Offline compilation cannot modify locked assets; use the confirmed workspace change flow',
              lock_diffs=lock_diffs)
    if output is not None and not preview:
        output.parent.mkdir(parents=True, exist_ok=True)
    # Stage on the same volume as output so the final rename publishes the
    # complete directory. TemporaryDirectory also removes failed staging.
    parent = output.parent if output is not None and not preview else None
    with TemporaryDirectory(prefix=".processing-compile-", dir=parent) as temporary:
        intended_parent = parent if parent is not None else Path(gettempdir()).resolve()
        if not Path(temporary).resolve().is_relative_to(intended_parent):
            _fail("invalid_output", "Compiler staging escaped its intended parent")
        stage = Path(temporary) / "catalog"
        if fast_check and preview and output is None:
            shutil.copytree(catalog_root, stage, ignore=shutil.ignore_patterns("processing"))
        else:
            shutil.copytree(catalog_root, stage)
            if catalog_fingerprint(stage) != plan["baseline_fingerprint"]:
                _fail("stale_baseline", "Candidate catalog changed during compilation")
        _write_assets(stage, nodes, edges, texts)
        for nid, subgraph in subgraphs.items():
            from .pipeline_graph import structural_fingerprint

            if structural_fingerprint(subgraph) != subgraph["structure_fingerprint"]:
                _fail("forbidden_field", f"Pipeline structure changed during semantic compilation: {nid}")
            path = stage / nodes[nid]["object"]["subgraph_ref"]
            path.write_text(json.dumps(subgraph, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            compiled_assets = load_knowledge_assets(stage)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            _fail("invalid_compiled_catalog", f"Compiled catalog failed validation: {exc}")
        report["view_context"].update(compiler_conflicts=deepcopy(report["conflicts"]),
                                      compiler_issues=deepcopy(report["issues"]))
        if fast_check and preview and output is None:
            report["view_status"] = {"status": "ready"}
            report["output_files"] = {}
            report["output_fingerprint"] = ""
        else:
            report["view_status"] = _refresh_views(compiled_assets, report["view_context"])
            report["output_files"] = _file_map(stage)
            report["output_fingerprint"] = canonical_hash(report["output_files"])
        if not preview:
            (stage / _RECEIPT).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            stage.rename(output)
    return report
