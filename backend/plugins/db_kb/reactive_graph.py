"""Reactive Waterfall Graph Indices, Fine-Grained Lock Gate, and Atomic Mutations for v0.2 KnowledgeAssets."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
import yaml

from plugins.db_kb.topology_layout import compute_topology_layout
from plugins.db_kb.processing_contracts import canonical_hash

if TYPE_CHECKING:
    from plugins.db_kb.asset_model import (
        DataObjectNode,
        KnowledgeAssets,
        ObjectRelationEdge,
        TextAsset,
    )

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_]+")
_AFFIRMATIVE_ANSWERS = {
    "confirm",
    "confirmed",
    "yes",
    "y",
    "ok",
    "true",
    "同意",
    "确认",
    "允许",
    "通过",
}


def _to_slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("_", raw.strip().lower()).strip("_")
    return cleaned or "unnamed"


def canonicalize_node_id(
    raw_id: str | None = None,
    *,
    existing_ids: set[str] | None = None,
    object_meta: dict[str, Any] | None = None,
) -> str:
    """Return a canonical `node_*` identifier while preserving existing loaded IDs."""
    if raw_id and existing_ids and raw_id in existing_ids:
        return raw_id
    if raw_id and raw_id.strip():
        candidate = raw_id.strip()
        if candidate.startswith("node_"):
            return candidate
        return f"node_{_to_slug(candidate)}"
    obj = object_meta or {}
    parts = [
        str(obj.get("database") or obj.get("catalog") or obj.get("environment") or "").strip(),
        str(obj.get("schema") or "").strip(),
        str(obj.get("name") or obj.get("fully_qualified_name") or "").strip(),
    ]
    non_empty = [_to_slug(p) for p in parts if p]
    if not non_empty:
        raise ValueError("node_id or object.name must be provided")
    return f"node_{'_'.join(non_empty)}"


def canonicalize_edge_id(
    raw_id: str | None = None,
    *,
    existing_ids: set[str] | None = None,
    kind: str = "lineage",
    from_node_id: str = "",
    to_node_id: str = "",
    node_ids: list[str] | None = None,
    transformation_id: str = "",
) -> str:
    """Return a canonical `edge_lin_*` or `edge_assoc_*` identifier."""
    if raw_id and existing_ids and raw_id in existing_ids:
        return raw_id
    if raw_id and raw_id.strip():
        candidate = raw_id.strip()
        if candidate.startswith("edge_"):
            return candidate
        return f"edge_{_to_slug(candidate)}"
    if kind == "lineage":
        f_slug = _to_slug(from_node_id.removeprefix("node_"))
        t_slug = _to_slug(to_node_id.removeprefix("node_"))
        base = f"edge_lin_{f_slug}__{t_slug}"
        if transformation_id.strip():
            return f"{base}__{_to_slug(transformation_id)}"
        return base
    endpoints = sorted(_to_slug(nid.removeprefix("node_")) for nid in (node_ids or []) if str(nid).strip())
    if len(endpoints) < 2:
        raise ValueError("association edge requires at least 2 node_ids")
    return f"edge_assoc_{'__'.join(endpoints)}"


def canonicalize_text_id(
    raw_id: str | None = None,
    *,
    existing_ids: set[str] | None = None,
    kind: str = "knowledge",
    title: str = "",
) -> str:
    """Return a canonical `text_<kind>_<slug>` identifier."""
    if raw_id and existing_ids and raw_id in existing_ids:
        return raw_id
    k_slug = _to_slug(kind or "knowledge")
    if raw_id and raw_id.strip():
        candidate = raw_id.strip()
        if candidate.startswith("text_"):
            return candidate
        return f"text_{k_slug}_{_to_slug(candidate)}"
    if title.strip():
        return f"text_{k_slug}_{_to_slug(title)}"
    raise ValueError("text_id or title must be provided")


def canonicalize_domain_id(
    raw_id: str,
    *,
    existing_ids: set[str] | None = None,
) -> str:
    """Return a canonical `dom_*` identifier while preserving existing domain keys."""
    cleaned = raw_id.strip()
    if not cleaned:
        raise ValueError("domain_id must be non-empty")
    if existing_ids and cleaned in existing_ids:
        return cleaned
    if cleaned.startswith("dom_"):
        return cleaned
    return f"dom_{_to_slug(cleaned)}"


def normalize_verification_record(
    raw_ver: dict[str, Any] | None,
    *,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    """Normalize a simplified VerificationRecord (`locked`, `verified_by`, `note`, `verified_at`).

    Rule:
    - `locked` is the ONLY field with deterministic write-lock semantics.
    - When `locked` is omitted (`None`), `verified_by == 'user_confirm'` defaults to `locked=True`,
      and all other `verified_by` values default to `locked=False`.
    """
    if raw_ver is None:
        return None
    if not isinstance(raw_ver, dict):
        raise ValueError("verification must be a mapping")
    verified_by = str(raw_ver.get("verified_by") or "").strip()
    explicit_locked = raw_ver.get("locked")
    if not verified_by:
        verified_by = "user_confirm" if explicit_locked is True else "agent_review"
    if isinstance(explicit_locked, bool):
        locked = explicit_locked
    else:
        locked = verified_by == "user_confirm"
    note = str(raw_ver.get("note") or "").strip()
    verified_at = str(
        raw_ver.get("verified_at")
        or (now_iso if now_iso is not None else datetime.now().astimezone().isoformat(timespec="seconds"))
    )
    return {
        "locked": locked,
        "verified_by": verified_by,
        "note": note,
        "verified_at": verified_at,
    }


def _strip_forbidden_shard_keys(payload: dict[str, Any]) -> None:
    """Enforce contract boundary: first-class assets and Domain never carry `shard_id`."""
    payload.pop("shard_id", None)
    payload.pop("shard", None)


def build_reactive_indices(assets: KnowledgeAssets) -> None:
    """Populate/refresh all 7 reactive waterfall indices on `KnowledgeAssets` in-place."""
    lineage_adj_out: dict[str, set[str]] = {nid: set() for nid in assets.nodes}
    lineage_adj_in: dict[str, set[str]] = {nid: set() for nid in assets.nodes}
    assoc_adj: dict[str, set[str]] = {nid: set() for nid in assets.nodes}
    transformation_index: dict[str, set[str]] = {}
    field_ref_index: dict[str, set[str]] = {}
    lock_index: dict[str, dict[str, Any]] = {}
    uncertainty_index: dict[str, dict[str, Any]] = {}

    # 1. Scan nodes & fields
    domain_index: dict[str, set[str]] = {
        d_id: {nid for nid in nids if nid in assets.nodes}
        for d_id, nids in (assets.domain_index or {}).items()
    }
    for d_id, d_meta in (assets.metadata.get("domains") or {}).items():
        domain_index.setdefault(d_id, set())
        if isinstance(d_meta, dict):
            for nid in d_meta.get("node_ids") or []:
                if nid in assets.nodes:
                    domain_index[d_id].add(nid)

    for nid, node in assets.nodes.items():
        n_raw = node.raw
        for d_id in n_raw.get("domain_ids") or []:
            domain_index.setdefault(d_id, set()).add(nid)

        # Indexing is a read: legacy records with unknown time must retain a stable fingerprint.
        n_ver = normalize_verification_record(n_raw.get("verification"), now_iso="")
        if n_ver:
            n_raw["verification"] = n_ver
            if n_ver["locked"]:
                lock_index[nid] = deepcopy(n_ver)

        n_basis = str(n_raw.get("basis") or "")
        if n_basis in ("pending", "conflict"):
            uncertainty_index[nid] = {
                "target_path": nid,
                "asset_kind": "node",
                "asset_id": nid,
                "node_id": nid,
                "basis": n_basis,
                "summary": str(n_raw.get("business_definition") or n_raw.get("title") or nid),
            }

        for f in n_raw.get("fields") or []:
            if not isinstance(f, dict) or not f.get("field_id"):
                continue
            fid = str(f["field_id"])
            f_path = f"{nid}#field.{fid}"
            field_ref_index.setdefault(f_path, set())
            f_ver = normalize_verification_record(f.get("verification"), now_iso="")
            if f_ver:
                f["verification"] = f_ver
                if f_ver["locked"]:
                    lock_index[f_path] = deepcopy(f_ver)
            f_basis = str(f.get("basis") or "")
            if f.get("semantic_gap") and not f_basis:
                f_basis = "conflict"
            elif f.get("timezone") == "unknown" and not f_basis:
                f_basis = "pending"
            if f_basis in ("pending", "conflict") and not (f_ver and f_ver["locked"]):
                uncertainty_index[f_path] = {
                    "target_path": f_path,
                    "asset_kind": "field",
                    "asset_id": nid,
                    "node_id": nid,
                    "field_id": fid,
                    "basis": f_basis,
                    "summary": str(f.get("semantic_gap") or f.get("usage_note") or f.get("comment") or f_path),
                }

    # 2. Scan edges & field_mappings
    for eid, edge in assets.edges.items():
        e_raw = edge.raw
        e_kind = str(e_raw.get("kind") or "")
        e_ver = normalize_verification_record(e_raw.get("verification"), now_iso="")
        if e_ver:
            e_raw["verification"] = e_ver
            if e_ver["locked"]:
                lock_index[eid] = deepcopy(e_ver)

        if e_kind == "lineage":
            u = str(e_raw.get("from_node_id") or "")
            v = str(e_raw.get("to_node_id") or "")
            if u:
                lineage_adj_out.setdefault(u, set()).add(eid)
            if v:
                lineage_adj_in.setdefault(v, set()).add(eid)
            tx_id = str(e_raw.get("transformation_id") or "").strip()
            if tx_id:
                transformation_index.setdefault(tx_id, set()).add(eid)
            for m in e_raw.get("field_mappings") or []:
                if not isinstance(m, dict):
                    continue
                ff = str(m.get("from_field") or "").strip()
                tf = str(m.get("to_field") or "").strip()
                m_path = f"{eid}#mapping.{ff}->{tf}"
                if u and ff:
                    field_ref_index.setdefault(f"{u}#field.{ff}", set()).add(m_path)
                if v and tf:
                    field_ref_index.setdefault(f"{v}#field.{tf}", set()).add(m_path)
                m_ver = normalize_verification_record(m.get("verification"), now_iso="")
                if m_ver:
                    m["verification"] = m_ver
                    if m_ver["locked"]:
                        lock_index[m_path] = deepcopy(m_ver)
                m_basis = str(m.get("basis") or "")
                if m_basis in ("pending", "conflict") and not (m_ver and m_ver["locked"]):
                    uncertainty_index[m_path] = {
                        "target_path": m_path,
                        "asset_kind": "field_mapping",
                        "asset_id": eid,
                        "node_id": u or v,
                        "basis": m_basis,
                        "summary": str(m.get("note") or m_path),
                    }
        elif e_kind == "association":
            nids = [str(x) for x in (e_raw.get("node_ids") or []) if str(x)]
            for nid in nids:
                assoc_adj.setdefault(nid, set()).add(eid)
            for idx, jk in enumerate(e_raw.get("join_keys") or []):
                if isinstance(jk, str):
                    for nid in nids:
                        field_ref_index.setdefault(f"{nid}#field.{jk}", set()).add(f"{eid}#join_key.{idx}")
                elif isinstance(jk, dict):
                    for nid in nids:
                        col = jk.get(nid) or jk.get("field") or jk.get("column")
                        if col:
                            field_ref_index.setdefault(f"{nid}#field.{col}", set()).add(f"{eid}#join_key.{idx}")

        e_basis = str(e_raw.get("basis") or "")
        if (e_basis in ("pending", "conflict") or (e_kind == "association" and e_raw.get("cardinality") == "unknown")) and not (e_ver and e_ver["locked"]):
            anchor_node = (
                str(e_raw.get("from_node_id") or "")
                if e_kind == "lineage"
                else str((e_raw.get("node_ids") or [""])[0])
            )
            uncertainty_index[eid] = {
                "target_path": eid,
                "asset_kind": "edge",
                "asset_id": eid,
                "node_id": anchor_node,
                "basis": e_basis if e_basis in ("pending", "conflict") else "pending",
                "summary": str(e_raw.get("summary") or f"Edge {eid} requires verification"),
            }

    # 3. Rebuild text_target_index & scan texts / claims
    text_target_index: dict[tuple[str, str], set[str]] = {}
    for tid, text in assets.texts.items():
        t_raw = text.raw
        t_ver = normalize_verification_record(t_raw.get("verification"), now_iso="")
        if t_ver:
            t_raw["verification"] = t_ver
            if t_ver["locked"]:
                lock_index[tid] = deepcopy(t_ver)

        linked_node_id = ""
        for link in t_raw.get("links") or []:
            if not isinstance(link, dict):
                continue
            ttype = str(link.get("target_type") or "")
            ttarget = str(link.get("target_id") or "")
            if ttype and ttarget:
                text_target_index.setdefault((ttype, ttarget), set()).add(tid)
                if ttype == "node" and not linked_node_id:
                    linked_node_id = ttarget
                elif ttype == "field":
                    if "#field." in ttarget:
                        n_part, _, f_part = ttarget.partition("#field.")
                        norm_dot = f"{n_part}.{f_part}"
                        norm_hash = ttarget
                    else:
                        n_part, _, f_part = ttarget.partition(".")
                        norm_dot = ttarget
                        norm_hash = f"{n_part}#field.{f_part}" if f_part else ttarget
                    text_target_index.setdefault(("field", norm_dot), set()).add(tid)
                    field_ref_index.setdefault(norm_hash, set()).add(tid)
                    if not linked_node_id:
                        linked_node_id = n_part

        for claim in t_raw.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            cid = str(claim.get("claim_id") or "")
            if not cid:
                continue
            c_path = f"{tid}#claim.{cid}"
            c_ver = normalize_verification_record(claim.get("verification"), now_iso="")
            if c_ver:
                claim["verification"] = c_ver
                if c_ver["locked"]:
                    lock_index[c_path] = deepcopy(c_ver)
            c_basis = str(claim.get("basis") or "")
            if c_basis in ("pending", "conflict") and not (c_ver and c_ver["locked"]):
                uncertainty_index[c_path] = {
                    "target_path": c_path,
                    "asset_kind": "claim",
                    "asset_id": tid,
                    "node_id": linked_node_id,
                    "basis": c_basis,
                    "summary": str(claim.get("statement") or claim.get("text") or c_path),
                }

    for pipeline_id, subgraph in assets.pipeline_subgraphs.items():
        pending = []
        for local_id, record in subgraph["records"].items():
            semantic = record.get("semantic", {})
            verification = normalize_verification_record(semantic.get("verification"), now_iso="")
            if verification and verification["locked"]:
                lock_index[f"{pipeline_id}#local.{local_id}"] = deepcopy(verification)
            if (semantic.get("basis") in {"pending", "conflict", "unknown"}
                    or (record.get('kind') == 'step' and record.get('semantic_requirement') != 'structural'
                        and not any(value for key, value in semantic.items()
                                    if key not in {'basis', 'evidence', 'verification'}))):
                pending.append(local_id)
        if pending or subgraph.get("diagnostics"):
            previous = uncertainty_index.get(pipeline_id, {})
            uncertainty_index[pipeline_id] = {
                "target_path": pipeline_id, "asset_kind": "node", "asset_id": pipeline_id,
                "node_id": pipeline_id, "basis": previous.get('basis', 'pending'), "granularity": "macro",
                "summary": f"Pipeline has {len(pending)} unresolved records and "
                           f"{len(subgraph.get('diagnostics', []))} structural diagnostics",
                "local_ids": pending,
                "internal_gap_count": len(pending) + len(subgraph.get('diagnostics', [])),
                "outer_uncertainty": previous,
            }

    assets.domain_index = domain_index
    assets.text_target_index = text_target_index
    assets.lineage_adj_out = lineage_adj_out
    assets.lineage_adj_in = lineage_adj_in
    assets.assoc_adj = assoc_adj
    assets.transformation_index = transformation_index
    assets.field_ref_index = field_ref_index
    assets.lock_index = lock_index
    assets.uncertainty_index = uncertainty_index


_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def persist_assets_to_disk(assets: KnowledgeAssets, *, clean_retired: bool = False) -> None:
    """Write complete authoritative files; transactional callers use a candidate root.

    Immutable source/code files are never modified. ``clean_retired`` is reserved
    for complete candidate snapshots, where removed text/pipeline files must not
    survive and reappear during cold loading.
    """
    root = assets.root
    root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / "catalog.yaml"
    if not manifest_path.exists() and (root / "kb.yaml").exists():
        manifest_path = root / "kb.yaml"
    manifest_data = deepcopy(assets.metadata)
    cid = str(manifest_data.get("catalog_id") or manifest_data.get("kb_id") or "default_catalog")
    manifest_data["catalog_id"] = cid
    manifest_data["kb_id"] = cid
    manifest_data["format_version"] = "0.2"
    manifest_path.write_text(
        yaml.dump(manifest_data, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    graph_dir = root / "graph"
    graph_dir.mkdir(parents=True, exist_ok=True)
    nodes_list = [deepcopy(n.raw) for _, n in sorted(assets.nodes.items())]
    edges_list = [deepcopy(e.raw) for _, e in sorted(assets.edges.items())]
    (graph_dir / "nodes.yaml").write_text(
        yaml.dump({"nodes": nodes_list}, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (graph_dir / "edges.yaml").write_text(
        yaml.dump({"edges": edges_list}, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    texts_dir = root / "texts"
    texts_dir.mkdir(parents=True, exist_ok=True)
    for tid, text in sorted(assets.texts.items()):
        if not tid or Path(tid).name != tid or any(char in tid for char in ("/", "\\")):
            raise ValueError(f"Invalid text filename identity: {tid}")
        fm = yaml.dump(deepcopy(text.raw), Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False).strip()
        body = (text.body or "").strip()
        md_content = f"---\n{fm}\n---\n\n{body}\n" if body else f"---\n{fm}\n---\n"
        (texts_dir / f"{tid}.md").write_text(md_content, encoding="utf-8")

    pipeline_dir = graph_dir / "pipelines"
    expected_pipelines = set()
    for nid, graph in sorted(assets.pipeline_subgraphs.items()):
        if not nid or Path(nid).name != nid or any(char in nid for char in ("/", "\\")):
            raise ValueError(f"Invalid pipeline filename identity: {nid}")
        expected = f"graph/pipelines/{nid}.json"
        node = assets.nodes.get(nid)
        if not node or node.raw.get("object", {}).get("subgraph_ref") != expected:
            raise ValueError(f"Invalid pipeline subgraph reference: {nid}")
        path = (root / expected).resolve()
        if not path.is_relative_to(pipeline_dir.resolve()):
            raise ValueError(f"Pipeline path escapes Catalog: {nid}")
        path.parent.mkdir(parents=True, exist_ok=True)
        import json
        path.write_text(json.dumps(graph, ensure_ascii=False, indent=2), encoding="utf-8")
        expected_pipelines.add(path)
    if clean_retired:
        expected_texts = {texts_dir / f"{tid}.md" for tid in assets.texts}
        for path in texts_dir.glob("*.md"):
            if path not in expected_texts:
                path.unlink()
        for path in pipeline_dir.glob("*.json"):
            if path.resolve() not in expected_pipelines:
                path.unlink()


def lock_proposal_diff_page(
    proposal_id: str,
    diffs: list[dict[str, Any]],
    *,
    offset: int = 0,
    limit: int = 20,
    expected_diff_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Return a bounded review page without changing the staged mutation."""
    if type(offset) is not int or offset < 0:
        raise ValueError("Lock diff offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Lock diff limit must be an integer from 1 to 100")
    fingerprint = canonical_hash(diffs)
    if expected_diff_fingerprint is not None and expected_diff_fingerprint != fingerprint:
        raise ValueError("Lock proposal diff fingerprint changed; restart the review")
    page = deepcopy(diffs[offset:offset + limit])
    next_offset = offset + len(page)
    return {
        "diff_count": len(diffs),
        "diff_summary": page,
        "diff_fingerprint": fingerprint,
        "offset": offset,
        "limit": limit,
        "returned": len(page),
        "partial": len(page) < len(diffs),
        "next_query": ({
            "method": "GET",
            "path": f"/api/plugins/db_kb/locks/{proposal_id}/diffs",
            "params": {"offset": next_offset, "limit": limit,
                       "expected_diff_fingerprint": fingerprint},
        } if next_offset < len(diffs) else None),
    }


