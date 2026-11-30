from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from .topology_layout import compute_topology_layout


def page_info(total: int, offset: int, limit: int) -> dict[str, Any]:
    """Describe a frozen list page, including how to recover every item."""
    returned = max(0, min(limit, total - offset))
    return {"total": total, "offset": offset, "limit": limit, "returned": returned,
            "next_offset": offset + returned if offset + returned < total else None,
            "partial": offset > 0 or returned < total}


def pipeline_detail_page(graph: dict[str, Any], *, offset: int = 0, limit: int = 20,
                         local_id: str | None = None, todo_only: bool = False) -> dict[str, Any]:
    """Navigation projection shared by runtime and shard tools; never changes facts."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Pipeline pagination requires offset >= 0 and 1 <= limit <= 1000")
    records = graph['records']
    if local_id is not None and local_id not in records:
        raise KeyError(local_id)
    if local_id is not None:
        all_ids = [local_id]
        ids = [local_id]
    elif todo_only:
        all_ids = [lid for lid in sorted(records) if records[lid].get('semantic_requirement') == 'explanation']
        ids = all_ids[offset:offset + limit]
    else:
        all_ids = sorted(records)
        ids = all_ids[offset:offset + limit]
    selected = set(ids)
    projected = {}
    for lid in ids:
        raw = records[lid]
        row = {key: deepcopy(value) for key, value in raw.items()
               if key not in {'fields', 'field_diagnostics', 'semantic'}}
        row['field_count'] = len(raw.get('fields', []))
        row['field_diagnostic_count'] = len(raw.get('field_diagnostics', []))
        semantic = raw.get('semantic', {})
        row['semantic'] = {key: deepcopy(value) for key, value in semantic.items()
                           if not isinstance(value, list)}
        if local_id is not None:
            row['detail_pages'] = {}
            for key in ('fields', 'field_diagnostics'):
                values = raw.get(key, [])
                row[key] = deepcopy(values[offset:offset + limit])
                row['detail_pages'][key] = page_info(len(values), offset, limit)
            for key, values in semantic.items():
                if isinstance(values, list):
                    row['semantic'][key] = deepcopy(values[offset:offset + limit])
                    row['detail_pages']['semantic.' + key] = page_info(len(values), offset, limit)
        else:
            row['detail_counts'] = {'fields': row['field_count'],
                                    'field_diagnostics': row['field_diagnostic_count'],
                                    **{'semantic.' + key: len(value) for key, value in semantic.items()
                                       if isinstance(value, list)}}
            row['detail_query'] = {'local_id': lid, 'offset': 0, 'limit': limit}
        projected[lid] = row

    # A boundary can attach to either the local table occurrence or its step.
    def bindings(row):
        return {row[key] for key in ('local_id', 'step_id', 'from_local_id', 'to_local_id')
                if row.get(key) in records} | {lid for lid in row.get('local_ids', []) if lid in records}

    diagnostics = graph.get('diagnostics', [])
    unbound = [row for row in diagnostics if not bindings(row)]
    bound = [deepcopy(row) for row in diagnostics if bindings(row) & selected]
    boundaries = [deepcopy(row) for row in graph.get('boundaries', []) if bindings(row) & selected]
    return {
        'pipeline_node_id': graph['pipeline_node_id'], 'granularity': 'internal',
        **{key: graph[key] for key in ('schema_version', 'structure_fingerprint') if key in graph},
        'offset': offset, 'limit': limit, 'total': len(all_ids),
        'pagination_scope': 'local_record_details' if local_id is not None else ('explanation_records' if todo_only else 'records'),
        'records_page': page_info(1, 0, 1) if local_id is not None else page_info(len(all_ids), offset, limit),
        'records': projected,
        'relations': [deepcopy(row) for row in graph['relations']
                      if row['from_local_id'] in selected or row['to_local_id'] in selected],
        'boundaries': boundaries, 'diagnostics': bound,
        'unbound_diagnostics': deepcopy(unbound[offset:offset + limit]),
        'unbound_diagnostics_page': page_info(len(unbound), offset, limit),
        'graph_counts': {'records': len(records), 'relations': len(graph['relations']),
                         'boundaries': len(graph.get('boundaries', [])), 'diagnostics': len(diagnostics)},
    }


@dataclass
class AssetRecord:
    raw: dict[str, Any]


@dataclass
class DataObjectNode(AssetRecord):
    @property
    def node_id(self) -> str:
        return self.raw["node_id"]


@dataclass
class ObjectRelationEdge(AssetRecord):
    @property
    def edge_id(self) -> str:
        return self.raw["edge_id"]

    @property
    def endpoints(self) -> set[str]:
        if self.raw["kind"] == "lineage":
            return {self.raw["from_node_id"], self.raw["to_node_id"]}
        return set(self.raw["node_ids"])


@dataclass
class TextAsset(AssetRecord):
    body: str
    # Runtime locator from the loader, never inferred from the asset ID.
    file_path: str | None = None

    @property
    def text_id(self) -> str:
        return self.raw["text_id"]


@dataclass
class SourceVersion(AssetRecord):
    @property
    def source_version_id(self) -> str:
        return self.raw["source_version_id"]


def _fallback_search_text(raw: Any) -> str:
    try:
        return json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(raw)


_BASIS_LABELS: dict[str, str] = {
    "verified": "人工核实",
    "direct": "实质证据",
    "inferred": "推理得出",
    "conflict": "口径冲突",
    "pending": "待确认",
    "unknown": "未知",
}

_STAGE_LABELS: dict[str, str] = {
    "upstream": "上游源数据",
    "reference": "维表/参考数据",
    "intermediate": "中间加工表",
    "result": "结果产出表",
    "unknown": "未定位置",
}

def _resolve_basis(
    raw: dict[str, Any], *, default_if_evidence: str = "direct"
) -> tuple[str, str]:
    raw_basis = raw.get("basis")
    detail = str(raw.get("basis_detail") or "")
    if raw_basis == "inferred_from_join":
        return "inferred", detail or "inferred_from_join"
    if isinstance(raw_basis, str) and raw_basis in _BASIS_LABELS:
        return raw_basis, detail
    if raw.get("evidence"):
        return default_if_evidence, detail or "evidence_backed"
    return "unknown", detail


def _normalize_effect_outlook(
    raw_outlook: Any, *, default_basis: str = "inferred"
) -> dict[str, str] | None:
    if raw_outlook is None:
        return None
    if isinstance(raw_outlook, str):
        text = raw_outlook.strip()
        if not text:
            return None
        basis = default_basis if default_basis in _BASIS_LABELS else "inferred"
        return {
            "text": text,
            "basis": basis,
            "basis_label": _BASIS_LABELS[basis],
            "basis_detail": "",
        }
    if isinstance(raw_outlook, dict):
        text = str(raw_outlook.get("text") or "").strip()
        if not text:
            return None
        basis, detail = _resolve_basis(raw_outlook, default_if_evidence=default_basis)
        if basis == "unknown":
            basis = default_basis if default_basis in _BASIS_LABELS else "inferred"
        return {
            "text": text,
            "basis": basis,
            "basis_label": _BASIS_LABELS[basis],
            "basis_detail": detail,
        }
    return None


def _format_locator(locator: dict[str, Any]) -> str:
    if not isinstance(locator, dict) or not locator:
        return "未标注位置"
    lines = locator.get("lines")
    if isinstance(lines, list) and len(lines) >= 2:
        return f"行 {lines[0]}–{lines[1]}"
    if "page" in locator:
        return f"页 {locator['page']}"
    if "section" in locator:
        return f"章节 {locator['section']}"
    return _fallback_search_text(locator)


@dataclass
class KnowledgeAssets:
    root: Path
    metadata: dict[str, Any]
    nodes: dict[str, DataObjectNode]
    edges: dict[str, ObjectRelationEdge]
    texts: dict[str, TextAsset]
    source_versions: dict[str, SourceVersion]
    occurrences: dict[str, list[dict[str, Any]]]
    domain_index: dict[str, set[str]]
    text_target_index: dict[tuple[str, str], set[str]]
    evidence_index: dict[str, set[tuple[str, str]]]
    search_texts: dict[tuple[str, str], str] = field(default_factory=dict)
    pipeline_subgraphs: dict[str, dict[str, Any]] = field(default_factory=dict)
    lineage_adj_out: dict[str, set[str]] = field(default_factory=dict)
    lineage_adj_in: dict[str, set[str]] = field(default_factory=dict)
    assoc_adj: dict[str, set[str]] = field(default_factory=dict)
    transformation_index: dict[str, set[str]] = field(default_factory=dict)
    field_ref_index: dict[str, set[str]] = field(default_factory=dict)
    lock_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    uncertainty_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    physical_alias_index: dict[str, set[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.rebuild_reactive_indices()

    def rebuild_reactive_indices(self) -> None:
        from plugins.db_kb.reactive_graph import build_reactive_indices

        build_reactive_indices(self)
        from .logical_assets import identity_aliases
        self.physical_alias_index = identity_aliases(self, 'node')

    def _search_text(self, kind: str, record_id: str, raw: dict[str, Any]) -> str:
        value = self.search_texts.get((kind, record_id))
        if value is None:
            from .asset_loader import _search_dump

            body = self.texts[record_id].body if kind == "text" and record_id in self.texts else ""
            value = _search_dump(raw, body)
            self.search_texts[(kind, record_id)] = value
        return value

    @property
    def catalog_id(self) -> str:
        return str(self.metadata.get("catalog_id") or self.metadata["kb_id"])

    @property
    def kb_id(self) -> str:
        return str(self.metadata["kb_id"])

    def overview(self) -> dict[str, Any]:
        cid = self.metadata.get("catalog_id") or self.metadata["kb_id"]
        return {
            "catalog_id": cid,
            "kb_id": self.metadata["kb_id"],
            "format_version": self.metadata["format_version"],
            "domains": deepcopy(self.metadata.get("domains", {})),
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "text_count": len(self.texts),
            "source_version_count": len(self.source_versions),
        }

    def search(
        self, query: str = "", domain: str | None = None, kind: str | None = None
    ) -> dict[str, Any]:
        needle = query.casefold()

        def matches(record_kind: str, record_id: str, raw: dict[str, Any]) -> bool:
            raw_domains = raw.get("domain_ids") or []
            domain_ok = not domain or (
                isinstance(raw_domains, list) and domain in raw_domains
            )
            if not domain_ok or not needle:
                return domain_ok
            text = self._search_text(record_kind, record_id, raw)
            return needle in text.casefold()

        return {
            "nodes": [
                deepcopy(n.raw)
                for n in self.nodes.values()
                if (not kind or kind == "node") and matches("node", n.node_id, n.raw)
            ],
            "edges": [
                deepcopy(e.raw)
                for e in self.edges.values()
                if (not kind or kind == "edge") and matches("edge", e.edge_id, e.raw)
            ],
            "texts": [
                {**deepcopy(t.raw), "body": t.body}
                for t in self.texts.values()
                if (not kind or kind == t.raw["kind"])
                and matches("text", t.text_id, t.raw)
            ],
        }

    def pipeline_detail(self, node_id: str, *, offset: int = 0, limit: int = 100,
                        local_id: str | None = None) -> dict[str, Any]:
        if node_id not in self.pipeline_subgraphs:
            raise KeyError(node_id)
        return pipeline_detail_page(self.pipeline_subgraphs[node_id], offset=offset, limit=limit, local_id=local_id)

    def pipeline_trace(self, node_id: str, source_node_id: str, target_node_id: str,
                       *, source_version_id: str | None = None, source_field=None, target_field=None) -> dict[str, Any]:
        return self.trace_lineage(source_node_id, target_node_id, source_version_id=source_version_id,
                                  pipeline_node_id=node_id, source_field=source_field, target_field=target_field)

    def trace_lineage(self, source_node_id, target_node_id, *, source_version_id=None,
                      pipeline_node_id=None, source_field=None, target_field=None):
        from .pipeline_queries import trace_assets
        return trace_assets(self, source_node_id, target_node_id, source_version_id=source_version_id,
                            pipeline_node_id=pipeline_node_id, source_field=source_field, target_field=target_field)

    def node_detail(self, node_id: str) -> dict[str, Any]:
        if node_id not in self.nodes:
            raise KeyError(node_id)
        n_raw = deepcopy(self.nodes[node_id].raw)
        obj = n_raw.get("object") or {}
        if isinstance(obj, dict) and not obj.get("database") and obj.get("catalog"):
            obj["database"] = obj["catalog"]
        fqn = str(
            obj.get("fully_qualified_name")
            or (f"{obj.get('schema')}.{obj.get('name')}" if obj.get("schema") else obj.get("name", node_id))
        )
        title = str(n_raw.get("title") or obj.get("name") or node_id)
        basis, basis_detail = _resolve_basis(n_raw)
        fields_list = n_raw.get("fields", [])
        field_targets: list[tuple[str, str]] = [("node", node_id)]
        field_links_map: dict[str, list[dict[str, Any]]] = {}
        for f in fields_list:
            if not isinstance(f, dict):
                continue
            fid = str(f.get("field_id", ""))
            f_basis, f_detail = _resolve_basis(
                f, default_if_evidence=basis if basis != "unknown" else "direct"
            )
            if f.get("semantic_gap") and "basis" not in f:
                f_basis = "conflict"
            elif f.get("timezone") == "unknown" and "basis" not in f:
                f_basis = "pending"
            f["resolved_basis"] = f_basis
            f["resolved_basis_label"] = _BASIS_LABELS[f_basis]
            f["resolved_basis_detail"] = f_detail
            if fid:
                addresses = [("field", f"{node_id}.{fid}"), ("field", f"{node_id}#field.{fid}")]
                field_targets.extend(addresses)
                f_linked = self._collect_target_texts(addresses)
                if f_linked:
                    field_links_map[fid] = f_linked
        linked_texts = self._collect_target_texts(field_targets)
        pos_raw = (
            n_raw.get("position")
            if isinstance(n_raw.get("position"), dict)
            else {}
        )
        declared_stage = str(pos_raw.get("stage") or "unknown")
        if declared_stage not in _STAGE_LABELS:
            declared_stage = "unknown"
        pos_basis, _ = _resolve_basis(
            pos_raw if "basis" in pos_raw else n_raw
        )
        position_info = {
            "stage": declared_stage,
            "stage_label": _STAGE_LABELS[declared_stage],
            "declared_stage": declared_stage,
            "basis": pos_basis,
            "basis_label": _BASIS_LABELS[pos_basis],
            "note": str(pos_raw.get("note") or ""),
        }
        blocks = self._build_node_blocks(
            node_id=node_id,
            title=title,
            fqn=fqn,
            n_raw=n_raw,
            basis=basis,
            basis_detail=basis_detail,
            position_info=position_info,
            layout_info=None,
            field_links_map=field_links_map,
            linked_texts=linked_texts,
        )
        return {
            "node": deepcopy(self.nodes[node_id].raw),
            **({"granularity": "macro"} if self.pipeline_subgraphs else {}),
            "edges": [
                deepcopy(e.raw) for e in self.edges.values() if node_id in e.endpoints
            ],
            "text_ids": sorted(self.text_target_index.get(("node", node_id), set())),
            "blocks": blocks,
        }

    def edge_detail(self, edge_id: str) -> dict[str, Any]:
        if edge_id not in self.edges:
            raise KeyError(edge_id)
        edge = self.edges[edge_id]
        e_raw = deepcopy(edge.raw)
        e_basis, e_detail = _resolve_basis(e_raw)
        for mapping in e_raw.get("field_mappings", []) or []:
            if isinstance(mapping, dict):
                m_basis, m_detail = _resolve_basis(
                    mapping,
                    default_if_evidence=e_basis if e_basis != "unknown" else "direct",
                )
                if "basis" not in mapping and not mapping.get("evidence"):
                    m_basis = e_basis
                mapping["resolved_basis"] = m_basis
                mapping["resolved_basis_label"] = _BASIS_LABELS[m_basis]
                mapping["resolved_basis_detail"] = m_detail
        targets: list[tuple[str, str]] = [("edge", edge.edge_id)]
        if e_raw.get("transformation_id"):
            targets.append(("transformation", str(e_raw["transformation_id"])))
        e_texts = self._collect_target_texts(targets)
        if e_raw["kind"] == "lineage":
            from_id = str(e_raw["from_node_id"])
            to_id = str(e_raw["to_node_id"])
            node_ids = [from_id, to_id]
        else:
            node_ids = [str(x) for x in e_raw.get("node_ids", [])]
            from_id = node_ids[0] if node_ids else ""
            to_id = node_ids[1] if len(node_ids) > 1 else ""
        blocks = self._build_edge_blocks(
            edge_id=edge.edge_id,
            e_raw=e_raw,
            from_id=from_id,
            to_id=to_id,
            node_ids=node_ids,
            e_basis=e_basis,
            e_detail=e_detail,
            e_texts=e_texts,
        )
        return {
            "edge": deepcopy(edge.raw),
            **({"granularity": "macro"} if self.pipeline_subgraphs else {}),
            "linked_texts": e_texts,
            "blocks": blocks,
        }

    def text_detail(self, text_id: str) -> dict[str, Any]:
        if text_id not in self.texts:
            raise KeyError(text_id)
        text = self.texts[text_id]
        enriched = self._enrich_text_dict(text)
        return {
            **deepcopy(text.raw),
            "body": text.body,
            "blocks": enriched["blocks"],
        }

    def domain_view(self, domain_id: str) -> dict[str, Any]:
        domains = self.metadata.get("domains", {})
        if domain_id not in domains:
            raise KeyError(domain_id)
        d_meta = domains[domain_id] if isinstance(domains[domain_id], dict) else {}
        node_ids = self.domain_index.get(domain_id, set())
        ref_text_ids = set(d_meta.get("text_ids") or [])
        title = str(d_meta.get("title") or d_meta.get("name") or domain_id)
        name = str(d_meta.get("name") or d_meta.get("title") or domain_id)
        out: dict[str, Any] = {
            "domain_id": domain_id,
            "title": title,
            "name": name,
            "summary": str(d_meta.get("summary") or ""),
            "basis": str(d_meta.get("basis") or "inferred"),
            "entry_node_ids": list(d_meta.get("entry_node_ids") or []),
            "edge_ids": list(d_meta.get("edge_ids") or []),
            "nodes": [
                deepcopy(self.nodes[node_id].raw)
                for node_id in sorted(node_ids)
                if node_id in self.nodes
            ],
            "texts": [
                deepcopy(t.raw)
                for t in self.texts.values()
                if domain_id in t.raw.get("domain_ids", []) or t.text_id in ref_text_ids
            ],
        }
        if "status" in d_meta:
            out["status"] = d_meta["status"]
        return out

    def _impact_chain(self, source_version_id: str) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        current: str | None = source_version_id
        while current is not None:
            if current in seen:
                raise ValueError(f"Supersede cycle detected at {current}")
            if current not in self.source_versions:
                raise ValueError(
                    f"Unknown source version in supersede chain: {current}"
                )
            seen.add(current)
            chain.append(current)
            previous = self.source_versions[current].raw.get("supersedes")
            if previous is None:
                break
            if not isinstance(previous, str) or not previous:
                raise ValueError(
                    f"Invalid supersedes reference in {current}: {previous!r}"
                )
            current = previous
        return chain

    def source_impacts(self, source_version_id: str) -> dict[str, Any]:
        if source_version_id not in self.source_versions:
            raise KeyError(source_version_id)
        source = deepcopy(self.source_versions[source_version_id].raw)
        refs: set[tuple[str, str]] = set()
        occurrences: list[dict[str, Any]] = []
        chain = self._impact_chain(source_version_id)
        source_chain = set(chain)
        for version_id in chain:
            refs.update(self.evidence_index.get(version_id, set()))
            occurrences.extend(deepcopy(self.occurrences.get(version_id, [])))
        def mentions_source(value):
            if isinstance(value, dict):
                return value.get('source_version_id') in source_chain or any(mentions_source(item) for item in value.values())
            return isinstance(value, list) and any(mentions_source(item) for item in value)
        pipeline_impacts = []
        for pid, graph in sorted(self.pipeline_subgraphs.items()):
            if ('node', pid) not in refs:
                continue
            matched = {local_id for local_id, record in graph['records'].items() if mentions_source(record)}
            unresolved = set(self.uncertainty_index.get(pid, {}).get('local_ids', []))
            diagnostics = graph.get('diagnostics', [])
            source_diagnostics = [row for row in diagnostics if row.get('source_version_id') in source_chain
                                  or row.get('local_id') in matched]
            pipeline_impacts.append({
                'pipeline_node_id': pid, 'local_ids': sorted(matched),
                'local_id_scope': 'matched_source_versions', 'source_version_ids': sorted(source_chain),
                'gap_scope': 'entire_pipeline', 'semantic_gap_count': len(unresolved),
                'structural_diagnostic_count': len(diagnostics),
                'internal_gap_count': self.uncertainty_index.get(pid, {}).get('internal_gap_count', 0),
                'source_matched_gap_counts': {'semantic': len(unresolved & matched),
                                              'structural': len(source_diagnostics)},
            })
        return {
            "source": source,
            **({"granularity": "macro", "pipeline_impacts": pipeline_impacts} if self.pipeline_subgraphs else {}),
            "occurrences": occurrences,
            "review_candidates": [
                {"target_type": target_type, "target_id": target_id}
                for target_type, target_id in sorted(refs)
            ],
            "automatic_review_update": False,
        }

    def _collect_target_texts(
        self, targets: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        seen: set[tuple[str, str, str]] = set()
        results: list[dict[str, Any]] = []
        for target_type, target_id in targets:
            for text_id in sorted(
                self.text_target_index.get((target_type, target_id), set())
            ):
                text = self.texts.get(text_id)
                if text is None:
                    continue
                for link in text.raw.get("links", []):
                    if (
                        link.get("target_type") == target_type
                        and link.get("target_id") == target_id
                    ):
                        key = (text_id, target_type, target_id)
                        if key in seen:
                            continue
                        seen.add(key)
                        basis, _ = _resolve_basis(text.raw)
                        results.append(
                            {
                                "text_id": text_id,
                                "kind": text.raw.get("kind", "note"),
                                "title": text.raw.get("title", text_id),
                                "status": text.raw.get("status", ""),
                                "role": link.get("role", "describes"),
                                "target_type": target_type,
                                "target_id": target_id,
                                "basis": basis,
                                "basis_label": _BASIS_LABELS[basis],
                            }
                        )
        return results

    def _format_evidence_record(
        self,
        *,
        granularity: str,
        anchor: str,
        prefix_label: str,
        ref: dict[str, Any],
    ) -> dict[str, Any]:
        sv_id = str(ref.get("source_version_id") or "")
        sv = self.source_versions.get(sv_id)
        availability = str(sv.raw.get("availability", "unknown")) if sv else "unknown"
        supersedes = sv.raw.get("supersedes") if sv else None
        loc_str = _format_locator(ref.get("locator") or {})
        if supersedes:
            status_tag = "⚠ 版本演进"
            tail = f"源自 {sv_id} ({loc_str}，替代 {supersedes})"
        elif availability == "unavailable":
            status_tag = "⚠ 缺失原文"
            tail = f"源自 {sv_id} ({loc_str}，原始材料不可达)"
        else:
            status_tag = "● 原文可读"
            tail = f"源自 {sv_id} ({loc_str})"
        text = f"[{prefix_label} · {anchor}] {status_tag} — {tail}。"
        return {
            "granularity": granularity,
            "anchor": anchor,
            "source_version_id": sv_id,
            "availability": availability,
            "supersedes": supersedes,
            "locator": deepcopy(ref.get("locator") or {}),
            "text": text,
        }

    def _build_node_blocks(
        self,
        *,
        node_id: str,
        title: str,
        fqn: str,
        n_raw: dict[str, Any],
        basis: str,
        basis_detail: str,
        position_info: dict[str, Any],
        layout_info: dict[str, Any] | None,
        field_links_map: dict[str, list[dict[str, Any]]],
        linked_texts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        obj = deepcopy(n_raw.get("object") or {})
        meta_block = {
            "node_id": node_id,
            "title": title,
            "fqn": fqn,
            "object": obj,
            "domain_ids": list(n_raw.get("domain_ids") or []),
            "ui_visible": bool(n_raw.get("ui_visible", True)),
            "basis": basis,
            "basis_label": _BASIS_LABELS[basis],
            "basis_detail": basis_detail,
            "position": deepcopy(position_info),
            "layout": deepcopy(layout_info) if layout_info else None,
        }

        enriched_fields: list[dict[str, Any]] = []
        for f in n_raw.get("fields", []) or []:
            if not isinstance(f, dict):
                continue
            f_copy = deepcopy(f)
            f_copy.setdefault("comment", "")
            f_copy.setdefault("usage_note", "")
            enriched_fields.append(f_copy)

        structural_relations: list[dict[str, Any]] = []
        for edge in self.edges.values():
            if node_id not in edge.endpoints:
                continue
            e_raw = edge.raw
            e_basis, _ = _resolve_basis(e_raw)
            if e_raw.get("kind") == "lineage":
                direction = (
                    "downstream"
                    if e_raw.get("from_node_id") == node_id
                    else "upstream"
                )
                peer_node_ids = (
                    [str(e_raw["to_node_id"])]
                    if direction == "downstream"
                    else [str(e_raw["from_node_id"])]
                )
            else:
                direction = "peer"
                peer_node_ids = [
                    str(x) for x in e_raw.get("node_ids", []) if x != node_id
                ]
            structural_relations.append(
                {
                    "edge_id": edge.edge_id,
                    "kind": str(e_raw.get("kind") or ""),
                    "direction": direction,
                    "peer_node_ids": peer_node_ids,
                    "transformation_id": str(e_raw.get("transformation_id") or ""),
                    "summary": str(e_raw.get("summary") or ""),
                    "basis": e_basis,
                    "basis_label": _BASIS_LABELS[e_basis],
                }
            )

        business_block = {
            "business_definition": str(n_raw.get("business_definition") or ""),
            "effect_outlook": _normalize_effect_outlook(
                n_raw.get("effect_outlook"), default_basis="inferred"
            ),
            "fields": enriched_fields,
            "structural_relations": structural_relations,
        }

        mounts_linked: list[dict[str, Any]] = []
        for item in linked_texts:
            m_item = deepcopy(item)
            m_item["mount_granularity"] = (
                "field" if m_item.get("target_type") == "field" else "node"
            )
            m_item["is_sql_ssot"] = m_item.get("kind") == "script"
            mounts_linked.append(m_item)

        mounts_block = {
            "linked_texts": mounts_linked,
            "field_links": deepcopy(field_links_map),
            "sql_script_refs": sorted(
                {
                    t["text_id"]
                    for t in mounts_linked
                    if t.get("kind") == "script"
                }
            ),
        }

        version_records: list[dict[str, Any]] = []
        for ref in n_raw.get("evidence", []) or []:
            if isinstance(ref, dict):
                version_records.append(
                    self._format_evidence_record(
                        granularity="node",
                        anchor=fqn,
                        prefix_label="整表溯源",
                        ref=ref,
                    )
                )
        for f in enriched_fields:
            fname = str(f.get("name") or f.get("field_id") or "")
            for ref in f.get("evidence", []) or []:
                if isinstance(ref, dict):
                    version_records.append(
                        self._format_evidence_record(
                            granularity="field",
                            anchor=f"{fqn}.{fname}",
                            prefix_label="字段溯源",
                            ref=ref,
                        )
                    )

        issue_records: list[dict[str, Any]] = []
        if basis in ("conflict", "pending"):
            issue_records.append(
                {
                    "granularity": "node",
                    "anchor": fqn,
                    "basis": basis,
                    "basis_label": _BASIS_LABELS[basis],
                    "related_text_ids": [
                        t["text_id"]
                        for t in mounts_linked
                        if t.get("kind") == "issue"
                    ],
                    "text": f"[整表 · {fqn}] ⚠ {_BASIS_LABELS[basis]} — 表级状态存在待确认或口径冲突。",
                }
            )
        for f in enriched_fields:
            fid = str(f.get("field_id") or "")
            fname = str(f.get("name") or fid)
            f_anchor = f"{fqn}.{fname}"
            f_basis = str(f.get("resolved_basis") or "unknown")
            f_issues = [
                t["text_id"]
                for t in field_links_map.get(fid, [])
                if t.get("kind") == "issue"
            ]
            if (
                f.get("semantic_gap")
                or f_basis in ("conflict", "pending")
                or f_issues
            ):
                detail_parts: list[str] = []
                if f.get("semantic_gap"):
                    detail_parts.append(str(f["semantic_gap"]))
                elif f.get("timezone") == "unknown":
                    detail_parts.append("时区未知 (timezone: unknown)。")
                else:
                    detail_parts.append(
                        f"字段存在{_BASIS_LABELS.get(f_basis, '待核实')}事项。"
                    )
                if f_issues:
                    detail_parts.append(f"关联问题单: {', '.join(f_issues)}")
                detail_str = " ".join(detail_parts)
                issue_records.append(
                    {
                        "granularity": "field",
                        "anchor": f_anchor,
                        "field_id": fid,
                        "basis": f_basis,
                        "basis_label": _BASIS_LABELS.get(f_basis, f_basis),
                        "related_text_ids": f_issues,
                        "text": f"[字段 · {f_anchor}] ⚠ {_BASIS_LABELS.get(f_basis, f_basis)} — {detail_str}",
                    }
                )
        for t in mounts_linked:
            if t.get("target_type") == "node" and t.get("kind") == "issue":
                issue_records.append(
                    {
                        "granularity": "node",
                        "anchor": fqn,
                        "basis": t["basis"],
                        "basis_label": t["basis_label"],
                        "related_text_ids": [t["text_id"]],
                        "text": f"[整表 · {fqn}] ⚠ 挂载问题 ({t['text_id']}) — {t['title']}。",
                    }
                )

        version_and_issues_block = {
            "version_records": version_records,
            "issue_records": issue_records,
            "summary_lines": [r["text"] for r in version_records]
            + [r["text"] for r in issue_records],
        }
        return {
            "meta": meta_block,
            "business": business_block,
            "mounts": mounts_block,
            "version_and_issues": version_and_issues_block,
        }

    def _build_edge_blocks(
        self,
        *,
        edge_id: str,
        e_raw: dict[str, Any],
        from_id: str,
        to_id: str,
        node_ids: list[str],
        e_basis: str,
        e_detail: str,
        e_texts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        meta_block = {
            "edge_id": edge_id,
            "kind": str(e_raw.get("kind") or ""),
            "from_node_id": from_id,
            "to_node_id": to_id,
            "node_ids": list(node_ids),
            "transformation_id": str(e_raw.get("transformation_id") or ""),
            "cardinality": str(e_raw.get("cardinality") or ""),
            "basis": e_basis,
            "basis_label": _BASIS_LABELS[e_basis],
            "basis_detail": e_detail,
        }

        mappings_copy = deepcopy(e_raw.get("field_mappings") or [])
        for m in mappings_copy:
            if isinstance(m, dict):
                m.setdefault("note", "")

        business_block = {
            "summary": str(e_raw.get("summary") or ""),
            "effect_outlook": _normalize_effect_outlook(
                e_raw.get("effect_outlook"), default_basis="inferred"
            ),
            "field_mappings": mappings_copy,
            "join_keys": list(e_raw.get("join_keys") or []),
        }

        mounts_linked: list[dict[str, Any]] = []
        for item in e_texts:
            m_item = deepcopy(item)
            m_item["mount_granularity"] = str(m_item.get("target_type") or "edge")
            m_item["is_sql_ssot"] = m_item.get("kind") == "script"
            mounts_linked.append(m_item)

        mounts_block = {
            "linked_texts": mounts_linked,
            "sql_script_refs": sorted(
                {
                    t["text_id"]
                    for t in mounts_linked
                    if t.get("kind") == "script"
                }
            ),
        }

        version_records: list[dict[str, Any]] = []
        for ref in e_raw.get("evidence", []) or []:
            if isinstance(ref, dict):
                version_records.append(
                    self._format_evidence_record(
                        granularity="edge",
                        anchor=edge_id,
                        prefix_label="关系溯源",
                        ref=ref,
                    )
                )
        for m in mappings_copy:
            if not isinstance(m, dict):
                continue
            m_anchor = f"{m.get('from_field', '?')} ➡ {m.get('to_field', '?')}"
            for ref in m.get("evidence", []) or []:
                if isinstance(ref, dict):
                    version_records.append(
                        self._format_evidence_record(
                            granularity="field_mapping",
                            anchor=m_anchor,
                            prefix_label="映射溯源",
                            ref=ref,
                        )
                    )

        issue_records: list[dict[str, Any]] = []
        if e_raw.get("kind") == "association" and e_raw.get("cardinality") == "unknown":
            issue_records.append(
                {
                    "granularity": "edge",
                    "anchor": edge_id,
                    "basis": e_basis,
                    "basis_label": _BASIS_LABELS[e_basis],
                    "related_text_ids": [],
                    "text": f"[关联关系 · {edge_id}] ⚠ 基数未知 — JOIN 关联基数未知 (cardinality: unknown)，需结合主键或采样核实。",
                }
            )
        elif e_basis in ("conflict", "pending"):
            issue_records.append(
                {
                    "granularity": "edge",
                    "anchor": edge_id,
                    "basis": e_basis,
                    "basis_label": _BASIS_LABELS[e_basis],
                    "related_text_ids": [],
                    "text": f"[关联关系 · {edge_id}] ⚠ {_BASIS_LABELS[e_basis]} — 关系级存在待确认或口径冲突。",
                }
            )
        for m in mappings_copy:
            if not isinstance(m, dict):
                continue
            m_basis = str(m.get("resolved_basis") or e_basis)
            m_anchor = f"{m.get('from_field', '?')} ➡ {m.get('to_field', '?')}"
            if m_basis in ("conflict", "pending"):
                note_str = str(
                    m.get("note") or f"字段映射存在{_BASIS_LABELS[m_basis]}。"
                )
                issue_records.append(
                    {
                        "granularity": "field_mapping",
                        "anchor": m_anchor,
                        "basis": m_basis,
                        "basis_label": _BASIS_LABELS[m_basis],
                        "related_text_ids": [
                            t["text_id"]
                            for t in mounts_linked
                            if t.get("kind") == "issue"
                        ],
                        "text": f"[字段映射 · {m_anchor}] ⚠ {_BASIS_LABELS[m_basis]} — {note_str}",
                    }
                )
        for t in mounts_linked:
            if t.get("kind") == "issue":
                issue_records.append(
                    {
                        "granularity": "edge",
                        "anchor": edge_id,
                        "basis": t["basis"],
                        "basis_label": t["basis_label"],
                        "related_text_ids": [t["text_id"]],
                        "text": f"[关联关系 · {edge_id}] ⚠ 挂载问题 ({t['text_id']}) — {t['title']}。",
                    }
                )

        version_and_issues_block = {
            "version_records": version_records,
            "issue_records": issue_records,
            "summary_lines": [r["text"] for r in version_records]
            + [r["text"] for r in issue_records],
        }
        return {
            "meta": meta_block,
            "business": business_block,
            "mounts": mounts_block,
            "version_and_issues": version_and_issues_block,
        }

    def _build_text_blocks(
        self, text: TextAsset, payload: dict[str, Any]
    ) -> dict[str, Any]:
        kind = str(payload.get("kind") or "note")
        is_sql_ssot = kind == "script"
        meta_block = {
            "text_id": text.text_id,
            "title": str(payload.get("title") or text.text_id),
            "kind": kind,
            "status": str(payload.get("status") or ""),
            "domain_ids": list(payload.get("domain_ids") or []),
            "basis": payload["resolved_basis"],
            "basis_label": payload["resolved_basis_label"],
            "basis_detail": payload["resolved_basis_detail"],
            "is_sql_ssot": is_sql_ssot,
        }
        business_block = {
            "body": payload.get("body", ""),
            "claims": deepcopy(payload.get("claims") or []),
            "script_versions": deepcopy(payload.get("script_versions") or []),
            "is_sql_ssot": is_sql_ssot,
        }
        mounts_block = {
            "links": deepcopy(payload.get("links") or []),
        }

        version_records: list[dict[str, Any]] = []
        for ref in payload.get("evidence", []) or []:
            if isinstance(ref, dict):
                version_records.append(
                    self._format_evidence_record(
                        granularity="text",
                        anchor=text.text_id,
                        prefix_label="文本溯源",
                        ref=ref,
                    )
                )
        for claim in payload.get("claims", []) or []:
            if not isinstance(claim, dict):
                continue
            cid = str(claim.get("claim_id") or "claim")
            for ref in claim.get("evidence", []) or []:
                if isinstance(ref, dict):
                    version_records.append(
                        self._format_evidence_record(
                            granularity="claim",
                            anchor=f"{text.text_id}.{cid}",
                            prefix_label="断言溯源",
                            ref=ref,
                        )
                    )
        for version in payload.get("script_versions", []) or []:
            if not isinstance(version, dict):
                continue
            vid = str(version.get("version_id") or text.text_id)
            for ref in version.get("evidence", []) or []:
                if isinstance(ref, dict):
                    version_records.append(
                        self._format_evidence_record(
                            granularity="script_version",
                            anchor=vid,
                            prefix_label="脚本版本溯源",
                            ref=ref,
                        )
                    )

        issue_records: list[dict[str, Any]] = []
        if kind == "issue":
            issue_records.append(
                {
                    "granularity": "text",
                    "anchor": text.text_id,
                    "basis": payload["resolved_basis"],
                    "basis_label": payload["resolved_basis_label"],
                    "related_text_ids": [text.text_id],
                    "text": f"[问题单 · {text.text_id}] ⚠ {payload.get('status') or payload['resolved_basis_label']} — {payload.get('title', text.text_id)}。",
                }
            )
        for claim in payload.get("claims", []) or []:
            if not isinstance(claim, dict):
                continue
            c_basis = str(claim.get("resolved_basis") or "unknown")
            cid = str(claim.get("claim_id") or "claim")
            stmt = str(claim.get("statement") or claim.get("text") or "")
            if c_basis in ("conflict", "pending"):
                issue_records.append(
                    {
                        "granularity": "claim",
                        "anchor": f"{text.text_id}.{cid}",
                        "basis": c_basis,
                        "basis_label": _BASIS_LABELS.get(c_basis, c_basis),
                        "related_text_ids": [text.text_id],
                        "text": f"[断言 · {text.text_id}.{cid}] ⚠ {_BASIS_LABELS.get(c_basis, c_basis)} — {stmt}",
                    }
                )
        for version in payload.get("script_versions", []) or []:
            if not isinstance(version, dict):
                continue
            vid = str(version.get("version_id") or "")
            v_status = str((version.get("validation") or {}).get("status") or "unexecuted")
            if v_status == "unexecuted":
                issue_records.append(
                    {
                        "granularity": "script_version",
                        "anchor": vid,
                        "basis": "pending",
                        "basis_label": "未执行验证",
                        "related_text_ids": [text.text_id],
                        "text": f"[脚本版本 · {vid}] ⚠ 未执行验证 (unexecuted) — 代码文件 {version.get('code_path', '')} 尚未在目标库执行验证。",
                    }
                )

        version_and_issues_block = {
            "version_records": version_records,
            "issue_records": issue_records,
            "summary_lines": [r["text"] for r in version_records]
            + [r["text"] for r in issue_records],
        }
        return {
            "meta": meta_block,
            "business": business_block,
            "mounts": mounts_block,
            "version_and_issues": version_and_issues_block,
        }

    def _enrich_text_dict(self, text: TextAsset) -> dict[str, Any]:
        payload = {**deepcopy(text.raw), "body": text.body}
        basis, basis_detail = _resolve_basis(text.raw)
        if not text.raw.get("basis") and text.raw.get("claims"):
            claim_bases = [
                _resolve_basis(c)[0]
                for c in text.raw.get("claims", [])
                if isinstance(c, dict)
            ]
            if "conflict" in claim_bases or text.raw.get("kind") == "issue":
                basis = "conflict" if "conflict" in text.text_id else basis
            elif "verified" in claim_bases:
                basis = "verified"
            elif "direct" in claim_bases:
                basis = "direct"
            elif "inferred" in claim_bases:
                basis = "inferred"
        payload["resolved_basis"] = basis
        payload["resolved_basis_label"] = _BASIS_LABELS[basis]
        payload["resolved_basis_detail"] = basis_detail
        for claim in payload.get("claims", []):
            if isinstance(claim, dict):
                c_basis, c_detail = _resolve_basis(claim)
                claim["resolved_basis"] = c_basis
                claim["resolved_basis_label"] = _BASIS_LABELS[c_basis]
                claim["resolved_basis_detail"] = c_detail
        for version in payload.get("script_versions", []):
            if isinstance(version, dict) and isinstance(version.get("code_path"), str):
                code_file = (self.root / version["code_path"]).resolve()
                if code_file.is_relative_to(self.root) and code_file.is_file():
                    try:
                        from .probes import decode_bytes_auto
                        version["code_preview"], _ = decode_bytes_auto(code_file.read_bytes())
                    except OSError:
                        version["code_preview"] = ""
        payload["blocks"] = self._build_text_blocks(text, payload)
        return payload

    def topology(self, domain: str | None = None) -> dict[str, Any]:
        if domain:
            if domain not in self.metadata.get("domains", {}):
                raise KeyError(domain)
            selected_node_ids = sorted(self.domain_index.get(domain, set()))
        else:
            selected_node_ids = sorted(self.nodes.keys())

        selected_set = set(selected_node_ids)
        active_edges = [
            e
            for e in self.edges.values()
            if e.endpoints <= selected_set
        ]
        node_meta: dict[str, dict[str, Any]] = {}
        for nid in selected_node_ids:
            n_raw = self.nodes[nid].raw
            pos_raw = n_raw.get("position") if isinstance(n_raw.get("position"), dict) else {}
            declared_stage = str(pos_raw.get("stage") or "unknown")
            if declared_stage not in _STAGE_LABELS:
                declared_stage = "unknown"
            pos_basis, _ = _resolve_basis(pos_raw if "basis" in pos_raw else n_raw)
            node_meta[nid] = {
                "declared_stage": declared_stage,
                "pos_basis": pos_basis,
                "pos_basis_label": _BASIS_LABELS[pos_basis],
                "pos_note": str(pos_raw.get("note") or ""),
            }

        layout = compute_topology_layout(
            {nid: meta["declared_stage"] for nid, meta in node_meta.items()},
            ((e.raw["from_node_id"], e.raw["to_node_id"]) for e in active_edges if e.raw["kind"] == "lineage"),
            (e.raw["node_ids"] for e in active_edges if e.raw["kind"] == "association"),
        )
        for nid, meta in node_meta.items():
            meta.update(layout.nodes[nid])
            meta["stage"] = layout.stages[nid]
            meta["stage_label"] = _STAGE_LABELS[meta["stage"]]
            if meta["layout_source"] is None:
                if meta["declared_stage"] != "unknown":
                    meta["layout_source"] = f"stage_{meta['pos_basis']}"
                    meta["layout_source_label"] = f"位置推理/声明 ({meta['pos_basis_label']})"
                    prefix = meta["pos_note"] or f"无活动边，按表位置属性 ({meta['stage_label']}) 定位"
                else:
                    meta["layout_source"] = "fallback_unknown"
                    meta["layout_source_label"] = "默认归置 (未定位置)"
                    prefix = "无活动边且未声明表位置，归入默认层"
                meta["layout_reason"] = f"{prefix}；{meta['layout_reason']}"

        layers_out = [
            {"layer_index": idx, "title": f"L{idx} · 数据对象层", "node_ids": nids}
            for idx, nids in enumerate(layout.layers)
        ]

        nodes_out: list[dict[str, Any]] = []
        for nid in selected_node_ids:
            n_raw = deepcopy(self.nodes[nid].raw)
            obj = n_raw.get("object") or {}
            if isinstance(obj, dict) and not obj.get("database") and obj.get("catalog"):
                obj["database"] = obj["catalog"]
            fqn = str(
                obj.get("fully_qualified_name")
                or (f"{obj.get('schema')}.{obj.get('name')}" if obj.get("schema") else obj.get("name", nid))
            )
            title = str(n_raw.get("title") or obj.get("name") or nid)
            basis, basis_detail = _resolve_basis(n_raw)
            fields_list = n_raw.get("fields", [])
            field_targets: list[tuple[str, str]] = [("node", nid)]
            field_links_map: dict[str, list[dict[str, Any]]] = {}
            has_field_gap = False
            for f in fields_list:
                if not isinstance(f, dict):
                    continue
                fid = str(f.get("field_id", ""))
                f_basis, f_detail = _resolve_basis(
                    f, default_if_evidence=basis if basis != "unknown" else "direct"
                )
                if f.get("semantic_gap") and "basis" not in f:
                    f_basis = "conflict"
                elif f.get("timezone") == "unknown" and "basis" not in f:
                    f_basis = "pending"
                f["resolved_basis"] = f_basis
                f["resolved_basis_label"] = _BASIS_LABELS[f_basis]
                f["resolved_basis_detail"] = f_detail
                if f_basis in ("conflict", "pending") or f.get("semantic_gap"):
                    has_field_gap = True
                if fid:
                    addresses = [("field", f"{nid}.{fid}"), ("field", f"{nid}#field.{fid}")]
                    field_targets.extend(addresses)
                    f_linked = self._collect_target_texts(addresses)
                    if f_linked:
                        field_links_map[fid] = f_linked

            linked_texts = self._collect_target_texts(field_targets)
            has_issue = any(t["kind"] == "issue" for t in linked_texts)
            meta = node_meta[nid]
            position_info = {
                "stage": meta["stage"],
                "stage_label": meta["stage_label"],
                "declared_stage": meta["declared_stage"],
                "basis": meta["pos_basis"],
                "basis_label": meta["pos_basis_label"],
                "note": meta["pos_note"],
            }
            layout_info = {
                "layer_index": meta["layer_index"],
                "layout_source": meta["layout_source"],
                "layout_source_label": meta["layout_source_label"],
                "layout_reason": meta["layout_reason"],
                "in_degree": meta["in_degree"],
                "out_degree": meta["out_degree"],
                "in_cycle": meta["in_cycle"],
                "component_rank": meta["component_rank"],
                "group_id": meta["group_id"],
                "group_kind": meta["group_kind"],
                "anchor_group_id": meta["anchor_group_id"],
            }
            node_blocks = self._build_node_blocks(
                node_id=nid,
                title=title,
                fqn=fqn,
                n_raw=n_raw,
                basis=basis,
                basis_detail=basis_detail,
                position_info=position_info,
                layout_info=layout_info,
                field_links_map=field_links_map,
                linked_texts=linked_texts,
            )
            nodes_out.append(
                {
                    "node_id": nid,
                    "title": title,
                    "fqn": fqn,
                    "raw": n_raw,
                    "basis": basis,
                    "basis_label": _BASIS_LABELS[basis],
                    "basis_detail": basis_detail,
                    "position": position_info,
                    "layout": layout_info,
                    "has_conflict": has_field_gap or has_issue or basis in ("conflict", "pending"),
                    "field_links": field_links_map,
                    "linked_texts": linked_texts,
                    "blocks": node_blocks,
                }
            )

        edges_out: list[dict[str, Any]] = []
        for edge in active_edges:
            e_raw = deepcopy(edge.raw)
            e_basis, e_detail = _resolve_basis(e_raw)
            for mapping in e_raw.get("field_mappings", []) or []:
                if isinstance(mapping, dict):
                    m_basis, m_detail = _resolve_basis(
                        mapping,
                        default_if_evidence=e_basis if e_basis != "unknown" else "direct",
                    )
                    if "basis" not in mapping and not mapping.get("evidence"):
                        m_basis = e_basis
                    mapping["resolved_basis"] = m_basis
                    mapping["resolved_basis_label"] = _BASIS_LABELS[m_basis]
                    mapping["resolved_basis_detail"] = m_detail
            targets: list[tuple[str, str]] = [("edge", edge.edge_id)]
            if e_raw.get("transformation_id"):
                targets.append(("transformation", str(e_raw["transformation_id"])))
            e_texts = self._collect_target_texts(targets)
            if e_raw["kind"] == "lineage":
                from_id = str(e_raw["from_node_id"])
                to_id = str(e_raw["to_node_id"])
                node_ids = [from_id, to_id]
            else:
                node_ids = [str(x) for x in e_raw.get("node_ids", [])]
                from_id = node_ids[0] if node_ids else ""
                to_id = node_ids[1] if len(node_ids) > 1 else ""
            edge_blocks = self._build_edge_blocks(
                edge_id=edge.edge_id,
                e_raw=e_raw,
                from_id=from_id,
                to_id=to_id,
                node_ids=node_ids,
                e_basis=e_basis,
                e_detail=e_detail,
                e_texts=e_texts,
            )
            edges_out.append(
                {
                    "edge_id": edge.edge_id,
                    "kind": e_raw["kind"],
                    "from_node_id": from_id,
                    "to_node_id": to_id,
                    "node_ids": node_ids,
                    "transformation_id": e_raw.get("transformation_id", ""),
                    "summary": e_raw.get("summary", ""),
                    "basis": e_basis,
                    "basis_label": _BASIS_LABELS[e_basis],
                    "basis_detail": e_detail,
                    "has_conflict": any(t["kind"] == "issue" for t in e_texts) or e_basis in ("conflict", "pending"),
                    "linked_texts": e_texts,
                    "raw": e_raw,
                    "blocks": edge_blocks,
                }
            )

        texts_out: list[dict[str, Any]] = []
        for text in self.texts.values():
            raw_domains = text.raw.get("domain_ids") or []
            if domain and domain not in raw_domains:
                continue
            texts_out.append(self._enrich_text_dict(text))

        sources_out: list[dict[str, Any]] = []
        for sv_id, sv in sorted(self.source_versions.items()):
            impacts = self.source_impacts(sv_id)
            sources_out.append(
                {
                    "source_version_id": sv_id,
                    "raw": deepcopy(sv.raw),
                    "occurrences": impacts["occurrences"],
                    "review_candidates": impacts["review_candidates"],
                    "automatic_review_update": impacts["automatic_review_update"],
                }
            )

        cid = self.metadata.get("catalog_id") or self.metadata["kb_id"]
        return {
            "catalog_id": cid,
            **({"granularity": "macro"} if self.pipeline_subgraphs else {}),
            "kb_id": self.metadata["kb_id"],
            "title": self.metadata.get("title", cid),
            "description": self.metadata.get("description", ""),
            "format_version": self.metadata["format_version"],
            "domain": domain,
            "domains": deepcopy(self.metadata.get("domains", {})),
            "layers": layers_out,
            "nodes": nodes_out,
            "edges": edges_out,
            "texts": texts_out,
            "sources": sources_out,
        }
