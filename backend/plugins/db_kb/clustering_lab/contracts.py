"""Content-bound inputs and common result validation, independent of clustering method."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..processing_contracts import canonical_hash

VERSION = "clustering-lab-1"


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Distinct temporary names allow independent runs to share the cache safely.
    encoded = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(encoded)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def fingerprint(value):
    # Reject non-JSON/nonfinite experiment parameters rather than hashing NaN.
    json.dumps(value, allow_nan=False)
    return canonical_hash(value)


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def contained(root, relative):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Experiment reference escapes its input directory")
    return path


def separate(output, *inputs):
    output = Path(output).resolve()
    for value in inputs:
        value = Path(value).resolve()
        if output.is_relative_to(value) or value.is_relative_to(output):
            raise ValueError("Experiment output must be separate from its inputs")
    return output


def seal_case(case):
    return {**case, "case_id": "case_" + fingerprint({k: v for k, v in case.items() if k != "case_id"})}


def load_case(root):
    root = Path(root).resolve()
    case = read_json(root / "case.json")
    if case.get("schema_version") != VERSION or case.get("case_id") != seal_case(case)["case_id"]:
        raise ValueError("Clustering case identity or schema mismatch")
    for unit in case["evidence_units"]:
        if file_hash(contained(root, unit["text_path"])) != unit["text_sha256"]:
            raise ValueError(f"Evidence changed: {unit['unit_id']}")
    for source in case.get("sources", []):
        if file_hash(contained(root, source["snapshot_path"])) != source["sha256"]:
            raise ValueError("Source snapshot changed")
    validate_result(case["baseline"], case)
    return case


def _strings(value, label):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ValueError(f"{label} must be a string list")
    if len(set(value)) != len(value):
        raise ValueError(f"Duplicate {label}")
    return value


def _references(record, key, allowed):
    values = _strings(record.get(key, []), key)
    if set(values) - allowed:
        raise ValueError(f"Unknown {key}: {sorted(set(values) - allowed)}")
    return values


def validate_result(result, case, *, allow_overlap=False, allow_unassigned=False):
    """Shard membership partitions core targets by default; relaxed modes allow shared/deferred tables."""
    allowed_fields = {"clusters", "domain_candidates", "decisions", "notes"}
    if allow_overlap or allow_unassigned:
        allowed_fields |= {"unassigned_node_ids", "shared_node_ids"}
    if not isinstance(result, dict) or set(result) - allowed_fields:
        raise ValueError("Invalid clustering result fields")
    targets = set(case["target_node_ids"])
    tables = {t["node_id"] for t in case["tables"]}
    documents = {d["document_id"] for d in case["documents"]}
    families = {f["family_id"] for f in case["families"]}
    evidence = {u["unit_id"] for u in case["evidence_units"]}
    clusters = result.get("clusters")
    if not isinstance(clusters, list):
        raise ValueError("clusters must be a list")
    assigned, ids = set(), set()
    for cluster in clusters:
        if not isinstance(cluster, dict):
            raise ValueError("cluster must be an object")
        cid = cluster.get("cluster_id")
        if not isinstance(cid, str) or not cid or cid in ids:
            raise ValueError("Cluster IDs must be unique nonempty strings")
        ids.add(cid)
        members = set(_references(cluster, "member_ids", targets))
        if not members or (not allow_overlap and (assigned & members)):
            raise ValueError("Cluster targets must have exactly one owner")
        assigned.update(members)
        if allow_overlap and "readonly_node_ids" in cluster:
            _references(cluster, "readonly_node_ids", tables)
        _references(cluster, "document_ids", documents)
        _references(cluster, "family_ids", families)
        _references(cluster, "evidence_unit_ids", evidence)
        if not isinstance(cluster.get("rationale"), str) or not cluster["rationale"].strip():
            raise ValueError("Each cluster requires a rationale")
    if not allow_unassigned:
        if assigned != targets:
            raise ValueError("Clustering result does not cover all core targets")
    else:
        unassigned = set(_references(result, "unassigned_node_ids", targets))
        if assigned & unassigned:
            raise ValueError("Assigned and unassigned targets must be disjoint")
        if "unassigned_node_ids" in result and (assigned | unassigned) != targets:
            raise ValueError("Assigned plus unassigned targets must cover all core targets")
    if allow_overlap and "shared_node_ids" in result:
        _references(result, "shared_node_ids", tables)
    domains = result.get("domain_candidates", [])
    if not isinstance(domains, list):
        raise ValueError("domain_candidates must be a list")
    domain_ids = set()
    for domain in domains:
        if not isinstance(domain, dict):
            raise ValueError("domain candidate must be an object")
        did = domain.get("candidate_id")
        if not isinstance(did, str) or not did or did in domain_ids:
            raise ValueError("Domain candidate IDs must be unique strings")
        domain_ids.add(did)
        if not any(_references(domain, key, allowed) for key, allowed in (
            ("node_ids", tables), ("document_ids", documents), ("family_ids", families))):
            raise ValueError("Domain candidate must reference at least one object")
        # Validate all types even when an earlier membership list is nonempty.
        for key, allowed in (("node_ids", tables), ("document_ids", documents), ("family_ids", families)):
            _references(domain, key, allowed)
        _references(domain, "evidence_unit_ids", evidence)
        if "score" in domain and (type(domain["score"]) not in (int, float)
                                  or not math.isfinite(domain["score"]) or not 0 <= domain["score"] <= 1):
            raise ValueError("Domain score must be finite and between zero and one")
    decisions = result.get("decisions", [])
    if not isinstance(decisions, list):
        raise ValueError("decisions must be a list")
    for decision in decisions:
        if not isinstance(decision, dict) or not isinstance(decision.get("reason"), str) or not decision["reason"].strip():
            raise ValueError("Each decision requires a reason")
        _references(decision, "node_ids", tables)
        _references(decision, "document_ids", documents)
        _references(decision, "evidence_unit_ids", evidence)
    fingerprint(result)


def validate_judgments(judgments, case):
    if not isinstance(judgments, dict) or judgments.get("case_id") != case["case_id"]:
        raise ValueError("Judgments must bind to the evaluated case")
    targets, seen = set(case["target_node_ids"]), {}
    pairs = judgments.get("pairs")
    if not isinstance(pairs, list):
        raise ValueError("Judgments require a pairs list")
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError("Judgment must be an object")
        a, b = pair.get("left"), pair.get("right")
        if a not in targets or b not in targets or a == b:
            raise ValueError("Judgment must reference two distinct core targets")
        key = tuple(sorted((a, b)))
        if key in seen or pair.get("expected") not in {"together", "separate"}:
            raise ValueError("Duplicate, contradictory or invalid judgment")
        if not isinstance(pair.get("reason"), str) or not pair["reason"].strip():
            raise ValueError("Judgment requires a source-based reason")
        seen[key] = pair["expected"]
    return pairs