@dataclass
class PendingLockProposal:
    proposal_id: str
    asset_kind: str  # "node" | "edge" | "text"
    asset_id: str
    proposed_raw: dict[str, Any]
    proposed_body: str
    diff_summary: list[dict[str, Any]]
    created_at: str = field(
        default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds")
    )
    status: str = "pending"  # "pending" | "confirmed" | "rejected"

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "asset_kind": self.asset_kind,
            "asset_id": self.asset_id,
            "diff_summary": deepcopy(self.diff_summary),
            "created_at": self.created_at,
            "status": self.status,
        }


def _protected_payload_without_meta(item: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    cleaned = deepcopy(item)
    cleaned.pop("verification", None)
    return cleaned


def detect_node_lock_diffs(
    node_id: str,
    old_raw: dict[str, Any] | None,
    new_raw: dict[str, Any],
) -> list[dict[str, Any]]:
    """Detect any attempt to modify or unlock a `locked: true` node or field."""
    if not old_raw:
        return []
    diffs: list[dict[str, Any]] = []
    old_ver = normalize_verification_record(old_raw.get("verification"))
    new_ver = normalize_verification_record(new_raw.get("verification"))
    if old_ver and old_ver["locked"]:
        if new_ver is None or not new_ver["locked"]:
            diffs.append(
                {
                    "target_path": node_id,
                    "action": "unlock",
                    "existing_lock_note": old_ver.get("note", ""),
                    "before": {"locked": True, "note": old_ver.get("note", "")},
                    "after": {"locked": False, "note": (new_ver or {}).get("note", "")},
                }
            )
        else:
            for key in ("title", "business_definition", "position", "object"):
                if old_raw.get(key) != new_raw.get(key):
                    diffs.append(
                        {
                            "target_path": node_id,
                            "action": "modify_locked",
                            "existing_lock_note": old_ver.get("note", ""),
                            "before": {key: old_raw.get(key)},
                            "after": {key: new_raw.get(key)},
                        }
                    )
                    break

    old_fields = {
        str(f["field_id"]): f
        for f in (old_raw.get("fields") or [])
        if isinstance(f, dict) and f.get("field_id")
    }
    new_fields = {
        str(f["field_id"]): f
        for f in (new_raw.get("fields") or [])
        if isinstance(f, dict) and f.get("field_id")
    }
    for fid, old_f in old_fields.items():
        f_ver = normalize_verification_record(old_f.get("verification"))
        if not (f_ver and f_ver["locked"]):
            continue
        f_path = f"{node_id}#field.{fid}"
        new_f = new_fields.get(fid)
        if new_f is None:
            diffs.append(
                {
                    "target_path": f_path,
                    "action": "delete_locked",
                    "existing_lock_note": f_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_f),
                    "after": None,
                }
            )
            continue
        new_f_ver = normalize_verification_record(new_f.get("verification"))
        if new_f_ver is None or not new_f_ver["locked"]:
            diffs.append(
                {
                    "target_path": f_path,
                    "action": "unlock",
                    "existing_lock_note": f_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_f),
                    "after": _protected_payload_without_meta(new_f),
                }
            )
        elif _protected_payload_without_meta(old_f) != _protected_payload_without_meta(new_f):
            diffs.append(
                {
                    "target_path": f_path,
                    "action": "modify_locked",
                    "existing_lock_note": f_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_f),
                    "after": _protected_payload_without_meta(new_f),
                }
            )
    return diffs


