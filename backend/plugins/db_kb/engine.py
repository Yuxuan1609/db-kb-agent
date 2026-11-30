"""In-Memory Knowledge Asset Workspace (`KBWorkspace`) for Database Knowledge Base (`db_kb`).

Design Principles:
1. Disk v0.2 Catalog manifests (`catalog.yaml` / `kb.yaml` + `graph/` + `texts/` + `scripts/` + `sources/`)
   are the persistent source of truth.
2. In-memory `KBWorkspace` holds the active `KnowledgeAssets` graph and reactive waterfall indices,
   providing millisecond-level overview, topology, search, atomic upserts, fine-grained lock gates,
   and deterministic waterfall downstream checks.
3. Table identifier normalization (`normalize_table_identifier`) unifies dynamic date suffixes
   and role hints (`core` vs `ephemeral_tmp`) across SQL dialects.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
import re
import threading
from typing import TYPE_CHECKING, Any
import yaml

from plugins.db_kb.reactive_graph import (
    PendingLockProposal,
    _strip_forbidden_shard_keys,
    canonicalize_edge_id,
    canonicalize_node_id,
    canonicalize_text_id,
    detect_edge_lock_diffs,
    detect_node_lock_diffs,
    detect_text_lock_diffs,
    lock_proposal_diff_page,
    normalize_verification_record,
    persist_assets_to_disk,
    run_waterfall_check,
    try_interactive_web_qa_confirmation,
)

if TYPE_CHECKING:
    from plugins.db_kb.asset_model import KnowledgeAssets


def normalize_table_identifier(raw_name: str) -> dict[str, str]:
    """Normalize a raw table reference across engines and dynamic date suffixes.

    Examples:
      - `catalog.dws_rpt.channel_sum_20260731` ->
        canonical=`dws_rpt.channel_sum_{YYYYMMDD}`, catalog=`catalog`
      - `dw.tmp_calc_01` -> canonical=`dw.tmp_calc_01`, role_hint=`ephemeral_tmp`
    """
    cleaned = raw_name.strip().strip("`\"'").lower()
    parts = [p.strip("`\"'") for p in cleaned.split(".") if p]
    catalog = ""
    schema = ""
    table = cleaned
    if len(parts) == 3:
        catalog, schema, table = parts[0], parts[1], parts[2]
    elif len(parts) == 2:
        schema, table = parts[0], parts[1]
    elif len(parts) == 1:
        table = parts[0]

    placeholders = {"{var}", "{yyyymmdd}", "{yyyymm}", "{yymmdd}", "{mmdd_range}"}
    pattern_table = re.sub(
        r"\$\{[^}]+\}|\{[^}]+\}",
        lambda match: match[0].upper() if match[0].lower() in placeholders else "{VAR}",
        table,
    )
    pattern_table = re.sub(r"(?<!\d)20\d{6}(?!\d)", "{YYYYMMDD}", pattern_table)
    pattern_table = re.sub(r"(?<!\d)20\d{4}(?!\d)", "{YYYYMM}", pattern_table)
    pattern_table = re.sub(r"_2[0-9][01]\d[0-3]\d(?=$|_)", "_{YYMMDD}", pattern_table)
    pattern_table = re.sub(r"_[01]\d[0-3]\d_[01]\d[0-3]\d(?=$|_)", "_{MMDD_RANGE}", pattern_table)

    canonical = f"{schema}.{pattern_table}" if schema else pattern_table

    if re.search(
        r"^(?:tmp_|temp_)|(?:_tmp\d*|_[a-z]*tmp[a-z0-9_]*|_temp_|_temp\d*"
        r"|_vt\b|_vt_|_bak\b|_bak_|_test\d*\b|_test\d*_)",
        table,
    ):
        role_hint = "ephemeral_tmp"
    else:
        role_hint = "core"

    return {
        "raw": raw_name,
        "catalog": catalog,
        "schema": schema,
        "table": table,
        "canonical": canonical,
        "role_hint": role_hint,
    }


def _dump_search_text(raw: dict[str, Any], body: str = "") -> str:
    text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    return f"{text}\n{body}" if body else text


class KBWorkspace:
    """Thread-safe in-memory knowledge asset workspace backed by v0.2 Catalog files on disk."""

    def __init__(self, kb_root: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._kb_root: Path = (kb_root or (Path(__file__).resolve().parent.parent.parent / "data" / "kb")).resolve()
        self._known_catalog_roots: set[Path] = {self._kb_root}
        self.last_synced_at: str = ""
        self.assets: KnowledgeAssets | None = None
        self.pending_lock_proposals: dict[str, PendingLockProposal] = {}
        self._proposal_seq: int = 0

    @property
    def kb_root(self) -> Path:
        return self._kb_root

    @property
    def catalog_root(self) -> Path:
        return self._kb_root

    def register_catalog_root(self, path: Path | str) -> Path:
        with self._lock:
            resolved = Path(path).resolve()
            self._known_catalog_roots.add(resolved)
            return resolved

    def set_kb_root(self, path: Path | str) -> Path:
        with self._lock:
            self._kb_root = Path(path).resolve()
            self._known_catalog_roots.add(self._kb_root)
            self.sync_from_disk()
            return self._kb_root

    def sync_from_disk(self) -> dict[str, Any]:
        """Load the v0.2 Catalog at `self._kb_root` into memory if present."""
        with self._lock:
            from plugins.db_kb.asset_loader import (
                load_knowledge_assets,
                resolve_catalog_manifest,
            )

            if resolve_catalog_manifest(self._kb_root) is not None:
                self.assets = load_knowledge_assets(self._kb_root)
                self._known_catalog_roots.add(self._kb_root)
            else:
                self.assets = None
            self.last_synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return self.status_summary()

    def _require_assets(self) -> KnowledgeAssets:
        if self.assets is None:
            raise RuntimeError("No v0.2 knowledge assets loaded")
        return self.assets

    def _ensure_or_init_assets(self, catalog_id: str | None = None) -> KnowledgeAssets:
        if self.assets is not None:
            return self.assets
        from plugins.db_kb.asset_model import KnowledgeAssets

        cid = (catalog_id or self._kb_root.name or "default_catalog").strip()
        metadata = {
            "catalog_id": cid,
            "kb_id": cid,
            "format_version": "0.2",
            "title": cid,
            "description": "",
            "domains": {},
        }
        self.assets = KnowledgeAssets(
            root=self._kb_root,
            metadata=metadata,
            nodes={},
            edges={},
            texts={},
            source_versions={},
            occurrences={},
            domain_index={},
            text_target_index={},
            evidence_index={},
            search_texts={},
        )
        persist_assets_to_disk(self.assets)
        self.last_synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return self.assets

    def _stage_or_confirm_lock_diffs(
        self,
        *,
        asset_kind: str,
        asset_id: str,
        proposed_raw: dict[str, Any],
        proposed_body: str,
        diffs: list[dict[str, Any]],
    ) -> tuple[bool, dict[str, Any]]:
        """Run deterministic frontend confirmation for locked mutations/unlocks."""
        qa_decision = try_interactive_web_qa_confirmation(asset_id, diffs)
        if qa_decision is True:
            return True, {"confirmed_via": "web_qa", "diff_summary": diffs}
        if qa_decision is False:
            return False, {
                "status": "rejected_by_user",
                "asset_kind": asset_kind,
                "asset_id": asset_id,
                "diff_summary": diffs,
                "message": "用户在前端拒绝了锁定资产的修改或解锁请求，原锁定内容保持不变。",
            }
        self._proposal_seq += 1
        prop_id = f"lock_prop_{self._proposal_seq:04d}"
        proposal = PendingLockProposal(
            proposal_id=prop_id,
            asset_kind=asset_kind,
            asset_id=asset_id,
            proposed_raw=deepcopy(proposed_raw),
            proposed_body=proposed_body,
            diff_summary=deepcopy(diffs),
        )
        self.pending_lock_proposals[prop_id] = proposal
        return False, {
            "status": "pending_user_confirmation",
            "proposal_id": prop_id,
            "asset_kind": asset_kind,
            "asset_id": asset_id,
            "diff_summary": diffs,
            "message": "目标包含已锁定 (locked: true) 内容，已生成修改摘要待前端用户确认后生效。",
        }

    def _guard_pipeline_mutation(self, asset_kind: str, asset_id: str, raw: dict) -> None:
        """Live semantic edits cannot change structure owned by prepare."""
        assets = self._ensure_or_init_assets()
        protected = False
        if asset_kind == 'node':
            previous = assets.nodes.get(asset_id)
            old = previous.raw if previous else {}
            if (asset_id in assets.pipeline_subgraphs or
                    raw.get('object', {}).get('type') == 'temp_pipeline' or
                    old.get('object', {}).get('type') == 'temp_pipeline'):
                protected = True
                if asset_id not in assets.pipeline_subgraphs or not previous:
                    raise ValueError('Pipeline creation requires prepare and a frozen subgraph')
                if raw.get('object') != old.get('object') or raw.get('fields'):
                    raise ValueError('Pipeline object identity and physical fields are frozen; rebuild through prepare')
        elif asset_kind == 'edge':
            previous = assets.edges.get(asset_id)
            old = previous.raw if previous else {}
            endpoints = {raw.get('from_node_id'), raw.get('to_node_id'), old.get('from_node_id'), old.get('to_node_id')}
            endpoints.update(raw.get('node_ids') or [])
            endpoints.update(old.get('node_ids') or [])
            if (endpoints & assets.pipeline_subgraphs.keys() or
                    raw.get('lineage_level') == 'pipeline_boundary' or old.get('lineage_level') == 'pipeline_boundary'):
                protected = True
                if not previous:
                    raise ValueError('New pipeline connections require prepare')
                structure = ('edge_id', 'kind', 'from_node_id', 'to_node_id', 'node_ids',
                             'lineage_level', 'boundary_refs', 'transformation_id')
                if (any(raw.get(key) != old.get(key) for key in structure) or
                        raw.get('field_mappings') or raw.get('join_keys')):
                    raise ValueError('Pipeline connections are frozen; local mappings belong to the internal semantic contract')
        if protected:
            from .asset_loader import _nested_evidence, _validate_evidence
            for refs in _nested_evidence(raw):
                source_ids = _validate_evidence(refs, f'{asset_kind}:{asset_id}', assets.root)
                if set(source_ids) - assets.source_versions.keys():
                    raise ValueError('Pipeline semantic evidence names an unknown source version')

    def _commit_asset_mutation(
        self,
        *,
        asset_kind: str,
        asset_id: str,
        raw: dict[str, Any],
        body: str = "",
    ) -> None:
        from plugins.db_kb.asset_model import (
            DataObjectNode,
            ObjectRelationEdge,
            TextAsset,
        )

        assets = self._ensure_or_init_assets()
        self._guard_pipeline_mutation(asset_kind, asset_id, raw)
        if asset_kind == "node":
            for d_id in raw.get("domain_ids") or []:
                assets.metadata.setdefault("domains", {}).setdefault(
                    d_id, {"domain_id": d_id, "title": d_id}
                )
            assets.nodes[asset_id] = DataObjectNode(raw=deepcopy(raw))
            assets.search_texts[("node", asset_id)] = _dump_search_text(raw)
        elif asset_kind == "edge":
            assets.edges[asset_id] = ObjectRelationEdge(raw=deepcopy(raw))
            assets.search_texts[("edge", asset_id)] = _dump_search_text(raw)
        elif asset_kind == "text":
            for d_id in raw.get("domain_ids") or []:
                assets.metadata.setdefault("domains", {}).setdefault(
                    d_id, {"domain_id": d_id, "title": d_id}
                )
            assets.texts[asset_id] = TextAsset(raw=deepcopy(raw), body=body)
            assets.search_texts[("text", asset_id)] = _dump_search_text(raw, body)
        assets.rebuild_reactive_indices()
        persist_assets_to_disk(assets)
        self.last_synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def list_lock_proposals(self, status: str | None = "pending") -> dict[str, Any]:
        with self._lock:
            items = [
                p.to_dict()
                for p in self.pending_lock_proposals.values()
                if not status or p.status == status
            ]
            return {"count": len(items), "proposals": items}

    def get_lock_proposal_diffs(
        self, proposal_id: str, *, offset: int = 0, limit: int = 20,
        expected_diff_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Read every staged lock diff by stable proposal ID, without applying it."""
        with self._lock:
            proposal = self.pending_lock_proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(f"Lock proposal '{proposal_id}' not found")
            result = {"proposal_id": proposal.proposal_id, "asset_kind": proposal.asset_kind,
                      "asset_id": proposal.asset_id, "status": proposal.status}
            if hasattr(proposal, "baseline_fingerprint"):
                result["baseline_fingerprint"] = proposal.baseline_fingerprint
            if hasattr(proposal, "created_at"):
                result["created_at"] = proposal.created_at
            return {**result, **lock_proposal_diff_page(
                proposal_id, proposal.diff_summary, offset=offset, limit=limit,
                expected_diff_fingerprint=expected_diff_fingerprint,
            )}

    def confirm_lock_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            proposal = self.pending_lock_proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(f"Lock proposal '{proposal_id}' not found")
            if proposal.status != "pending":
                raise ValueError(f"Lock proposal '{proposal_id}' is already {proposal.status}")
            from .catalog_api import CatalogProposal, confirm
            if isinstance(proposal, CatalogProposal):
                return confirm(self, proposal)
            self._commit_asset_mutation(
                asset_kind=proposal.asset_kind,
                asset_id=proposal.asset_id,
                raw=proposal.proposed_raw,
                body=proposal.proposed_body,
            )
            proposal.status = "confirmed"
            return {
                "status": "applied",
                "confirmed_via": "proposal_confirm",
                "proposal": proposal.to_dict(),
            }

    def reject_lock_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            proposal = self.pending_lock_proposals.get(proposal_id)
            if proposal is None:
                raise KeyError(f"Lock proposal '{proposal_id}' not found")
            if proposal.status != "pending":
                raise ValueError(f"Lock proposal '{proposal_id}' is already {proposal.status}")
            proposal.status = "rejected"
            return {
                "status": "rejected",
                "proposal": proposal.to_dict(),
            }

    # ── Minimal Atomic Write Operations (Layer 3) ────────────────────

    def _prepare_upsert_node(
        self,
        *,
        node_id: str | None = None,
        object_meta: dict[str, Any] | None = None,
        title: str | None = None,
        business_definition: str | None = None,
        effect_outlook: Any = None,
        position: dict[str, Any] | None = None,
        domain_ids: list[str] | None = None,
        basis: str | None = None,
        fields_patch: list[dict[str, Any]] | None = None,
        verification: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically create or patch a `DataObjectNode` with fine-grained lock protection."""
        with self._lock:
            assets = self._ensure_or_init_assets()
            cid = canonicalize_node_id(
                node_id,
                existing_ids=set(assets.nodes.keys()),
                object_meta=object_meta,
            )
            existing = assets.nodes.get(cid)
            old_raw = deepcopy(existing.raw) if existing else None
            merged: dict[str, Any] = deepcopy(old_raw) if old_raw else {"node_id": cid}
            _strip_forbidden_shard_keys(merged)

            if object_meta is not None:
                obj_copy = deepcopy(object_meta)
                _strip_forbidden_shard_keys(obj_copy)
                merged["object"] = {**(merged.get("object") or {}), **obj_copy}
            elif "object" not in merged:
                merged["object"] = {"type": "table", "name": cid.removeprefix("node_")}
            if title is not None:
                merged["title"] = title
            if business_definition is not None:
                merged["business_definition"] = business_definition
            if effect_outlook is not None:
                merged["effect_outlook"] = deepcopy(effect_outlook)
            if position is not None:
                merged["position"] = deepcopy(position)
            if domain_ids is not None:
                merged["domain_ids"] = list(dict.fromkeys(str(d) for d in domain_ids if str(d).strip()))
            if basis is not None:
                merged["basis"] = basis
            if evidence is not None:
                merged["evidence"] = deepcopy(evidence)
            if verification is not None:
                norm_ver = normalize_verification_record(verification)
                if norm_ver is not None:
                    merged["verification"] = norm_ver
                    if norm_ver["locked"] and basis is None:
                        merged["basis"] = "verified"

            # Merge fields by field_id
            existing_fields_list: list[dict[str, Any]] = [
                deepcopy(f) for f in (merged.get("fields") or []) if isinstance(f, dict) and f.get("field_id")
            ]
            field_pos = {str(f["field_id"]): idx for idx, f in enumerate(existing_fields_list)}
            for f_patch in fields_patch or []:
                if not isinstance(f_patch, dict) or not f_patch.get("field_id"):
                    raise ValueError("Each item in fields_patch must have a non-empty 'field_id'")
                fp = deepcopy(f_patch)
                _strip_forbidden_shard_keys(fp)
                fid = str(fp["field_id"])
                if fp.get("_delete") is True:
                    if fid in field_pos:
                        existing_fields_list[field_pos[fid]] = {"_deleted": True}
                    continue
                if "verification" in fp and fp["verification"] is not None:
                    f_ver = normalize_verification_record(fp["verification"])
                    fp["verification"] = f_ver
                    if f_ver and f_ver["locked"] and "basis" not in fp:
                        fp["basis"] = "verified"
                if fid in field_pos:
                    idx = field_pos[fid]
                    updated_f = {**existing_fields_list[idx], **fp}
                    existing_fields_list[idx] = updated_f
                else:
                    fp.setdefault("name", fid)
                    field_pos[fid] = len(existing_fields_list)
                    existing_fields_list.append(fp)

            merged["fields"] = [f for f in existing_fields_list if not f.get("_deleted")]

            self._guard_pipeline_mutation('node', cid, merged)
            diffs = detect_node_lock_diffs(cid, old_raw, merged)
            extra_receipt: dict[str, Any] = {}
            if diffs:
                ok, lock_res = self._stage_or_confirm_lock_diffs(
                    asset_kind="node",
                    asset_id=cid,
                    proposed_raw=merged,
                    proposed_body="",
                    diffs=diffs,
                )
                if not ok:
                    return lock_res
                extra_receipt = lock_res

            self._commit_asset_mutation(asset_kind="node", asset_id=cid, raw=merged)
            locked_paths = [
                p for p in assets.lock_index if p == cid or p.startswith(f"{cid}#")
            ]
            return {
                "status": "applied",
                "node_id": cid,
                "field_count": len(merged.get("fields") or []),
                "locked_paths": sorted(locked_paths),
                **extra_receipt,
            }

    def _prepare_upsert_edge(
        self,
        *,
        edge_id: str | None = None,
        kind: str = "lineage",
        from_node_id: str | None = None,
        to_node_id: str | None = None,
        node_ids: list[str] | None = None,
        transformation_id: str | None = None,
        summary: str | None = None,
        cardinality: str | None = None,
        basis: str | None = None,
        effect_outlook: Any = None,
        field_mappings: list[dict[str, Any]] | None = None,
        join_keys: list[Any] | None = None,
        verification: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically create or patch an `ObjectRelationEdge` with endpoint and lock validation."""
        with self._lock:
            assets = self._ensure_or_init_assets()
            existing_edge = assets.edges.get(edge_id or "") if edge_id else None
            resolved_kind = kind or (existing_edge.raw.get("kind") if existing_edge else "lineage")
            if resolved_kind not in ("lineage", "association"):
                raise ValueError(f"Invalid edge kind: {resolved_kind!r}")

            resolved_from = from_node_id or (existing_edge.raw.get("from_node_id") if existing_edge else "") or ""
            resolved_to = to_node_id or (existing_edge.raw.get("to_node_id") if existing_edge else "") or ""
            resolved_nids = (
                list(node_ids)
                if node_ids is not None
                else list(existing_edge.raw.get("node_ids") or []) if existing_edge else []
            )
            resolved_tx = (
                transformation_id
                if transformation_id is not None
                else (existing_edge.raw.get("transformation_id") if existing_edge else "") or ""
            )

            eid = canonicalize_edge_id(
                edge_id,
                existing_ids=set(assets.edges.keys()),
                kind=resolved_kind,
                from_node_id=resolved_from,
                to_node_id=resolved_to,
                node_ids=resolved_nids,
                transformation_id=resolved_tx,
            )
            existing_edge = assets.edges.get(eid)
            old_raw = deepcopy(existing_edge.raw) if existing_edge else None
            merged: dict[str, Any] = deepcopy(old_raw) if old_raw else {"edge_id": eid, "kind": resolved_kind}
            _strip_forbidden_shard_keys(merged)
            merged["kind"] = resolved_kind

            if resolved_kind == "lineage":
                if not resolved_from or not resolved_to:
                    raise ValueError("lineage edge requires from_node_id and to_node_id")
                missing = {resolved_from, resolved_to} - set(assets.nodes.keys())
                if missing:
                    raise ValueError(f"Unknown endpoint node_id(s): {sorted(missing)}")
                merged["from_node_id"] = resolved_from
                merged["to_node_id"] = resolved_to
                if transformation_id is not None:
                    merged["transformation_id"] = transformation_id
            else:
                if len(resolved_nids) < 2:
                    raise ValueError("association edge requires at least 2 node_ids")
                missing = set(resolved_nids) - set(assets.nodes.keys())
                if missing:
                    raise ValueError(f"Unknown endpoint node_id(s): {sorted(missing)}")
                merged["node_ids"] = resolved_nids

            if summary is not None:
                merged["summary"] = summary
            if cardinality is not None:
                merged["cardinality"] = cardinality
            if basis is not None:
                merged["basis"] = basis
            if effect_outlook is not None:
                merged["effect_outlook"] = deepcopy(effect_outlook)
            if join_keys is not None:
                merged["join_keys"] = deepcopy(join_keys)
            if evidence is not None:
                merged["evidence"] = deepcopy(evidence)
            if verification is not None:
                norm_ver = normalize_verification_record(verification)
                if norm_ver is not None:
                    merged["verification"] = norm_ver
                    if norm_ver["locked"] and basis is None:
                        merged["basis"] = "verified"

            if field_mappings is not None:
                from .processing_compiler import _mapping_key
                mapping_nodes = {key: value.raw for key, value in assets.nodes.items()}
                existing_mappings: list[dict[str, Any]] = [
                    deepcopy(m) for m in (merged.get("field_mappings") or []) if isinstance(m, dict)
                ]
                m_pos = {
                    _mapping_key(m, merged, mapping_nodes): idx
                    for idx, m in enumerate(existing_mappings)
                }
                for mp in field_mappings:
                    if not isinstance(mp, dict):
                        continue
                    mp_copy = deepcopy(mp)
                    _strip_forbidden_shard_keys(mp_copy)
                    m_key = _mapping_key(mp_copy, merged, mapping_nodes)
                    if mp_copy.get("_delete") is True:
                        if m_key in m_pos:
                            existing_mappings[m_pos[m_key]] = {"_deleted": True}
                        continue
                    if "verification" in mp_copy and mp_copy["verification"] is not None:
                        m_ver = normalize_verification_record(mp_copy["verification"])
                        mp_copy["verification"] = m_ver
                        if m_ver and m_ver["locked"] and "basis" not in mp_copy:
                            mp_copy["basis"] = "verified"
                    if m_key in m_pos:
                        idx = m_pos[m_key]
                        existing_mappings[idx] = {**existing_mappings[idx], **mp_copy}
                    else:
                        m_pos[m_key] = len(existing_mappings)
                        existing_mappings.append(mp_copy)
                merged["field_mappings"] = [m for m in existing_mappings if not m.get("_deleted")]

            self._guard_pipeline_mutation('edge', eid, merged)
            diffs = detect_edge_lock_diffs(eid, old_raw, merged)
            extra_receipt: dict[str, Any] = {}
            if diffs:
                ok, lock_res = self._stage_or_confirm_lock_diffs(
                    asset_kind="edge",
                    asset_id=eid,
                    proposed_raw=merged,
                    proposed_body="",
                    diffs=diffs,
                )
                if not ok:
                    return lock_res
                extra_receipt = lock_res

            self._commit_asset_mutation(asset_kind="edge", asset_id=eid, raw=merged)
            locked_paths = [
                p for p in assets.lock_index if p == eid or p.startswith(f"{eid}#")
            ]
            return {
                "status": "applied",
                "edge_id": eid,
                "kind": resolved_kind,
                "locked_paths": sorted(locked_paths),
                **extra_receipt,
            }

    def _prepare_upsert_text(
        self,
        *,
        text_id: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        body: str | None = None,
        status: str | None = None,
        domain_ids: list[str] | None = None,
        basis: str | None = None,
        links: list[dict[str, Any]] | None = None,
        claims_patch: list[dict[str, Any]] | None = None,
        script_versions_patch: list[dict[str, Any]] | None = None,
        verification: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically create or patch a `TextAsset` with fine-grained lock protection."""
        with self._lock:
            assets = self._ensure_or_init_assets()
            existing_text = assets.texts.get(text_id or "") if text_id else None
            resolved_kind = kind or (existing_text.raw.get("kind") if existing_text else "knowledge") or "knowledge"
            resolved_title = title or (existing_text.raw.get("title") if existing_text else "") or (text_id or "")
            tid = canonicalize_text_id(
                text_id,
                existing_ids=set(assets.texts.keys()),
                kind=resolved_kind,
                title=resolved_title,
            )
            existing_text = assets.texts.get(tid)
            old_raw = deepcopy(existing_text.raw) if existing_text else None
            old_body = existing_text.body if existing_text else ""

            merged: dict[str, Any] = deepcopy(old_raw) if old_raw else {"text_id": tid, "kind": resolved_kind}
            _strip_forbidden_shard_keys(merged)
            merged["kind"] = resolved_kind
            merged["title"] = title if title is not None else merged.get("title", tid)
            new_body = body if body is not None else old_body

            if status is not None:
                merged["status"] = status
            if domain_ids is not None:
                merged["domain_ids"] = list(dict.fromkeys(str(d) for d in domain_ids if str(d).strip()))
            if basis is not None:
                merged["basis"] = basis
            if links is not None:
                merged["links"] = deepcopy(links)
            if evidence is not None:
                merged["evidence"] = deepcopy(evidence)
            if verification is not None:
                norm_ver = normalize_verification_record(verification)
                if norm_ver is not None:
                    merged["verification"] = norm_ver
                    if norm_ver["locked"] and basis is None:
                        merged["basis"] = "verified"

            if claims_patch is not None:
                existing_claims: list[dict[str, Any]] = [
                    deepcopy(c) for c in (merged.get("claims") or []) if isinstance(c, dict) and c.get("claim_id")
                ]
                c_pos = {str(c["claim_id"]): idx for idx, c in enumerate(existing_claims)}
                for cp in claims_patch:
                    if not isinstance(cp, dict) or not cp.get("claim_id"):
                        raise ValueError("Each item in claims_patch must have a non-empty 'claim_id'")
                    cp_copy = deepcopy(cp)
                    _strip_forbidden_shard_keys(cp_copy)
                    cid = str(cp_copy["claim_id"])
                    if cp_copy.get("_delete") is True:
                        if cid in c_pos:
                            existing_claims[c_pos[cid]] = {"_deleted": True}
                        continue
                    if "verification" in cp_copy and cp_copy["verification"] is not None:
                        c_ver = normalize_verification_record(cp_copy["verification"])
                        cp_copy["verification"] = c_ver
                        if c_ver and c_ver["locked"] and "basis" not in cp_copy:
                            cp_copy["basis"] = "verified"
                    if cid in c_pos:
                        idx = c_pos[cid]
                        existing_claims[idx] = {**existing_claims[idx], **cp_copy}
                    else:
                        c_pos[cid] = len(existing_claims)
                        existing_claims.append(cp_copy)
                merged["claims"] = [c for c in existing_claims if not c.get("_deleted")]

            if script_versions_patch is not None:
                existing_vers: list[dict[str, Any]] = [
                    deepcopy(v) for v in (merged.get("script_versions") or []) if isinstance(v, dict) and v.get("version_id")
                ]
                v_pos = {str(v["version_id"]): idx for idx, v in enumerate(existing_vers)}
                for vp in script_versions_patch:
                    if not isinstance(vp, dict) or not vp.get("version_id"):
                        raise ValueError("Each item in script_versions_patch must have a non-empty 'version_id'")
                    vp_copy = deepcopy(vp)
                    _strip_forbidden_shard_keys(vp_copy)
                    vid = str(vp_copy["version_id"])
                    if vid in v_pos:
                        idx = v_pos[vid]
                        if (vp_copy.get("content_sha256") is not None
                                and vp_copy["content_sha256"] != existing_vers[idx].get("content_sha256")):
                            raise ValueError("Script version content identity is immutable; register a new version_id")
                        existing_vers[idx] = {**existing_vers[idx], **vp_copy}
                    else:
                        vp_copy.setdefault("validation", {"status": "unexecuted"})
                        v_pos[vid] = len(existing_vers)
                        existing_vers.append(vp_copy)
                merged["script_versions"] = existing_vers

            diffs = detect_text_lock_diffs(tid, old_raw, old_body, merged, new_body)
            extra_receipt: dict[str, Any] = {}
            if diffs:
                ok, lock_res = self._stage_or_confirm_lock_diffs(
                    asset_kind="text",
                    asset_id=tid,
                    proposed_raw=merged,
                    proposed_body=new_body,
                    diffs=diffs,
                )
                if not ok:
                    return lock_res
                extra_receipt = lock_res

            self._commit_asset_mutation(
                asset_kind="text", asset_id=tid, raw=merged, body=new_body
            )
            locked_paths = [
                p for p in assets.lock_index if p == tid or p.startswith(f"{tid}#")
            ]
            return {
                "status": "applied",
                "text_id": tid,
                "kind": resolved_kind,
                "locked_paths": sorted(locked_paths),
                **extra_receipt,
            }

    def upsert_node(self, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'node', 'upsert', kwargs, legacy=True)

    def upsert_edge(self, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'edge', 'upsert', kwargs, legacy=True)

    def upsert_text(self, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'text', 'upsert', kwargs, legacy=True)

    def upsert_domain(self, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'domain', 'upsert', kwargs, legacy=True)

    def mutate_catalog(self, action, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'catalog', action, kwargs)

    def mutate_domain(self, action, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'domain', action, kwargs)

    def mutate_node(self, action, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'node', action, kwargs)

    def mutate_edge(self, action, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'edge', action, kwargs)

    def mutate_text(self, action, **kwargs):
        from .catalog_api import mutate
        return mutate(self, 'text', action, kwargs)

    def waterfall_check(
        self,
        *,
        mode: str = "downstream_cone",
        seed_paths: list[str] | None = None,
        domain: str | None = None,
        max_hops: int = 2,
        top_k: int = 5,
    ) -> dict[str, Any]:
        with self._lock:
            assets = self._require_assets()
            return run_waterfall_check(
                assets,
                mode=mode,
                seed_paths=seed_paths,
                domain=domain,
                max_hops=max_hops,
                top_k=top_k,
            )

    # ── Read-Only Asset Queries ──────────────────────────────────────

    def get_asset_overview(self) -> dict[str, Any]:
        return self._require_assets().overview()

    def search_assets(self, query: str = "", *, domain: str | None = None, kind: str | None = None):
        return self._require_assets().search(query, domain=domain, kind=kind)

    def get_asset_node(self, node_id: str):
        return self._require_assets().node_detail(node_id)

    def get_asset_pipeline(self, node_id: str, *, offset: int = 0, limit: int = 100,
                           local_id: str | None = None):
        return self._require_assets().pipeline_detail(node_id, offset=offset, limit=limit, local_id=local_id)

    def trace_asset_pipeline(self, node_id: str, source_node_id: str, target_node_id: str,
                             *, source_version_id: str | None = None, source_field=None, target_field=None):
        return self._require_assets().pipeline_trace(node_id, source_node_id, target_node_id,
                                                      source_version_id=source_version_id,
                                                      source_field=source_field, target_field=target_field)

    def trace_asset_lineage(self, source_node_id, target_node_id, *, source_version_id=None,
                            pipeline_node_id=None, source_field=None, target_field=None):
        return self._require_assets().trace_lineage(source_node_id, target_node_id,
            source_version_id=source_version_id, pipeline_node_id=pipeline_node_id,
            source_field=source_field, target_field=target_field)

    def get_asset_text(self, text_id: str):
        return self._require_assets().text_detail(text_id)

    def get_asset_domain(self, domain_id: str):
        return self._require_assets().domain_view(domain_id)

    def get_asset_source_impacts(self, source_version_id: str):
        return self._require_assets().source_impacts(source_version_id)

    def get_asset_topology(self, domain: str | None = None):
        return self._require_assets().topology(domain=domain)

    def list_catalogs(self) -> dict[str, Any]:
        """Discover choices without loading every inactive Catalog's assets.

        Full validation belongs to the selected Catalog's sync operation. This
        is the same manifest-only discovery contract used by the workbench and
        db_kb_sync(list_catalogs=True).
        """
        from .frontend_catalogs import list_frontend_catalogs

        return list_frontend_catalogs(self)

    def switch_catalog(
        self,
        *,
        catalog_id: str | None = None,
        catalog_root: Path | str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if catalog_root and str(catalog_root).strip():
                self.set_kb_root(str(catalog_root).strip())
                return self.status_summary()
            if catalog_id and catalog_id.strip():
                target_id = catalog_id.strip()
                listing = self.list_catalogs()["catalogs"]
                match = next(
                    (c for c in listing if c["catalog_id"] == target_id), None
                )
                if match is None:
                    raise KeyError(f"Catalog '{target_id}' not found")
                repo_root = Path(__file__).resolve().parent.parent.parent
                raw_root = Path(match["catalog_root"])
                target_path = (
                    raw_root
                    if raw_root.is_absolute()
                    else (repo_root / raw_root)
                )
                self.set_kb_root(target_path)
                return self.status_summary()
            return self.sync_from_disk()

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            pending_props = sum(
                1 for p in self.pending_lock_proposals.values() if p.status == "pending"
            )
            if self.assets is None:
                asset_format = "none"
                catalog_id = None
                node_count = edge_count = text_count = source_version_count = domain_count = 0
                locked_count = open_uncertainty_count = 0
                status = "empty"
            else:
                asset_format = str(self.assets.metadata.get("format_version", "0.2"))
                catalog_id = str(
                    self.assets.metadata.get("catalog_id")
                    or self.assets.metadata.get("kb_id")
                )
                node_count = len(self.assets.nodes)
                edge_count = len(self.assets.edges)
                text_count = len(self.assets.texts)
                source_version_count = len(self.assets.source_versions)
                domain_count = len(self.assets.overview().get("domains", {}))
                locked_count = len(self.assets.lock_index)
                open_uncertainty_count = len(self.assets.uncertainty_index)
                status = "ready"
            return {
                "plugin": "db_kb",
                "status": status,
                "catalog_id": catalog_id,
                "catalog_root": str(self._kb_root),
                "kb_root": str(self._kb_root),
                "last_synced_at": self.last_synced_at,
                "asset_format": asset_format,
                "domain_count": domain_count,
                "node_count": node_count,
                "edge_count": edge_count,
                "text_count": text_count,
                "source_version_count": source_version_count,
                "locked_count": locked_count,
                "open_uncertainty_count": open_uncertainty_count,
                "pending_lock_proposals_count": pending_props,
            }


_workspace_singleton: KBWorkspace | None = None
_workspace_lock = threading.Lock()


def get_kb_workspace() -> KBWorkspace:
    global _workspace_singleton
    if _workspace_singleton is None:
        with _workspace_lock:
            if _workspace_singleton is None:
                ws = KBWorkspace()
                ws.sync_from_disk()
                _workspace_singleton = ws
    return _workspace_singleton
