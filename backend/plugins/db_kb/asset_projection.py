"""Bounded semantic views shared by delivery pages and the new read tools.

The authoritative records are never changed.  A Projection is a snapshot reader:
reuse it while rendering a catalog, and create a new instance after a mutation.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .asset_model import KnowledgeAssets
from .catalog_files import script_location, text_location

PROJECTION_VERSION = "delivery-projection/1"
_NO_PROSE = {"evidence", "locator", "anchors", "char_range", "code_preview"}
_ROLES = ("result", "pipeline", "intermediate", "upstream", "reference", "unknown")


class StaleCatalogError(ValueError):
    """A continuation belongs to another authoritative catalog snapshot."""


def asset_fingerprint(assets: KnowledgeAssets) -> str:
    try:
        from .asset_mutations import asset_content_fingerprint
    except ImportError:
        payload = {"metadata": assets.metadata,
                   "nodes": {key: value.raw for key, value in assets.nodes.items()},
                   "edges": {key: value.raw for key, value in assets.edges.items()},
                   "texts": {key: {"raw": value.raw, "body": value.body} for key, value in assets.texts.items()},
                   "pipeline_subgraphs": assets.pipeline_subgraphs}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")).hexdigest()
    return asset_content_fingerprint(assets)


def _brief(value: Any, limit: int = 100) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:max(0, limit - 1)].rstrip() + "…"


def _semantic(value: Any) -> Any:
    """Keep semantic/verification values without nested evidence or raw code."""
    if isinstance(value, dict):
        return {key: _semantic(item) for key, item in value.items() if key not in _NO_PROSE}
    if isinstance(value, list):
        return [_semantic(item) for item in value]
    return deepcopy(value)


def node_identity(assets: KnowledgeAssets, node_id: str) -> dict[str, Any]:
    raw = assets.nodes[node_id].raw
    obj = raw.get("object") or {}
    pipeline = obj.get("type") == "temp_pipeline" or node_id in assets.pipeline_subgraphs
    name = str(obj.get("name") or raw.get("title") or node_id)
    title = str(raw.get("title") or name)
    display_source = None
    if pipeline:
        supplied = next((value for value in (obj.get("name"), raw.get("title")) if _readable_label(value, node_id)), None)
        if supplied:
            name = str(supplied)
        else:
            name, display_source = _pipeline_label(assets, node_id, raw)
        if not _readable_label(title, node_id):
            title = name
    fqn = "" if pipeline else str(obj.get("fully_qualified_name") or
                                  (f"{obj['schema']}.{name}" if obj.get("schema") else name))
    return {"node_id": node_id, "name": fqn or name, "title": title,
            "object_type": obj.get("type", "unknown"), "basis": _basis(raw),
            **({"display_name_source": display_source} if display_source else {})}


def _readable_label(value, identity):
    if not isinstance(value, str) or not value.strip():
        return False
    value = value.strip().strip("`")
    if re.fullmatch(r"加工管道\s*\(\s*\d+\s*个内部表\s*\)", value):
        return False
    return value.casefold() != str(identity).casefold() and not re.fullmatch(
        r"(?:(?:node_|script_|text_)?(?:pipe_)?)?[0-9a-f]{12,}(?:\.[a-z0-9]+)?", value, re.I)


def _pipeline_label(assets, node_id, raw):
    """Name an otherwise opaque component from registered source identities only."""
    graph = assets.pipeline_subgraphs.get(node_id) or {}
    records = list(graph.get("records", {}).values())
    source_ids = {row.get("source_version_id") for row in records} - {None}
    bound_ids = {tid for row in records for tid in row.get("text_ids", [])}
    direct_labels, associated_labels = [], []
    for tid, text in assets.texts.items():
        if text.raw.get("kind") != "script":
            continue
        direct = tid in bound_ids or any(link.get("target_type") == "node" and link.get("target_id") == node_id
                                        for link in text.raw.get("links", []))
        associated = (any(ref.get("source_version_id") in source_ids for ref in text.raw.get("evidence", []))
                      or any(version.get("source_version_id") in source_ids or version.get("version_id") in source_ids
                             for version in text.raw.get("script_versions", [])))
        title = text.raw.get("title")
        if _readable_label(title, tid):
            if direct:
                direct_labels.append(str(title).strip())
            elif associated:
                associated_labels.append(str(title).strip())
    labels = direct_labels or associated_labels
    if labels:
        labels = sorted(set(labels), key=str.casefold)
        suffix = f" (+{len(labels) - 1} scripts)" if len(labels) > 1 else ""
        return "Pipeline · " + _brief(labels[0], 100) + suffix, "bound_script_title"
    paths = [str(path) for row in records for path in row.get("rel_paths", [])]
    for sid in sorted(source_ids):
        paths += [str(row.get("path") or row.get("rel_path") or row.get("original_path") or "")
                  for row in assets.occurrences.get(sid, [])]
    filenames = sorted({path.replace("\\", "/").rsplit("/", 1)[-1] for path in paths if path}, key=str.casefold)
    filenames = [value for value in filenames if _readable_label(value, node_id)]
    if filenames:
        suffix = f" (+{len(filenames) - 1} source files)" if len(filenames) > 1 else ""
        return "Pipeline · " + _brief(filenames[0], 100) + suffix, "source_filename"
    if raw.get("business_definition"):
        return "Pipeline · " + _brief(raw["business_definition"], 100), "business_definition"
    return "Unnamed pipeline", "unavailable"


def _resolve_node(assets: KnowledgeAssets, target: str) -> str:
    try:
        from .logical_assets import resolve_node
    except ImportError:
        if target in assets.nodes:
            return target
        exact = [nid for nid in assets.nodes if node_identity(assets, nid)["name"].casefold() == target.casefold()]
        candidates = exact or [nid for nid, node in assets.nodes.items()
                               if str(node.raw.get("object", {}).get("name", "")).casefold() == target.casefold()]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            raise ValueError("Ambiguous node target: " + ", ".join(candidates))
        raise KeyError(target)
    return resolve_node(assets, target)


def _resolve_asset(assets, kind, target):
    records = assets.edges if kind == "edge" else assets.texts
    if target in records:
        return target
    try:
        from . import logical_assets
        resolver = getattr(logical_assets, f"resolve_{kind}")
    except (ImportError, AttributeError):
        raise KeyError(target) from None
    return resolver(assets, target)


def _rows(value):
    return [row for row in value or [] if isinstance(row, dict)]


def _basis(raw):
    verification = raw.get("verification") or {}
    if verification.get("locked") and verification.get("verified_by") == "user_confirm":
        return "verified"
    if not raw.get("basis") and raw.get("semantic_gap"):
        return "conflict"
    if not raw.get("basis") and raw.get("timezone") == "unknown":
        return "pending"
    return raw.get("basis") or ("direct" if raw.get("evidence") else "unknown")


def _evidence_refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "evidence" and isinstance(item, list):
                yield from (row for row in item if isinstance(row, dict))
            elif key != "evidence":
                yield from _evidence_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _evidence_refs(item)


def _locator(ref):
    locator = ref.get("locator") or {}
    result = {key: deepcopy(ref[key]) for key in ("source_version_id", "unit_id", "char_range") if key in ref}
    compact = {key: deepcopy(locator[key]) for key in
               ("lines", "line", "start_line", "end_line", "page", "sheet", "range", "anchor", "statement_index")
               if key in locator}
    # A DOCX locator can contain thousands of repeated XML coordinates.  The
    # source, unit/character range and anchor identify the same source location.
    anchors = _rows(locator.get("anchors"))
    if anchors:
        compact["anchors"] = [{key: row[key] for key in
                               ("anchor", "anchor_kind", "part", "paragraph_index", "table_index") if key in row}
                              for row in anchors]
    if compact:
        result["locator"] = compact
    return result


class Projection:
    """Read one stable KnowledgeAssets snapshot without serializing its raw data."""

    def __init__(self, assets: KnowledgeAssets, *, fingerprint: str | None = None):
        self.assets = assets
        self.fingerprint = fingerprint or asset_fingerprint(assets)
        self.identities = {nid: node_identity(assets, nid) for nid in assets.nodes}
        self.incoming, self.outgoing, self.associations = defaultdict(list), defaultdict(list), defaultdict(list)
        for eid, edge in sorted(assets.edges.items()):
            raw = edge.raw
            if raw.get("kind") == "lineage":
                self.incoming[raw["to_node_id"]].append(eid)
                self.outgoing[raw["from_node_id"]].append(eid)
            else:
                for nid in raw.get("node_ids") or []:
                    self.associations[nid].append(eid)
        self.mounts = defaultdict(list)
        self._variants = {}
        for tid, text in sorted(assets.texts.items()):
            for link in _rows(text.raw.get("links")):
                self.mounts[(link.get("target_type"), link.get("target_id"))].append((tid, link))

    def _start(self, kind, expected_catalog_fingerprint=None):
        if expected_catalog_fingerprint is not None and expected_catalog_fingerprint != self.fingerprint:
            raise StaleCatalogError("Catalog changed; restart the query instead of joining different snapshots")
        return {"projection_version": PROJECTION_VERSION, "catalog_id": self.assets.catalog_id,
                "catalog_fingerprint": self.fingerprint, "asset_kind": kind}

    def _page(self, rows, *, section, query, offset, limit):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Pagination requires offset >= 0 and 1 <= limit <= 1000")
        selected = rows[offset:offset + limit]
        next_offset = offset + len(selected)
        page = {"total": len(rows), "offset": offset, "limit": limit, "returned": len(selected),
                "partial": offset > 0 or next_offset < len(rows), "next_query": None}
        if next_offset < len(rows):
            page["next_query"] = {**query, "section": section, "offset": next_offset, "limit": limit,
                                  "expected_catalog_fingerprint": self.fingerprint}
        return selected, page

    def _text_card(self, tid):
        text = self.assets.texts[tid]
        card = {"text_id": tid, "title": text.raw.get("title") or tid,
                "kind": text.raw.get("kind", "knowledge"), "summary": _brief(text.body, 100)}
        if card["kind"] == "script":
            versions = text.raw.get("script_versions") or []
            card["version_count"] = len(versions)
            if len(versions) == 1:
                location = script_location(self.assets, tid, versions[0])
                card.update({key: location[key] for key in ("version_id", "document_id", "code_path", "abs_path") if key in location})
            elif versions:
                card["versions_query"] = {"text_id": tid, "section": "script_versions"}
        return card

    def role(self, nid):
        if nid in self.assets.pipeline_subgraphs or self.assets.nodes[nid].raw.get("object", {}).get("type") == "temp_pipeline":
            return "pipeline"
        raw = self.assets.nodes[nid].raw
        declared = (raw.get("position") or {}).get("stage")
        if declared in _ROLES:
            return declared
        return "unknown"

    def micro_card(self, nid, *, summary_chars=60):
        raw = self.assets.nodes[nid].raw
        obj = raw.get("object") or {}
        ident = self.identities[nid]
        parts = [ident["name"]]
        if ident["title"] not in {ident["name"], obj.get("name")}:
            parts.append(ident["title"])
        schemas = obj.get("schemas") or []
        if schemas:
            parts.append("Schema:" + "/".join(str(s) for s in schemas))
        if obj.get("time_variants"):
            parts.append(f"{len(obj['time_variants'])} time variants")
        definition = raw.get("business_definition") or raw.get("summary")
        if definition:
            parts.append(_brief(definition, summary_chars))
        upstream = list(dict.fromkeys(self.identities[self.assets.edges[e].raw["from_node_id"]]["name"]
                                     for e in self.incoming[nid]))
        downstream = list(dict.fromkeys(self.identities[self.assets.edges[e].raw["to_node_id"]]["name"]
                                       for e in self.outgoing[nid]))
        for label, names in (("In", upstream), ("Out", downstream)):
            if names:
                parts.append(label + ":" + names[0] + (f" (+{len(names)-1})" if len(names) > 1 else ""))
        return {"node_id": nid, "card": " · ".join(parts)}

    def _domain_members(self, domain_id):
        domains = self.assets.metadata.get("domains") or {}
        if domain_id not in domains:
            raise KeyError(domain_id)
        meta = domains[domain_id] if isinstance(domains[domain_id], dict) else {}
        nodes = set(self.assets.domain_index.get(domain_id) or []) | set(meta.get("node_ids") or [])
        texts = set(meta.get("text_ids") or []) | {tid for tid, text in self.assets.texts.items()
                                                     if domain_id in text.raw.get("domain_ids", [])}
        return meta, sorted(nodes & self.assets.nodes.keys()), sorted(texts & self.assets.texts.keys())

    def get_catalog(self, top_n=5, include_meta=True, *, expected_catalog_fingerprint=None, **unused):
        if type(top_n) is not int or not 0 <= top_n <= 20:
            raise ValueError("top_n must be between 0 and 20")
        if type(include_meta) is not bool:
            raise ValueError("include_meta must be a boolean")
        out = self._start("catalog", expected_catalog_fingerprint)
        assets = self.assets
        out.update(title=assets.metadata.get("title") or assets.catalog_id,
                   format_version=assets.metadata["format_version"],
                   counts={"tables": len(assets.nodes) - len(assets.pipeline_subgraphs),
                           "pipelines": len(assets.pipeline_subgraphs), "edges": len(assets.edges),
                           "texts": len(assets.texts), "domains": len(assets.metadata.get("domains") or {})})
        if include_meta:
            out["meta"] = {key: _semantic(value) for key, value in (assets.metadata.get("meta") or {}).items()
                           if key not in {"physical_alias_index", "logical_aliases"}}
        out["domains"] = []
        for did in sorted(assets.metadata.get("domains") or {}):
            meta, nids, tids = self._domain_members(did)
            anchors = [nid for nid in meta.get("entry_node_ids", []) if nid in nids]
            anchors += [nid for nid in nids if nid not in anchors and self.role(nid) == "result"]
            anchors += [nid for nid in nids if nid not in anchors]
            out["domains"].append({"domain_id": did, "title": meta.get("name") or meta.get("title") or did,
                                   "summary": _brief(meta.get("summary"), 80),
                                   "counts": {"tables": sum(self.role(nid) != "pipeline" for nid in nids),
                                              "pipelines": sum(self.role(nid) == "pipeline" for nid in nids),
                                              "texts": len(tids)},
                                   "anchors": [{"name": self.identities[nid]["name"],
                                                **({"node_id": nid} if self.role(nid) == "pipeline" else {}),
                                                "summary": _brief(assets.nodes[nid].raw.get("business_definition"), 28)}
                                               for nid in anchors[:top_n]]})
        out["global_texts"] = [self._text_card(tid) for tid, text in sorted(assets.texts.items())
                               if not text.raw.get("domain_ids") or
                               any(link.get("target_type") == "global" for link in _rows(text.raw.get("links")))] if include_meta else []
        if include_meta:
            out["navigation"] = {"issues": "views/issues.md", "checks": "checks/report.md"}
        return out

    def get_domain(self, domain_id, role_filter="all", *, section="all", offset=0, limit=100,
                   expected_catalog_fingerprint=None):
        if role_filter not in {"all", *_ROLES}:
            raise ValueError("Unknown role_filter")
        if section not in {"all", "objects", "texts", "entries"}:
            raise ValueError("Unknown Domain section")
        out = self._start("domain", expected_catalog_fingerprint)
        meta, nids, tids = self._domain_members(domain_id)
        out.update(domain_id=domain_id, title=meta.get("name") or meta.get("title") or domain_id,
                   summary=meta.get("summary") or "", basis=meta.get("basis", "unknown"),
                   counts={"objects": len(nids), "texts": len(tids),
                           "roles": {role: sum(self.role(nid) == role for nid in nids) for role in _ROLES}}, pages={})
        query = {"domain_id": domain_id, "role_filter": role_filter}
        if section in {"all", "entries"}:
            entries = [self.identities[nid] for nid in meta.get("entry_node_ids", []) if nid in nids]
            out["entries"], out["pages"]["entries"] = self._page(entries, section="entries", query=query, offset=offset, limit=limit)
        if section in {"all", "objects"}:
            selected = [nid for nid in nids if role_filter == "all" or self.role(nid) == role_filter]
            selected.sort(key=lambda nid: (_ROLES.index(self.role(nid)), self.identities[nid]["name"].casefold(), nid))
            cards, out["pages"]["objects"] = self._page(selected, section="objects", query=query, offset=offset, limit=limit)
            out["objects"] = {role: [self.micro_card(nid, summary_chars=45) for nid in cards if self.role(nid) == role]
                              for role in _ROLES if any(self.role(nid) == role for nid in cards)}
        if section in {"all", "texts"}:
            out["texts"], out["pages"]["texts"] = self._page([self._text_card(tid) for tid in tids], section="texts", query=query, offset=offset, limit=limit)
        return out

    def _linked(self, targets):
        links = {}
        for target in targets:
            for tid, link in self.mounts.get(target, []):
                key = (tid, link.get("target_type"), link.get("target_id"), link.get("role"))
                links[key] = {**self._text_card(tid), **{k: link[k] for k in ("target_type", "target_id", "role") if k in link}}
        return [links[key] for key in sorted(links, key=str)]

    def _provenance(self, raw, query, offset, limit, include_evidence_locators):
        refs, ids, locators = 0, set(), {}
        if isinstance(raw, dict) and raw.get("source_version_id"):
            ids.add(raw["source_version_id"])
        line_ranges = defaultdict(set)
        for ref in _evidence_refs(raw):
            refs += 1
            if ref.get("source_version_id"):
                ids.add(ref["source_version_id"])
                lines = (ref.get("locator") or {}).get("lines")
                if isinstance(lines, list) and lines and all(type(value) is int for value in lines):
                    line_ranges[ref["source_version_id"]].add((min(lines), max(lines)))
            if include_evidence_locators:
                row = _locator(ref)
                locators[json.dumps(row, sort_keys=True, ensure_ascii=False)] = row
        sources = []
        for sid in sorted(ids):
            source = self.assets.source_versions.get(sid)
            source_raw = source.raw if source else {}
            paths = sorted({str(row.get("path") or row.get("rel_path")) for row in self.assets.occurrences.get(sid, [])
                            if row.get("path") or row.get("rel_path")})
            sources.append({"source_version_id": sid, "availability": source_raw.get("availability", "unknown"),
                            **({"paths": paths} if paths else {}),
                            **({"line_ranges": [list(pair) for pair in sorted(line_ranges[sid])[:3]],
                                "line_range_count": len(line_ranges[sid])} if line_ranges[sid] else {}),
                            **({"supersedes": source_raw["supersedes"]} if source_raw.get("supersedes") else {})})
        selected, page = self._page(sources, section="provenance", query=query, offset=offset, limit=limit)
        out = {"reference_count": refs, "source_version_count": len(ids), "sources": selected}
        pages = {"provenance": page}
        if include_evidence_locators:
            out["evidence_locators"], pages["evidence"] = self._page(list(locators.values()), section="evidence", query={**query, "include_evidence_locators": True}, offset=offset, limit=limit)
        return out, pages

    def _edge_card(self, eid, node_id=None):
        raw = self.assets.edges[eid].raw
        out = {"edge_id": eid, "kind": raw["kind"], "summary": raw.get("summary") or "", "basis": _basis(raw)}
        if raw["kind"] == "lineage":
            peers = [raw["from_node_id"], raw["to_node_id"]]
            if node_id:
                peers = [nid for nid in peers if nid != node_id]
        else:
            peers = [nid for nid in raw.get("node_ids", []) if nid != node_id]
        out["nodes"] = [self.identities[nid] for nid in peers if nid in self.identities]
        if raw.get("transformation_id"):
            out["transformation_id"] = raw["transformation_id"]
        if raw.get("join_keys"):
            out["join_keys"] = _semantic(raw["join_keys"])
        scripts = self._linked([("edge", eid), ("transformation", raw.get("transformation_id"))])
        if scripts:
            out["script_ids"] = sorted({row["text_id"] for row in scripts if row["kind"] == "script"})
        return out

    def _node_targets(self, nid):
        return [("node", nid)] + [target for field in _rows(self.assets.nodes[nid].raw.get("fields"))
                                   for target in (("field", f"{nid}.{field.get('field_id')}"),
                                                  ("field", f"{nid}#field.{field.get('field_id')}"))]

    def variant_assertions(self, nid, field_id=None):
        """Expose scoped differences retained by logical migration, never flatten them."""
        if nid not in self._variants:
            raw = self.assets.nodes[nid].raw
            variants = raw.get("object", {}).get("physical_variants") or []
            names = {nid: self.identities[nid]["name"], **{
                row.get("original_node_id"): row.get("fully_qualified_name") or row.get("name")
                for row in variants if isinstance(row, dict) and row.get("original_node_id")}}
            output = []
            def collect(item, scope, fid=None):
                logical = item.get("extensions", {}).get("db_kb", {}).get("logical", {})
                for difference in _rows(logical.get("variant_assertions")):
                    origin = difference.get("origin_id")
                    output.append({"scope": scope, **({"field_id": fid} if fid else {}),
                                   "origin_id": origin, "origin_name": names.get(origin) or origin,
                                   "values": _semantic(difference.get("values") or {})})
                for note in logical.get("identity_notes") or []:
                    output.append({"scope": scope, **({"field_id": fid} if fid else {}),
                                   "kind": "identity_note", "note": _semantic(note)})
                for previous in logical.get("verification_history") or []:
                    output.append({"scope": scope, **({"field_id": fid} if fid else {}),
                                   "kind": "verification_history", "verification": _semantic(previous)})
            collect(raw, "node")
            for field in _rows(raw.get("fields")):
                collect(field, "field", field.get("field_id"))
            self._variants[nid] = output
        rows = self._variants[nid]
        return [row for row in rows if row.get("field_id") == field_id] if field_id is not None else rows

    def get_node(self, target, local_id=None, include_evidence_locators=False, *, section="all", field_id=None, offset=0,
                 limit=100, expected_catalog_fingerprint=None):
        if section not in {"all", "fields", "upstream", "downstream", "associations", "linked_texts", "claims", "variants", "variant_assertions", "provenance", "evidence", "pipeline", "local"}:
            raise ValueError("Unknown Node section")
        out = self._start("node", expected_catalog_fingerprint)
        nid = _resolve_node(self.assets, target)
        raw = self.assets.nodes[nid].raw
        obj = raw.get("object") or {}
        if local_id is not None:
            if nid not in self.assets.pipeline_subgraphs:
                raise ValueError("local_id requires a registered first-class pipeline")
            if local_id not in self.assets.pipeline_subgraphs[nid]["records"]:
                raise KeyError(local_id)
        query = {"target": nid, **({"local_id": local_id} if local_id else {})}
        if field_id is not None:
            from .logical_assets import resolve_field
            _, field_id = resolve_field(self.assets, target, field_id)
            query["field_id"] = field_id
        out.update(identity=self.identities[nid], domain_ids=raw.get("domain_ids") or [],
                   position=_semantic(raw.get("position") or {}), business_definition=raw.get("business_definition") or "",
                   pages={})
        if raw.get("effect_outlook"):
            out["effect_outlook"] = _semantic(raw["effect_outlook"])
        if raw.get("verification"):
            out["verification"] = _semantic(raw["verification"])
        assertions = self.variant_assertions(nid, field_id=field_id)
        if assertions:
            out["variant_summary"] = {
                "assertion_count": len(assertions),
                "field_count": len({row["field_id"] for row in assertions if row.get("field_id")}),
                "note": ("Scoped variant differences exist; the canonical definition is not automatically valid for every physical/time variant."
                         if any(row.get("values") for row in assertions) else "Logical variant identity/verification history is retained with its scope."),
                "details_query": {**query, "section": "variant_assertions", "expected_catalog_fingerprint": self.fingerprint}}
        if section in {"all", "variants", "variant_assertions"}:
            out["variant_assertions"], out["pages"]["variant_assertions"] = self._page(
                assertions, section="variant_assertions", query=query, offset=offset,
                limit=min(limit, 20) if section == "all" else limit)
        if section in {"all", "variants"}:
            out["schemas"] = obj.get("schemas") or ([obj["schema"]] if obj.get("schema") else [])
            for key in ("physical_variants", "time_variants"):
                out[key], out["pages"][key] = self._page(_semantic(obj.get(key) or []), section="variants", query=query, offset=offset, limit=limit)
        if section in {"all", "fields"}:
            fields = []
            for field in _rows(raw.get("fields")):
                if field_id is not None and field.get("field_id") != field_id:
                    continue
                meaning = "；".join(str(field[key]) for key in ("comment", "description", "business_definition", "usage_note", "semantic_gap") if field.get(key))
                field_variants = self.variant_assertions(nid, field.get("field_id"))
                fields.append({"field_id": field.get("field_id"), "name": field.get("name") or field.get("field_id"),
                               "data_type": field.get("data_type") or "unknown", "meaning": meaning, "basis": _basis(field),
                               **({"variant_note": f"{len(field_variants)} scoped variant records; check the applicable physical/time variant",
                                   "variant_query": {"target": nid, "section": "variant_assertions", "field_id": field["field_id"],
                                                     "expected_catalog_fingerprint": self.fingerprint}} if field_variants else {}),
                               **({"constraints": {key: _semantic(field[key]) for key in
                                                    ("nullable", "primary_key", "unique", "default", "timezone", "constraints") if key in field}}
                                  if any(key in field for key in ("nullable", "primary_key", "unique", "default", "timezone", "constraints")) else {}),
                               **({"verification": _semantic(field["verification"])} if field.get("verification") else {})})
            out["fields"], out["pages"]["fields"] = self._page(fields, section="fields", query=query, offset=offset, limit=limit)
        for key, index in (("upstream", self.incoming), ("downstream", self.outgoing), ("associations", self.associations)):
            if section in {"all", key}:
                out[key], out["pages"][key] = self._page([self._edge_card(eid, nid) for eid in index[nid]], section=key, query=query, offset=offset, limit=min(limit, 20) if section == "all" else limit)
        if section in {"all", "linked_texts", "claims"}:
            linked = self._linked(self._node_targets(nid))
            if section in {"all", "linked_texts"}:
                out["linked_texts"], out["pages"]["linked_texts"] = self._page(linked, section="linked_texts", query=query, offset=offset, limit=min(limit, 20) if section == "all" else limit)
            if section in {"all", "claims"}:
                claims = [{"text_id": tid, **_semantic(claim)}
                          for tid in sorted({row["text_id"] for row in linked})
                          for claim in _rows(self.assets.texts[tid].raw.get("claims"))]
                out["claims"], out["pages"]["claims"] = self._page(claims, section="claims", query=query, offset=offset, limit=min(limit, 20) if section == "all" else limit)
        if section in {"all", "provenance", "evidence"}:
            evidence_raw = self.assets.pipeline_subgraphs[nid]["records"][local_id] if local_id is not None else raw
            out["provenance"], pages = self._provenance(evidence_raw, query, offset, min(limit, 20), include_evidence_locators or section == "evidence")
            out["pages"].update(pages)
        if nid in self.assets.pipeline_subgraphs and (section in {"all", "pipeline", "local"} or local_id is not None and section == "fields"):
            out["pipeline"] = self.pipeline_projection(nid, local_id=local_id, offset=offset,
                                                        limit=min(limit, 20) if section == "all" and local_id is None else limit)
            out["pages"]["pipeline"] = out["pipeline"].pop("page")
        return out

    def get_edge(self, edge_id=None, from_node=None, to_node=None, include_evidence_locators=False, *,
                 section="all", offset=0, limit=100, expected_catalog_fingerprint=None):
        if section not in {"all", "edges", "field_mappings", "linked_texts", "provenance", "evidence"}:
            raise ValueError("Unknown Edge section")
        out = self._start("edge", expected_catalog_fingerprint)
        if edge_id and (from_node or to_node):
            raise ValueError("Use edge_id or the endpoint pair, not both")
        if edge_id:
            ids = [_resolve_asset(self.assets, "edge", edge_id)]
        else:
            if not from_node or not to_node:
                raise ValueError("edge_id or both from_node and to_node are required")
            source, target = _resolve_node(self.assets, from_node), _resolve_node(self.assets, to_node)
            ids = [eid for eid, edge in sorted(self.assets.edges.items()) if
                   (edge.raw.get("kind") == "lineage" and edge.raw.get("from_node_id") == source and edge.raw.get("to_node_id") == target)
                   or (source != target and edge.raw.get("kind") == "association" and {source, target} <= edge.endpoints)]
        if len(ids) != 1:
            selected, page = self._page(ids, section="edges", query={"from_node": from_node, "to_node": to_node}, offset=offset, limit=limit)
            out.update(edges=[self._edge_card(eid) for eid in selected], pages={"edges": page})
            return out
        eid = ids[0]
        raw = self.assets.edges[eid].raw
        out.update(self._edge_card(eid), pages={})
        query = {"edge_id": eid}
        for key in ("join_keys", "join_logic", "cardinality", "effect_outlook", "verification", "lineage_level", "boundary_refs"):
            if key in raw:
                out[key] = _semantic(raw[key])
        if section in {"all", "field_mappings"}:
            out["field_mappings"], out["pages"]["field_mappings"] = self._page(_semantic(raw.get("field_mappings") or []), section="field_mappings", query=query, offset=offset, limit=limit)
        if section in {"all", "linked_texts"}:
            out["linked_texts"], out["pages"]["linked_texts"] = self._page(self._linked([("edge", eid), ("transformation", raw.get("transformation_id"))]), section="linked_texts", query=query, offset=offset, limit=limit)
        if section in {"all", "provenance", "evidence"}:
            out["provenance"], pages = self._provenance(raw, query, offset, min(limit, 20), include_evidence_locators or section == "evidence")
            out["pages"].update(pages)
        return out

    def get_text(self, text_id, include_raw_preview=False, *, section="all", offset=0, limit=100,
                 body_offset=0, body_limit=8000, expected_catalog_fingerprint=None):
        if section not in {"all", "body", "claims", "links", "script_versions", "provenance", "evidence"}:
            raise ValueError("Unknown Text section")
        if type(body_offset) is not int or body_offset < 0 or type(body_limit) is not int or not 1 <= body_limit <= 50000:
            raise ValueError("Body window requires body_offset >= 0 and 1 <= body_limit <= 50000")
        if type(include_raw_preview) is not bool:
            raise ValueError("include_raw_preview must be a boolean")
        out = self._start("text", expected_catalog_fingerprint)
        tid = _resolve_asset(self.assets, "text", text_id)
        text = self.assets.texts[tid]
        raw = text.raw
        out.update(text_id=tid, title=raw.get("title") or tid, kind=raw.get("kind", "knowledge"),
                   domain_ids=raw.get("domain_ids") or [], basis=_basis(raw), status=raw.get("status") or "", pages={})
        location = text_location(self.assets, tid)
        if location:
            out["text_abs_path"] = location
        query = {"text_id": tid}
        if raw.get("verification"):
            out["verification"] = _semantic(raw["verification"])
        if section in {"all", "body"}:
            body = text.body[body_offset:body_offset + body_limit]
            end = body_offset + len(body)
            out["body"] = body
            out["pages"]["body"] = {"total": len(text.body), "offset": body_offset, "limit": body_limit,
                                       "returned": len(body), "partial": body_offset > 0 or end < len(text.body),
                                       "next_query": {**query, "section": "body", "body_offset": end, "body_limit": body_limit,
                                                      "expected_catalog_fingerprint": self.fingerprint} if end < len(text.body) else None}
        for key in ("claims", "links", "script_versions"):
            if section in {"all", key}:
                out[key], out["pages"][key] = self._page(_semantic(raw.get(key) or []), section=key, query=query, offset=offset, limit=limit)
                if key == "script_versions":
                    out[key] = [script_location(self.assets, tid, version) for version in out[key]]
        if include_raw_preview:
            if raw.get("kind") != "script":
                raise ValueError("Raw code preview is available only for script assets")
            out["raw_previews"] = []
            for version in _rows(raw.get("script_versions"))[:3]:
                code_path = version.get("code_path")
                if not isinstance(code_path, str):
                    continue
                root = self.assets.root.resolve()
                path = (root / code_path).resolve()
                if not path.is_relative_to(root / "scripts") or not path.is_file():
                    continue
                from .probes import decode_bytes_auto
                with path.open("rb") as handle:
                    preview_bytes = handle.read(20000)
                code, _ = decode_bytes_auto(preview_bytes)
                lines = code.splitlines()
                preview = "\n".join(lines[:20])[:4000]
                out["raw_previews"].append({"version_id": version.get("version_id"), "code_path": code_path,
                                            "content_sha256": version.get("content_sha256"), "start_line": 1,
                                            "line_count": len(preview.splitlines()), "code": preview,
                                            "partial": path.stat().st_size > len(preview_bytes) or len(lines) > 20 or len("\n".join(lines[:20])) > 4000})
        if section in {"all", "provenance", "evidence"}:
            out["provenance"], pages = self._provenance(raw, query, offset, min(limit, 20), section == "evidence")
            out["pages"].update(pages)
        return out

    def pipeline_projection(self, node_id, *, local_id=None, offset=0, limit=100):
        graph = self.assets.pipeline_subgraphs[node_id]
        records = graph["records"]
        indegree = {lid: 0 for lid in records}
        outgoing = defaultdict(set)
        for rel in graph.get("relations", []):
            source, target = rel["from_local_id"], rel["to_local_id"]
            if source in records and target in records and target not in outgoing[source]:
                outgoing[source].add(target)
                indegree[target] += 1
        def order(lid):
            row = records[lid]
            return (str(row.get("source_version_id") or ""), tuple(row.get("source_offsets") or []), lid)
        ready = sorted((lid for lid, degree in indegree.items() if degree == 0), key=order)
        ordered = []
        while ready:
            lid = ready.pop(0)
            ordered.append(lid)
            for child in sorted(outgoing[lid], key=order):
                indegree[child] -= 1
                if indegree[child] == 0:
                    ready.append(child)
                    ready.sort(key=order)
        cyclic = sorted(set(records) - set(ordered), key=order)
        ordered.extend(cyclic)
        if local_id is not None:
            if local_id not in records:
                raise KeyError(local_id)
            ordered = [local_id]
        selected, page = self._page(ordered, section="pipeline", query={"target": node_id, **({"local_id": local_id} if local_id else {})}, offset=0 if local_id else offset, limit=1 if local_id else limit)
        projected = []
        for lid in selected:
            record = records[lid]
            semantic = record.get("semantic") or {}
            row = {key: deepcopy(record[key]) for key in ("local_id", "kind", "source_version_id", "physical_name", "physical_target", "op_type", "read_local_ids", "write_local_id", "rel_paths", "semantic_requirement") if key in record}
            row.update(summary=semantic.get("summary") or "", basis=_basis(semantic), cyclic=lid in cyclic)
            if local_id is not None:
                row["fields"], field_page = self._page(_semantic(record.get("fields") or []), section="pipeline", query={"target": node_id, "local_id": lid}, offset=offset, limit=limit)
                row["semantic"] = {key: _semantic(value) for key, value in semantic.items() if key not in _NO_PROSE and not isinstance(value, list)}
                row["detail_pages"] = {"fields": field_page}
                for key, value in semantic.items():
                    if isinstance(value, list) and key != "evidence":
                        row["semantic"][key], row["detail_pages"][key] = self._page(_semantic(value), section="pipeline", query={"target": node_id, "local_id": lid}, offset=offset, limit=limit)
            else:
                row["detail_counts"] = {"fields": len(record.get("fields") or []), **{key: len(value) for key, value in semantic.items() if isinstance(value, list) and key != "evidence"}}
                row["detail_query"] = {"target": node_id, "local_id": lid, "expected_catalog_fingerprint": self.fingerprint}
            projected.append(row)
        boundaries = {direction: [] for direction in ("input", "output")}
        seen = set()
        for boundary in graph.get("boundaries", []):
            nid, direction = boundary.get("external_node_id"), boundary.get("direction")
            if nid in self.identities and direction in boundaries and (nid, direction) not in seen:
                seen.add((nid, direction))
                boundaries[direction].append(self.identities[nid])
        script_ids = sorted({tid for record in records.values() for tid in record.get("text_ids", []) if tid in self.assets.texts})
        return {"pipeline_node_id": node_id, "structure_fingerprint": graph.get("structure_fingerprint"),
                "boundaries": boundaries, "scripts": [self._text_card(tid) for tid in script_ids],
                "topology_status": "cycle_detected" if cyclic else "ordered_dependencies",
                "ordering_note": "Dependency order; disconnected versions do not establish an execution schedule.",
                "records": projected, "page": page,
                "diagnostics": _semantic(graph.get("diagnostics") or [])}


def micro_card(assets, node_id, **kwargs):
    return Projection(assets).micro_card(node_id, **kwargs)


def get_catalog(assets, *args, **kwargs):
    return Projection(assets).get_catalog(*args, **kwargs)


def get_domain(assets, *args, **kwargs):
    return Projection(assets).get_domain(*args, **kwargs)


def get_node(assets, *args, **kwargs):
    return Projection(assets).get_node(*args, **kwargs)


def get_edge(assets, *args, **kwargs):
    return Projection(assets).get_edge(*args, **kwargs)


def get_text(assets, *args, **kwargs):
    return Projection(assets).get_text(*args, **kwargs)