def detect_edge_lock_diffs(
    edge_id: str,
    old_raw: dict[str, Any] | None,
    new_raw: dict[str, Any],
) -> list[dict[str, Any]]:
    """Detect any attempt to modify or unlock a `locked: true` edge or field_mapping."""
    if not old_raw:
        return []
    diffs: list[dict[str, Any]] = []
    old_ver = normalize_verification_record(old_raw.get("verification"))
    new_ver = normalize_verification_record(new_raw.get("verification"))
    if old_ver and old_ver["locked"]:
        if new_ver is None or not new_ver["locked"]:
            diffs.append(
                {
                    "target_path": edge_id,
                    "action": "unlock",
                    "existing_lock_note": old_ver.get("note", ""),
                    "before": {"locked": True, "summary": old_raw.get("summary")},
                    "after": {"locked": False, "summary": new_raw.get("summary")},
                }
            )
        else:
            for key in ("kind", "from_node_id", "to_node_id", "node_ids", "summary", "cardinality", "join_keys"):
                if old_raw.get(key) != new_raw.get(key):
                    diffs.append(
                        {
                            "target_path": edge_id,
                            "action": "modify_locked",
                            "existing_lock_note": old_ver.get("note", ""),
                            "before": {key: old_raw.get(key)},
                            "after": {key: new_raw.get(key)},
                        }
                    )
                    break

    old_mappings = {
        f"{m.get('from_field', '')}->{m.get('to_field', '')}": m
        for m in (old_raw.get("field_mappings") or [])
        if isinstance(m, dict)
    }
    new_mappings = {
        f"{m.get('from_field', '')}->{m.get('to_field', '')}": m
        for m in (new_raw.get("field_mappings") or [])
        if isinstance(m, dict)
    }
    for m_key, old_m in old_mappings.items():
        m_ver = normalize_verification_record(old_m.get("verification"))
        if not (m_ver and m_ver["locked"]):
            continue
        m_path = f"{edge_id}#mapping.{m_key}"
        new_m = new_mappings.get(m_key)
        if new_m is None:
            diffs.append(
                {
                    "target_path": m_path,
                    "action": "delete_locked",
                    "existing_lock_note": m_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_m),
                    "after": None,
                }
            )
            continue
        new_m_ver = normalize_verification_record(new_m.get("verification"))
        if new_m_ver is None or not new_m_ver["locked"]:
            diffs.append(
                {
                    "target_path": m_path,
                    "action": "unlock",
                    "existing_lock_note": m_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_m),
                    "after": _protected_payload_without_meta(new_m),
                }
            )
        elif _protected_payload_without_meta(old_m) != _protected_payload_without_meta(new_m):
            diffs.append(
                {
                    "target_path": m_path,
                    "action": "modify_locked",
                    "existing_lock_note": m_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_m),
                    "after": _protected_payload_without_meta(new_m),
                }
            )
    return diffs


def detect_text_lock_diffs(
    text_id: str,
    old_raw: dict[str, Any] | None,
    old_body: str,
    new_raw: dict[str, Any],
    new_body: str,
) -> list[dict[str, Any]]:
    """Detect any attempt to modify or unlock a `locked: true` TextAsset or claim."""
    if not old_raw:
        return []
    diffs: list[dict[str, Any]] = []
    old_ver = normalize_verification_record(old_raw.get("verification"))
    new_ver = normalize_verification_record(new_raw.get("verification"))
    if old_ver and old_ver["locked"]:
        if new_ver is None or not new_ver["locked"]:
            diffs.append(
                {
                    "target_path": text_id,
                    "action": "unlock",
                    "existing_lock_note": old_ver.get("note", ""),
                    "before": {"locked": True, "title": old_raw.get("title"), "body": old_body},
                    "after": {"locked": False, "title": new_raw.get("title"), "body": new_body},
                }
            )
        elif old_body.strip() != new_body.strip() or old_raw.get("title") != new_raw.get("title"):
            diffs.append(
                {
                    "target_path": text_id,
                    "action": "modify_locked",
                    "existing_lock_note": old_ver.get("note", ""),
                    "before": {"title": old_raw.get("title"), "body": old_body},
                    "after": {"title": new_raw.get("title"), "body": new_body},
                }
            )

    old_claims = {
        str(c["claim_id"]): c
        for c in (old_raw.get("claims") or [])
        if isinstance(c, dict) and c.get("claim_id")
    }
    new_claims = {
        str(c["claim_id"]): c
        for c in (new_raw.get("claims") or [])
        if isinstance(c, dict) and c.get("claim_id")
    }
    for cid, old_c in old_claims.items():
        c_ver = normalize_verification_record(old_c.get("verification"))
        if not (c_ver and c_ver["locked"]):
            continue
        c_path = f"{text_id}#claim.{cid}"
        new_c = new_claims.get(cid)
        if new_c is None:
            diffs.append(
                {
                    "target_path": c_path,
                    "action": "delete_locked",
                    "existing_lock_note": c_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_c),
                    "after": None,
                }
            )
            continue
        new_c_ver = normalize_verification_record(new_c.get("verification"))
        if new_c_ver is None or not new_c_ver["locked"]:
            diffs.append(
                {
                    "target_path": c_path,
                    "action": "unlock",
                    "existing_lock_note": c_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_c),
                    "after": _protected_payload_without_meta(new_c),
                }
            )
        elif _protected_payload_without_meta(old_c) != _protected_payload_without_meta(new_c):
            diffs.append(
                {
                    "target_path": c_path,
                    "action": "modify_locked",
                    "existing_lock_note": c_ver.get("note", ""),
                    "before": _protected_payload_without_meta(old_c),
                    "after": _protected_payload_without_meta(new_c),
                }
            )
    return diffs


def format_lock_diff_question(asset_id: str, diffs: list[dict[str, Any]]) -> str:
    lines = [
        f"【锁定资产修改/解锁确认】目标资产 `{asset_id}` 涉及 {len(diffs)} 处已锁定 (`locked: true`) 内容变更：",
    ]
    for idx, d in enumerate(diffs, 1):
        lines.append(
            f"{idx}. 路径: `{d['target_path']}` | 动作: `{d['action']}` | 原锁定说明: {d.get('existing_lock_note') or '无'}\n"
            f"   - 修改前: {d['before']}\n"
            f"   - 拟改为: {d['after']}"
        )
    lines.append("请确认是否允许此修改？（回复 `确认` / `同意` / `confirm` 允许生效，其他回复拒绝）")
    return "\n".join(lines)


def try_interactive_web_qa_confirmation(asset_id: str, diffs: list[dict[str, Any]]) -> bool | None:
    """If session Web QA is enabled, ask the user synchronously and return True/False.
    If Web QA is not enabled, return None so caller stages a PendingLockProposal.
    """
    from core.web_qa import ask as web_qa_ask, enabled as web_qa_enabled

    if not web_qa_enabled():
        return None
    question = format_lock_diff_question(asset_id, diffs)
    res = web_qa_ask(question)
    if "response" not in res:
        return False
    answer = str(res.get("response") or "").strip().lower()
    return answer in _AFFIRMATIVE_ANSWERS


def _compute_node_layer_map(assets: KnowledgeAssets) -> dict[str, dict[str, Any]]:
    """Compute topological layer_index and SCC supernode metadata for all nodes."""
    declared_stages: dict[str, str] = {}
    for nid, node in assets.nodes.items():
        pos = node.raw.get("position") if isinstance(node.raw.get("position"), dict) else {}
        stage = str(pos.get("stage") or "unknown")
        declared_stages[nid] = stage if stage in {"upstream", "reference", "intermediate", "result", "unknown"} else "unknown"
    lineage_pairs = [
        (str(e.raw["from_node_id"]), str(e.raw["to_node_id"]))
        for e in assets.edges.values()
        if e.raw.get("kind") == "lineage"
        and e.raw.get("from_node_id") in assets.nodes
        and e.raw.get("to_node_id") in assets.nodes
    ]
    assoc_groups = [
        [str(x) for x in (e.raw.get("node_ids") or []) if str(x) in assets.nodes]
        for e in assets.edges.values()
        if e.raw.get("kind") == "association"
    ]
    layout = compute_topology_layout(declared_stages, lineage_pairs, assoc_groups)
    return layout.nodes


def run_waterfall_check(
    assets: KnowledgeAssets,
    *,
    mode: str = "downstream_cone",
    seed_paths: list[str] | None = None,
    domain: str | None = None,
    max_hops: int = 2,
    top_k: int = 5,
) -> dict[str, Any]:
    """Execute Deterministic Waterfall Downstream Verification on `KnowledgeAssets`.

    Modes:
      - `downstream_cone`: From `seed_paths` (or domain nodes), run 1-hop lateral association
        checks and vertical topological waterfall checks along `lineage` edges and mounted texts.
      - `headwater_bottlenecks`: Rank all unresolved uncertainties by downstream waterfall taint
        cone size (`waterfall_taint_cone_size`) and upstream `layer_index`.
    """
    build_reactive_indices(assets)
    layout_map = _compute_node_layer_map(assets)

    if mode == "headwater_bottlenecks":
        recommendations: list[dict[str, Any]] = []
        for target_path, u_info in assets.uncertainty_index.items():
            anchor_node = str(u_info.get("node_id") or "")
            if domain:
                dom_nodes = assets.domain_index.get(domain, set())
                if anchor_node and anchor_node not in dom_nodes:
                    continue
            # Traverse downstream cone from anchor_node
            visited_nodes: set[str] = set()
            visited_edges: set[str] = set()
            affected_texts: set[str] = set()
            if anchor_node and anchor_node in assets.nodes:
                queue = [anchor_node]
                while queue:
                    curr = queue.pop(0)
                    for eid in sorted(assets.lineage_adj_out.get(curr, set())):
                        visited_edges.add(eid)
                        edge_raw = assets.edges[eid].raw
                        nxt = str(edge_raw.get("to_node_id") or "")
                        if nxt and nxt not in visited_nodes and nxt != anchor_node:
                            visited_nodes.add(nxt)
                            queue.append(nxt)
            # Collect mounted texts on target_path and downstream cone
            for ref in assets.field_ref_index.get(target_path, set()):
                if ref in assets.texts:
                    affected_texts.add(ref)
            for nid in {anchor_node, *visited_nodes}:
                if not nid:
                    continue
                affected_texts.update(assets.text_target_index.get(("node", nid), set()))
            for eid in visited_edges:
                affected_texts.update(assets.text_target_index.get(("edge", eid), set()))

            layer_idx = (
                int(layout_map.get(anchor_node, {}).get("layer_index", 0))
                if anchor_node in layout_map
                else 0
            )
            cone_size = len(visited_nodes) + len(visited_edges) + 2 * len(affected_texts)
            recommendations.append(
                {
                    "target_path": target_path,
                    "asset_kind": u_info["asset_kind"],
                    "asset_id": u_info["asset_id"],
                    "node_id": anchor_node,
                    "basis": u_info["basis"],
                    "layer_index": layer_idx,
                    "waterfall_taint_cone_size": cone_size,
                    "downstream_nodes": sorted(visited_nodes),
                    "downstream_edges": sorted(visited_edges),
                    "affected_texts": sorted(affected_texts),
                    "summary": u_info["summary"],
                }
            )

        recommendations.sort(
            key=lambda item: (
                -item["waterfall_taint_cone_size"],
                item["layer_index"],
                item["target_path"],
            )
        )
        for rank, rec in enumerate(recommendations[: max(1, top_k)], 1):
            rec["rank"] = rank
        return {
            "mode": "headwater_bottlenecks",
            **({"granularity": "macro"} if assets.pipeline_subgraphs else {}),
            "domain": domain,
            "open_uncertainty_count": len(assets.uncertainty_index),
            "headwater_probe_recommendations": recommendations[: max(1, top_k)],
        }

    # Default: mode == "downstream_cone"
    seed_nodes: set[str] = set()
    seed_fields: dict[str, set[str]] = {}  # node_id -> {field_id}
    raw_seeds = list(seed_paths or [])
    if not raw_seeds:
        if domain and domain in assets.domain_index:
            seed_nodes = set(assets.domain_index[domain])
        else:
            seed_nodes = set(assets.nodes.keys())
    else:
        for sp in raw_seeds:
            base_id, sep, sub = sp.partition("#")
            if base_id in assets.nodes:
                seed_nodes.add(base_id)
                if sep and sub.startswith("field."):
                    fid = sub.removeprefix("field.")
                    if fid:
                        seed_fields.setdefault(base_id, set()).add(fid)
            elif base_id in assets.edges:
                e_raw = assets.edges[base_id].raw
                if e_raw.get("kind") == "lineage":
                    if e_raw.get("from_node_id") in assets.nodes:
                        seed_nodes.add(str(e_raw["from_node_id"]))
                    if e_raw.get("to_node_id") in assets.nodes:
                        seed_nodes.add(str(e_raw["to_node_id"]))
                else:
                    for nid in e_raw.get("node_ids") or []:
                        if nid in assets.nodes:
                            seed_nodes.add(str(nid))

    consistency_issues: list[dict[str, Any]] = []
    raw_review_items: list[dict[str, Any]] = []

    # 1. Lateral 1-Hop Association Check on seed_nodes
    checked_assoc_edges: set[str] = set()
    for nid in sorted(seed_nodes):
        for eid in sorted(assets.assoc_adj.get(nid, set())):
            if eid in checked_assoc_edges:
                continue
            checked_assoc_edges.add(eid)
            e_raw = assets.edges[eid].raw
            nids = [str(x) for x in (e_raw.get("node_ids") or []) if str(x) in assets.nodes]
            for jk in e_raw.get("join_keys") or []:
                col_name = jk if isinstance(jk, str) else str(jk.get("field") or jk.get("column") or "")
                if not col_name:
                    continue
                for ep_nid in nids:
                    ep_fields = {
                        str(f.get("field_id"))
                        for f in (assets.nodes[ep_nid].raw.get("fields") or [])
                        if isinstance(f, dict) and f.get("field_id")
                    }
                    if ep_fields and col_name not in ep_fields:
                        consistency_issues.append(
                            {
                                "code": "MISSING_JOIN_KEY_FIELD",
                                "severity": "warning",
                                "target_path": eid,
                                "node_id": ep_nid,
                                "field_id": col_name,
                                "message": f"关联边 {eid} 声明的关联键 `{col_name}` 在节点 `{ep_nid}` 的字段列表中不存在",
                            }
                        )
            if e_raw.get("cardinality") == "unknown" or e_raw.get("basis") in ("pending", "conflict"):
                ep_layer = min(
                    (int(layout_map.get(ep, {}).get("layer_index", 0)) for ep in nids),
                    default=0,
                )
                raw_review_items.append(
                    {
                        "hop": 1,
                        "layer_index": ep_layer,
                        "order_kind": 0,
                        "target_path": eid,
                        "code": "LATERAL_ASSOCIATION_REVIEW",
                        "basis": str(e_raw.get("basis") or "pending"),
                        "locked": eid in assets.lock_index,
                        "message": f"同层关联边 `{eid}` 存在待核实基数或关联口径",
                    }
                )

    # 2. Vertical Waterfall Cascade along lineage_adj_out (ordered by layer_index)
    node_hops: dict[str, int] = {nid: 0 for nid in seed_nodes}
    frontier: list[str] = sorted(
        seed_nodes,
        key=lambda n: (int(layout_map.get(n, {}).get("layer_index", 0)), n),
    )
    visited_lineage_edges: set[str] = set()
    checked_tx_groups: set[str] = set()

    while frontier:
        u = frontier.pop(0)
        curr_hop = node_hops[u]
        if curr_hop >= max(1, max_hops):
            continue
        u_raw = assets.nodes[u].raw
        u_layer = int(layout_map.get(u, {}).get("layer_index", 0))
        u_fields_map = {
            str(f["field_id"]): f
            for f in (u_raw.get("fields") or [])
            if isinstance(f, dict) and f.get("field_id")
        }
        u_uncertain = u in assets.uncertainty_index
        focused_u_fields = seed_fields.get(u)

        for eid in sorted(assets.lineage_adj_out.get(u, set())):
            if eid in visited_lineage_edges:
                continue
            visited_lineage_edges.add(eid)
            e_raw = assets.edges[eid].raw
            v = str(e_raw.get("to_node_id") or "")
            if v not in assets.nodes:
                continue
            v_raw = assets.nodes[v].raw
            v_layer = int(layout_map.get(v, {}).get("layer_index", u_layer + 1))
            v_fields_map = {
                str(f["field_id"]): f
                for f in (v_raw.get("fields") or [])
                if isinstance(f, dict) and f.get("field_id")
            }

            # Check shared transformation_id group consistency
            tx_id = str(e_raw.get("transformation_id") or "").strip()
            if tx_id and tx_id not in checked_tx_groups:
                checked_tx_groups.add(tx_id)
                tx_edges = assets.transformation_index.get(tx_id, set())
                tx_bases = {str(assets.edges[te].raw.get("basis") or "direct") for te in tx_edges}
                if "conflict" in tx_bases and len(tx_bases) > 1:
                    consistency_issues.append(
                        {
                            "code": "TRANSFORMATION_GROUP_CONFLICT",
                            "severity": "warning",
                            "target_path": eid,
                            "transformation_id": tx_id,
                            "message": f"共享转换过程 `{tx_id}` 的多条输入边存在不一致的可靠性状态 {sorted(tx_bases)}",
                        }
                    )

            mappings = [m for m in (e_raw.get("field_mappings") or []) if isinstance(m, dict)]
            edge_touched = False
            for m in mappings:
                ff = str(m.get("from_field") or "").strip()
                tf = str(m.get("to_field") or "").strip()
                if focused_u_fields and ff and ff not in focused_u_fields:
                    continue
                edge_touched = True
                m_path = f"{eid}#mapping.{ff}->{tf}"

                if u_fields_map and ff and ff not in u_fields_map:
                    consistency_issues.append(
                        {
                            "code": "MISSING_UPSTREAM_FIELD",
                            "severity": "error",
                            "target_path": m_path,
                            "message": f"血缘边 `{eid}` 引用了上游节点 `{u}` 不存在的字段 `{ff}`",
                        }
                    )
                if v_fields_map and tf and tf not in v_fields_map:
                    consistency_issues.append(
                        {
                            "code": "MISSING_DOWNSTREAM_FIELD",
                            "severity": "error",
                            "target_path": m_path,
                            "message": f"血缘边 `{eid}` 引用了下游节点 `{v}` 不存在的字段 `{tf}`",
                        }
                    )

                # Reliability Ceiling & Downstream Lock Conflict Check
                up_f_path = f"{u}#field.{ff}"
                down_f_path = f"{v}#field.{tf}"
                up_tainted = u_uncertain or (up_f_path in assets.uncertainty_index)
                down_f = v_fields_map.get(tf) or {}
                down_basis = str(down_f.get("basis") or v_raw.get("basis") or "direct")
                headwater_src = up_f_path if up_f_path in assets.uncertainty_index else u
                if up_tainted:
                    locked_down_targets = [
                        p for p in (m_path, down_f_path, v)
                        if p and p in assets.lock_index
                    ]
                    if locked_down_targets:
                        for l_target in locked_down_targets:
                            consistency_issues.append(
                                {
                                    "code": "LOCK_CONFLICT",
                                    "severity": "warning",
                                    "headwater_source": headwater_src,
                                    "target_path": l_target,
                                    "message": f"上游 `{headwater_src}` 处于待确认/冲突状态，而下游 `{l_target}` 已锁定 (`locked: true`)，存在口径锁冲突风险需核对",
                                }
                            )
                    elif down_basis in ("direct", "inferred"):
                        consistency_issues.append(
                            {
                                "code": "UPSTREAM_TAINTED",
                                "severity": "warning",
                                "headwater_source": headwater_src,
                                "target_path": down_f_path,
                                "message": f"上游 `{up_f_path}` 处于待确认/冲突状态，下游映射字段 `{down_f_path}` 受到瀑布传导影响需复核",
                            }
                        )

                raw_review_items.append(
                    {
                        "hop": curr_hop + 1,
                        "layer_index": u_layer,
                        "order_kind": 0,
                        "target_path": m_path,
                        "code": "DOWNSTREAM_MAPPING_REVIEW",
                        "basis": str(m.get("basis") or e_raw.get("basis") or "direct"),
                        "locked": m_path in assets.lock_index,
                        "message": f"核对上游 `{u}.{ff}` 到下游 `{v}.{tf}` 的血缘映射规则与过滤口径",
                    }
                )
                if tf:
                    seed_fields.setdefault(v, set()).add(tf)
                    raw_review_items.append(
                        {
                            "hop": curr_hop + 1,
                            "layer_index": v_layer,
                            "order_kind": 1,
                            "target_path": down_f_path,
                            "code": "DOWNSTREAM_FIELD_REVIEW",
                            "basis": str(down_f.get("basis") or v_raw.get("basis") or "direct"),
                            "locked": down_f_path in assets.lock_index,
                            "message": f"检查下游节点 `{v}` 字段 `{tf}` 的口径说明与下游依赖",
                        }
                    )

            if not mappings or edge_touched or not focused_u_fields:
                if not mappings:
                    if u_uncertain:
                        for l_target in (eid, v):
                            if l_target in assets.lock_index:
                                consistency_issues.append(
                                    {
                                        "code": "LOCK_CONFLICT",
                                        "severity": "warning",
                                        "headwater_source": u,
                                        "target_path": l_target,
                                        "message": f"上游节点 `{u}` 处于待确认/冲突状态，而下游 `{l_target}` 已锁定 (`locked: true`)，存在口径锁冲突风险需核对",
                                    }
                                )
                    raw_review_items.append(
                        {
                            "hop": curr_hop + 1,
                            "layer_index": u_layer,
                            "order_kind": 0,
                            "target_path": eid,
                            "code": "DOWNSTREAM_EDGE_REVIEW",
                            "basis": str(e_raw.get("basis") or "direct"),
                            "locked": eid in assets.lock_index,
                            "message": f"检查从 `{u}` 到 `{v}` 的血缘边 `{eid}` 加工摘要",
                        }
                    )
                    raw_review_items.append(
                        {
                            "hop": curr_hop + 1,
                            "layer_index": v_layer,
                            "order_kind": 1,
                            "target_path": v,
                            "code": "DOWNSTREAM_NODE_REVIEW",
                            "basis": str(v_raw.get("basis") or "direct"),
                            "locked": v in assets.lock_index,
                            "message": f"检查下游目标表 `{v}` 的业务定义与状态",
                        }
                    )
                if v not in node_hops or node_hops[v] > curr_hop + 1:
                    node_hops[v] = curr_hop + 1
                    frontier.append(v)
                    frontier.sort(
                        key=lambda n: (int(layout_map.get(n, {}).get("layer_index", 0)), n)
                    )

    # 3. Leaf Channel: Mounted TextAssets on seed and reached nodes/fields/edges
    reached_nodes = set(node_hops.keys())
    mounted_text_Candidates: list[tuple[int, str, str]] = []  # (layer_index, tid, mount_anchor)
    for nid in sorted(reached_nodes):
        n_layer = int(layout_map.get(nid, {}).get("layer_index", 0))
        for tid in sorted(assets.text_target_index.get(("node", nid), set())):
            mounted_text_Candidates.append((n_layer, tid, nid))
        for f in assets.nodes[nid].raw.get("fields") or []:
            if not isinstance(f, dict) or not f.get("field_id"):
                continue
            fid = str(f["field_id"])
            if nid in seed_fields and fid not in seed_fields[nid]:
                continue
            for tid in sorted(assets.text_target_index.get(("field", f"{nid}.{fid}"), set())):
                mounted_text_Candidates.append((n_layer, tid, f"{nid}#field.{fid}"))

    for eid in sorted(visited_lineage_edges):
        e_raw = assets.edges[eid].raw
        v_id = str(e_raw.get("to_node_id") or "")
        e_layer = int(layout_map.get(v_id, {}).get("layer_index", 0))
        for tid in sorted(assets.text_target_index.get(("edge", eid), set())):
            mounted_text_Candidates.append((e_layer, tid, eid))
        tx_id = str(e_raw.get("transformation_id") or "")
        if tx_id:
            for tid in sorted(assets.text_target_index.get(("transformation", tx_id), set())):
                mounted_text_Candidates.append((e_layer, tid, eid))

    seen_text_reviews: set[str] = set()
    for t_layer, tid, anchor in mounted_text_Candidates:
        if tid not in assets.texts or tid in seen_text_reviews:
            continue
        seen_text_reviews.add(tid)
        t_raw = assets.texts[tid].raw
        raw_review_items.append(
            {
                "hop": 1,
                "layer_index": t_layer,
                "order_kind": 2,
                "target_path": tid,
                "code": "MOUNTED_TEXT_REVIEW",
                "basis": str(t_raw.get("basis") or "direct"),
                "locked": tid in assets.lock_index,
                "message": f"检查挂载于 `{anchor}` 的文本/脚本资产 `{tid}` ({t_raw.get('title', tid)}) 是否与最新上下游口径一致",
            }
        )

    # Deduplicate and sort strictly by topological waterfall order: (layer_index, order_kind, hop, target_path)
    raw_review_items.sort(
        key=lambda item: (
            item["layer_index"],
            item["order_kind"],
            item["hop"],
            item["target_path"],
        )
    )
    dedup_queue: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    for item in raw_review_items:
        tp = item["target_path"]
        if tp in seen_targets:
            continue
        seen_targets.add(tp)
        entry = deepcopy(item)
        entry.pop("order_kind", None)
        entry["step"] = len(dedup_queue) + 1
        dedup_queue.append(entry)

    return {
        "mode": "downstream_cone",
        **({"granularity": "macro"} if assets.pipeline_subgraphs else {}),
        "seed_paths": raw_seeds or sorted(seed_nodes),
        "max_hops": max_hops,
        "waterfall_review_queue": dedup_queue,
        "consistency_issues": consistency_issues,
    }
