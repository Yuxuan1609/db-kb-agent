"""Read-only, reproducible delivery measurements; never judges knowledge by size alone."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import zipfile

import yaml

from .asset_loader import load_knowledge_assets
from .processing_contracts import canonical_hash


AUDIT_VERSION = "delivery-audit/1"
REVIEW_CHARACTERS = 50_000


def encoded_metrics(value: Any) -> dict[str, int]:
    """Match tools._json_out exactly, including indentation and non-ASCII characters."""
    text = json.dumps(value, ensure_ascii=False, indent=2)
    return {"characters": len(text), "utf8_bytes": len(text.encode("utf-8"))}


def distribution(values) -> dict[str, Any]:
    values = sorted(values)
    size = len(values)
    return {
        "count": size,
        "total": sum(values),
        "p50": values[max(0, math.ceil(size * .5) - 1)] if size else None,
        "p95": values[max(0, math.ceil(size * .95) - 1)] if size else None,
        "max": values[-1] if size else None,
        "over_50000_count": sum(value > REVIEW_CHARACTERS for value in values),
        "over_50000_fraction": sum(value > REVIEW_CHARACTERS for value in values) / size if size else None,
    }


def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _contained(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Missing file or path outside catalog: {relative}")
    return path


def file_manifest(root: Path) -> list[dict[str, Any]]:
    records = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Audit refuses file links outside its input: {path}")
        records.append({"path": path.relative_to(root).as_posix(),
                        "bytes": path.stat().st_size, "sha256": _file_hash(path)})
    return records


def _file_group(relative: str) -> str:
    if relative.startswith("sources/processing/files/"):
        return "registered_source_snapshots"
    if relative.startswith("sources/processing/units/"):
        return "parsed_units"
    if relative.startswith("sources/processing/"):
        return "processing_workbench"
    if relative.startswith("sources/"):
        return "source_manifests_and_other_snapshots"
    if relative.startswith("scripts/"):
        return "native_scripts"
    if relative.startswith("graph/") or relative.startswith("texts/") or relative in {"catalog.yaml", "kb.yaml"}:
        return "authoritative_knowledge"
    if relative.startswith(("views/", "checks/")) or relative == "INDEX.md":
        return "derived_reading"
    return "audit_and_other_delivery_files"


def evidence_metrics(value: Any) -> dict[str, int]:
    counts = Counter()
    def visit(item):
        if isinstance(item, dict):
            for key, child in item.items():
                if key == "evidence" and isinstance(child, list):
                    counts["lists"] += 1
                    counts["records"] += len(child)
                    counts["serialized_characters"] += encoded_metrics(child)["characters"]
                    counts["exact_duplicates_within_scope"] += len(child) - len({canonical_hash(row) for row in child})
                if key == "anchor_kind":
                    counts["anchor_count"] += 1
                if key == "source_version_id":
                    counts["source_version_references"] += 1
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
    visit(value)
    return dict(counts)


def _text_file_sizes(path: Path) -> dict[str, int]:
    text = path.read_bytes().decode("utf-8-sig")
    front = re.match(r"\A---[^\S\r\n]*\r?\n(.*?)\r?\n---[^\S\r\n]*(?:\r?\n|\Z)", text, re.S)
    return {"file_characters": len(text), "frontmatter_characters": len(front[1]) if front else 0,
            "body_characters": len(text[front.end():]) if front else len(text)}


def size_report(assets, files: list[dict[str, Any]]) -> dict[str, Any]:
    groups = defaultdict(list)
    for row in files:
        groups[_file_group(row["path"])].append(row)
    text_paths = {}
    for path in sorted((assets.root / "texts").glob("*.md")):
        content = path.read_bytes().decode("utf-8-sig")
        front = re.match(r"\A---[^\S\r\n]*\r?\n(.*?)\r?\n---[^\S\r\n]*(?:\r?\n|\Z)", content, re.S)
        if front:
            metadata = yaml.load(front[1], Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
            if isinstance(metadata, dict) and metadata.get("text_id"):
                text_paths[metadata["text_id"]] = path
    assets_rows, pages = [], []
    for row in groups.get("derived_reading", []):
        if row["path"].endswith(".md"):
            content = _contained(assets.root, row["path"]).read_bytes().decode("utf-8-sig")
            lines = content.splitlines()
            pages.append({"path": row["path"], "characters": len(content), "lines": len(lines),
                          "legacy_business_definition_line": next((i for i, line in enumerate(lines, 1) if line.startswith("business_definition:")), None)})
    for kind, records in (("node", assets.nodes), ("edge", assets.edges), ("text", assets.texts)):
        for asset_id, record in sorted(records.items()):
            row = {"kind": kind, "id": asset_id, "raw": encoded_metrics(record.raw),
                   "evidence": evidence_metrics(record.raw)}
            if kind == "text":
                path = text_paths.get(asset_id)
                row.update(_text_file_sizes(path) if path is not None else {})
                row["path"] = path.relative_to(assets.root).as_posix() if path else None
                row["loaded_body_characters"] = len(record.body)
                row["claims_count"] = len(record.raw.get("claims", []))
            elif kind == "node":
                row["field_count"] = len(record.raw.get("fields", []))
            assets_rows.append(row)
    return {
        "catalog_bytes": sum(row["bytes"] for row in files), "file_count": len(files),
        "groups": {name: {"files": len(rows), "bytes": sum(row["bytes"] for row in rows),
                          "file_bytes": distribution(row["bytes"] for row in rows),
                          "top_files": sorted(rows, key=lambda row: (-row["bytes"], row["path"]))[:10]}
                   for name, rows in sorted(groups.items())},
        "top_files": sorted(files, key=lambda row: (-row["bytes"], row["path"]))[:25],
        "asset_rows": assets_rows,
        "reading_pages": pages,
        "reading_page_characters": distribution(row["characters"] for row in pages),
        "asset_raw_characters": distribution(row["raw"]["characters"] for row in assets_rows),
        "classification_note": "File groups are non-overlapping; evidence/locator measurements are diagnostic, not additive storage totals.",
    }


def source_report(assets, *, source_root: Path | None = None,
                  source_package: Path | None = None, include_processing_index: bool = False) -> dict[str, Any]:
    """Sources are registered content, never the size of the sources/ workbench."""
    registered, missing, mismatched = [], [], []
    seen = set()
    for sid, record in sorted(assets.source_versions.items()):
        raw = record.raw
        relative = raw.get("snapshot_path")
        if not relative:
            missing.append({"source_version_id": sid, "reason": "no_registered_snapshot",
                            "availability": raw.get("availability")})
            continue
        try:
            path = _contained(assets.root, relative)
        except ValueError as exc:
            missing.append({"source_version_id": sid, "path": relative, "reason": str(exc)})
            continue
        digest = _file_hash(path)
        if raw.get("sha256") and digest != raw["sha256"]:
            mismatched.append({"source_version_id": sid, "path": relative})
        row = {"source_version_id": sid, "path": relative, "sha256": digest, "bytes": path.stat().st_size}
        registered.append(row)
        seen.add(digest)
    unique_registered = {row["sha256"]: row["bytes"] for row in registered}
    result = {"registered_version_count": len(assets.source_versions), "registered_snapshots": registered,
              "registered_snapshot_unique_bytes": sum(unique_registered.values()),
              "registered_snapshot_unique_count": len(unique_registered),
              "missing_registered_snapshots": missing, "hash_mismatches": mismatched,
              "original_material_denominator": {"status": "indeterminate", "reason": "Original material root/package not supplied; saved snapshots do not prove the complete original package."},
              "readable_source": {"status": "indeterminate", "reason": "Processing index not requested; unit-file bytes are not an original-material denominator."}}
    if source_root is not None:
        source_root = source_root.resolve()
        if source_root.is_relative_to(assets.root) or assets.root.is_relative_to(source_root):
            raise ValueError("source_root must be an independently supplied original-material directory, not a Catalog/workbench directory or a parent containing the Catalog")
        if not source_root.is_dir():
            raise ValueError(f"Source root does not exist: {source_root}")
        original_files = file_manifest(source_root)
        unique = {row["sha256"]: row["bytes"] for row in original_files}
        result["original_material_denominator"] = {
            "status": "measured_declared_source_root", "root": str(source_root),
            "expanded_bytes": sum(row["bytes"] for row in original_files),
            "unique_bytes": sum(unique.values()), "file_count": len(original_files),
            "unique_file_count": len(unique), "files": original_files,
            "registered_hashes_missing_from_declared_root": sorted(seen - unique.keys()),
            "note": "Declared source-root scope is recorded; this is not a claim of business knowledge coverage.",
        }
    if source_package is not None:
        source_package = source_package.resolve()
        if not source_package.is_file():
            raise ValueError(f"Original material package does not exist: {source_package}")
        package = {"path": str(source_package), "bytes": source_package.stat().st_size,
                   "sha256": _file_hash(source_package)}
        if source_package.suffix.casefold() == ".zip":
            with zipfile.ZipFile(source_package) as archive:
                entries = []
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    with archive.open(info) as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    entries.append({"path": info.filename, "bytes": info.file_size, "sha256": digest})
            unique = {row["sha256"]: row["bytes"] for row in entries}
            package.update(expanded_bytes=sum(row["bytes"] for row in entries),
                           unique_bytes=sum(unique.values()), file_count=len(entries),
                           unique_file_count=len(unique), files=entries)
            if source_root is None:
                result["original_material_denominator"] = {
                    "status": "measured_declared_zip_package", **package,
                    "registered_hashes_missing_from_declared_package": sorted(seen - unique.keys()),
                }
        result["original_package"] = package
    if include_processing_index:
        result["readable_source"] = _readable_units(assets)
    return result


def _union_size(ranges):
    total, end = 0, -1
    for first, last in sorted(ranges):
        if first >= end:
            total += last - first
        elif last > end:
            total += last - end
        end = max(end, last)
    return total


def _readable_units(assets) -> dict[str, Any]:
    index_path = assets.root / "sources/processing/index.json"
    if not index_path.is_file():
        return {"status": "indeterminate", "reason": "No frozen processing index; no parser is rerun by the audit."}
    with index_path.open("r", encoding="utf-8-sig") as stream:
        index = json.load(stream)
    units = index.get("units", [])
    groups, errors = defaultdict(list), []
    for unit in units:
        groups[unit["source_version_id"]].append(unit)
    unit_chars, source_ranges, anchors, exact_keys = 0, defaultdict(list), set(), set()
    unpositioned, overlapping_anchors, verified_units = [], 0, 0
    for sid, rows in sorted(groups.items()):
        source_text = None
        source = assets.source_versions.get(sid)
        if source and source.raw.get("snapshot_path") and source.raw.get("encoding"):
            try:
                source_text = _contained(assets.root, source.raw["snapshot_path"]).read_bytes().decode(source.raw["encoding"])
                source_text = "\n".join(source_text.splitlines())
            except (ValueError, LookupError, UnicodeError) as exc:
                errors.append({"source_version_id": sid, "reason": str(exc)})
        line_offsets = [0]
        if source_text is not None:
            for line in source_text.splitlines(keepends=True):
                line_offsets.append(line_offsets[-1] + len(line))
        for unit in rows:
            try:
                text = _contained(assets.root, unit["text_path"]).read_bytes().decode("utf-8-sig")
                if unit.get("text_sha256") and hashlib.sha256(text.encode("utf-8")).hexdigest() != unit["text_sha256"]:
                    raise ValueError("Frozen unit content hash mismatch")
            except (ValueError, UnicodeError) as exc:
                errors.append({"unit_id": unit.get("unit_id"), "reason": str(exc)})
                continue
            locator = unit.get("locator") or {}
            key = (sid, canonical_hash(locator), unit.get("text_sha256") or hashlib.sha256(text.encode()).hexdigest())
            if key in exact_keys:
                continue
            exact_keys.add(key)
            unit_chars += len(text)
            verified_units += 1
            lines = locator.get("lines")
            if source_text is not None and isinstance(lines, list) and len(lines) == 2:
                first, last = lines
                if not (1 <= first <= last < len(line_offsets)):
                    errors.append({"unit_id": unit.get("unit_id"), "reason": "Source line range out of bounds"})
                    continue
                columns = locator.get("columns")
                start = line_offsets[first - 1] + (columns[0] if columns else 0)
                stop = line_offsets[last - 1] + columns[1] if columns else line_offsets[last] - (1 if source_text[line_offsets[last] - 1:line_offsets[last]] == "\n" else 0)
                if not 0 <= start <= stop <= len(source_text):
                    errors.append({"unit_id": unit.get("unit_id"), "reason": "Source column range out of bounds"})
                    continue
                source_ranges[sid].append((start, stop))
            elif isinstance(locator.get("anchors"), list) and locator["anchors"]:
                unit_anchors = {(sid, canonical_hash(anchor)) for anchor in locator["anchors"]}
                if anchors & unit_anchors:
                    overlapping_anchors += 1
                anchors.update(unit_anchors)
                unpositioned.append({"unit_id": unit.get("unit_id"), "characters": len(text), "position_kind": "parser_anchors"})
            else:
                unpositioned.append({"unit_id": unit.get("unit_id"), "characters": len(text), "position_kind": "no_comparable_global_character_range"})
    comparable = not errors and not unpositioned
    return {"status": "verified_version_range_union" if comparable else "partial_not_a_global_character_denominator",
            "registered_unit_count": len(units), "verified_unique_unit_count": verified_units,
            "deduplicated_unit_characters": unit_chars,
            "positioned_version_range_union_characters": sum(_union_size(rows) for rows in source_ranges.values()),
            "positioned_source_count": len(source_ranges), "anchored_or_unpositioned_units": unpositioned,
            "overlapping_anchor_units": overlapping_anchors, "errors": errors,
            "C_source": sum(_union_size(rows) for rows in source_ranges.values()) if comparable else None,
            "note": "Frozen parser units are counted separately from original binary bytes; unpositioned/anchored documents are not claimed as a precise global character-range union."}


def merge_candidates(assets, alignment=None) -> dict[str, Any]:
    from .schema_alignment import resolve_alignment
    config = resolve_alignment(alignment)
    grouped = defaultdict(list)
    for nid, node in sorted(assets.nodes.items()):
        obj = node.raw.get("object") or {}
        if obj.get("type") == "temp_pipeline":
            continue
        fqn = obj.get("fully_qualified_name") or ".".join(str(obj.get(k) or "") for k in ("schema", "name")).strip(".")
        if not fqn:
            continue
        schema, _, name = fqn.casefold().rpartition(".")
        fields = {str(field.get("name") or field.get("field_id")).casefold(): str(field.get("data_type") or "").casefold()
                  for field in node.raw.get("fields", [])}
        grouped[name].append({"node_id": nid, "fqn": fqn, "schema": schema, "fields": fields})
    rows = []
    for name, members in sorted(grouped.items()):
        if len(members) < 2:
            continue
        schemas = {member["schema"] for member in members}
        matching = [group for group in config["groups"] if schemas <= set(group["schemas"])]
        conflicts = []
        definitions = defaultdict(set)
        for member in members:
            for field, dtype in member["fields"].items():
                if dtype:
                    definitions[field].add(dtype)
        for field, dtypes in sorted(definitions.items()):
            if len(dtypes) > 1:
                conflicts.append({"field": field, "observed_types": sorted(dtypes)})
        rows.append({"short_name": name,
                     "members": [{key: value for key, value in member.items() if key != "fields"} for member in members],
                     "configuration_covered": bool(matching),
                     "configured_relationships": [group["relationship"] for group in matching],
                     "field_counts": {member["node_id"]: len(member["fields"]) for member in members},
                     "all_nonempty_field_name_sets_equal": len({tuple(sorted(member["fields"])) for member in members if member["fields"]}) <= 1,
                     "field_type_conflicts": conflicts,
                     "status": "candidate_requires_scope_version_and_lock_review" if matching else "unconfirmed_not_applied"})
    return {"alignment": config, "candidate_group_count": len(rows),
            "candidate_node_count": sum(len(row["members"]) for row in rows),
            "configuration_covered_groups": sum(row["configuration_covered"] for row in rows),
            "all_candidate_arithmetic_reduction": sum(len(row["members"]) - 1 for row in rows),
            "configuration_only_arithmetic_reduction": sum(len(row["members"]) - 1 for row in rows if row["configuration_covered"]),
            "groups": rows, "applied": False,
            "note": "Same names/configuration are candidate evidence only; arithmetic reduction is not an approved merge or a target count."}


def query_report(assets, *, full: bool = False, search_queries=(), measure_new_tools=False,
                 reuse_projection_snapshot=False) -> dict[str, Any]:
    """Measure read results using the actual legacy handler serializer, never retain bulky bodies."""
    from .tools import _json_out
    rows = []
    def measure(mode, identity, callback, *, cohort="legacy_compatibility", params=None, compact=False):
        start = time.perf_counter()
        row = {"mode": mode, "id": identity, "cohort": cohort, "parameters": params or {}}
        try:
            result = callback()
            text = json.dumps(result, ensure_ascii=False, separators=(",", ":")) if compact else _json_out(result)
            row.update(characters=len(text), utf8_bytes=len(text.encode("utf-8")),
                       serializer="compact_handler" if compact else "legacy_indent_2",
                       over_50000=len(text) > REVIEW_CHARACTERS,
                       components={str(key): encoded_metrics(value) for key, value in result.items()} if isinstance(result, dict) else {},
                       status="measured")
        except Exception as exc:
            row.update(status="error", error_type=type(exc).__name__, error=str(exc))
        row["elapsed_seconds"] = round(time.perf_counter() - start, 6)
        rows.append(row)
    measure("overview", assets.catalog_id, assets.overview)
    measure("topology", assets.catalog_id, assets.topology)
    for did in sorted(assets.metadata.get("domains", {})):
        measure("domain", did, lambda did=did: assets.domain_view(did))
    for mode, records, read in (("node", assets.nodes, assets.node_detail),
                                ("edge", assets.edges, assets.edge_detail),
                                ("text", assets.texts, assets.text_detail)):
        selected = sorted(records) if full else sorted(records)[:3]
        for identity in selected:
            measure(mode, identity, lambda identity=identity, read=read: read(identity))
    queries = list(dict.fromkeys(search_queries))
    if not queries:
        queries = [node.raw.get("object", {}).get("name") for _, node in sorted(assets.nodes.items())[:3]]
    for query in (query for query in queries if query):
        measure("search", query, lambda query=query: assets.search(query), params={"query": query})
    for pid, graph in sorted(assets.pipeline_subgraphs.items()):
        measure("pipeline", pid, lambda pid=pid: assets.pipeline_detail(pid), cohort="explicit_detail", params={"node_id": pid})
        if full:
            for lid in sorted(graph["records"]):
                measure("pipeline_local", f"{pid}:{lid}", lambda pid=pid, lid=lid: assets.pipeline_detail(pid, local_id=lid),
                        cohort="explicit_detail", params={"node_id": pid, "local_id": lid})
        inputs = sorted({row["external_node_id"] for row in graph.get("boundaries", []) if row["direction"] == "input"})
        outputs = sorted({row["external_node_id"] for row in graph.get("boundaries", []) if row["direction"] == "output"})
        if inputs and outputs:
            source, target = inputs[0], outputs[0]
            measure("trace", f"{pid}:{source}->{target}", lambda source=source, target=target, pid=pid: assets.trace_lineage(source, target, pipeline_node_id=pid),
                    cohort="explicit_detail", params={"pipeline_node_id": pid, "source_node_id": source, "target_node_id": target})
    for sid in sorted(assets.source_versions)[:(len(assets.source_versions) if full else 3)]:
        measure("source_impacts", sid, lambda sid=sid: assets.source_impacts(sid))
    navigation_chains, snapshot_checks = [], []
    if measure_new_tools:
        from core.tools.contracts import validate_arguments
        from .asset_projection import Projection
        from .asset_tools import invoke_read, READ_TOOL_SPECS
        projection = Projection(assets) if reuse_projection_snapshot else None
        cached_methods = {f"db_kb_get_{kind}": getattr(projection, f"get_{kind}")
                          for kind in ("catalog", "domain", "node", "edge", "text")} if projection else {}
        checked = set()
        def execute_new(tool, arguments):
            if tool not in cached_methods:
                return invoke_read(tool, assets, arguments)
            validate_arguments(READ_TOOL_SPECS[tool], arguments)
            result = cached_methods[tool](**arguments)
            variant = "pipeline" if tool == "db_kb_get_node" and arguments.get("target") in assets.pipeline_subgraphs else "first"
            marker = tool, variant
            if marker not in checked:
                ordinary = invoke_read(tool, assets, arguments)
                cached_text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                ordinary_text = json.dumps(ordinary, ensure_ascii=False, separators=(",", ":"))
                same = cached_text == ordinary_text
                snapshot_checks.append({"tool": tool, "variant": variant, "arguments": arguments,
                                         "same_final_compact_response": same,
                                         "characters": len(cached_text),
                                         "response_sha256": hashlib.sha256(cached_text.encode("utf-8")).hexdigest()})
                if not same:
                    raise ValueError("Frozen Projection reuse differs from the actual read handler contract")
                checked.add(marker)
            return result
        def new(tool, identity, arguments, cohort="new_default"):
            measure(tool, identity, lambda: execute_new(tool, arguments), cohort=cohort,
                    params=arguments, compact=True)
        new("db_kb_get_catalog", assets.catalog_id, {})
        for did in sorted(assets.metadata.get("domains", {})):
            new("db_kb_get_domain", did, {"domain_id": did})
        for tool, records, argument in (("db_kb_get_node", assets.nodes, "target"),
                                       ("db_kb_get_edge", assets.edges, "edge_id"),
                                       ("db_kb_get_text", assets.texts, "text_id")):
            for identity in sorted(records) if full else sorted(records)[:3]:
                new(tool, identity, {argument: identity})
        for query in (query for query in queries if query):
            new("db_kb_search", query, {"query": query})
        for nid in sorted(assets.nodes) if full else sorted(assets.nodes)[:3]:
            new("db_kb_get_lineage_context", nid, {"targets": [nid]})
        for tid, text in sorted(assets.texts.items()):
            if text.raw.get("kind") != "script":
                continue
            new("db_kb_inspect_script", tid, {"scripts": [tid]})
            if full:
                for version in text.raw.get("script_versions", []):
                    args = {"scripts": [version["version_id"]]}
                    new("db_kb_inspect_script", f"{tid}:{version['version_id']}", args, "explicit_detail")
        for pid, graph in sorted(assets.pipeline_subgraphs.items()):
            inputs = sorted({row["external_node_id"] for row in graph.get("boundaries", []) if row["direction"] == "input"})
            outputs = sorted({row["external_node_id"] for row in graph.get("boundaries", []) if row["direction"] == "output"})
            if inputs and outputs:
                args = {"targets": [inputs[0]], "to_target": outputs[0], "mode": "exact_trace", "pipeline_id": pid}
                new("db_kb_get_lineage_context", f"{pid}:{inputs[0]}->{outputs[0]}", args, "explicit_detail")
        # These are deterministic navigation workloads, distinct from semantic QA.
        for did, domain in sorted(assets.metadata.get("domains", {}).items()):
            if not isinstance(domain, dict):
                continue
            members = sorted(set(domain.get("entry_node_ids") or domain.get("node_ids") or assets.domain_index.get(did, [])) & assets.nodes.keys())
            if not members:
                continue
            nid = members[0]
            calls = [("db_kb_get_catalog", {}), ("db_kb_get_domain", {"domain_id": did}),
                     ("db_kb_get_node", {"target": nid})]
            chain = {"label": f"catalog_domain_node:{did}:{nid}", "steps": []}
            for tool, args in calls:
                try:
                    result = execute_new(tool, args)
                    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                    chain["steps"].append({"tool": tool, "arguments": args, "characters": len(encoded),
                                           "utf8_bytes": len(encoded.encode("utf-8")), "status": "measured"})
                except Exception as exc:
                    chain["steps"].append({"tool": tool, "arguments": args, "status": "error", "error": str(exc)})
            chain["call_count"] = len(chain["steps"])
            chain["total_characters"] = sum(step.get("characters", 0) for step in chain["steps"])
            chain["errors"] = sum(step["status"] == "error" for step in chain["steps"])
            navigation_chains.append(chain)
    summaries = {}
    for cohort in ("new_default", "explicit_detail", "legacy_compatibility"):
        group = [row for row in rows if row["cohort"] == cohort]
        summaries[cohort] = {"characters": distribution(row["characters"] for row in group if row["status"] == "measured"),
                             "errors": sum(row["status"] == "error" for row in group),
                             "availability": "not_measured" if cohort == "new_default" and not group else "measured"}
    return {"mode": "full" if full else "quick", "serializer": "Legacy: tools._json_out indent=2; new tools: asset_tools.handle compact JSON. Both ensure_ascii=False.",
            "call_scope": "Equivalent KnowledgeAssets read operations used by legacy handler; no global workspace switch or write tool is called.",
            "rows": rows, "cohorts": summaries,
            "mode_distributions": {mode: distribution(row["characters"] for row in rows if row["mode"] == mode and row["status"] == "measured") for mode in sorted({row["mode"] for row in rows})},
            "coverage": {mode: {"measured": sum(row["mode"] == mode and row["status"] == "measured" for row in rows), "attempted": sum(row["mode"] == mode for row in rows), "total_assets": len(records), "complete": sum(row["mode"] == mode and row["status"] == "measured" for row in rows) == len(records)} for mode, records in (("node", assets.nodes), ("edge", assets.edges), ("text", assets.texts))},
            "new_read_coverage": {mode: {"measured": sum(row["mode"] == mode and row["status"] == "measured" for row in rows), "total_assets": len(records), "complete": sum(row["mode"] == mode and row["status"] == "measured" for row in rows) == len(records)} for mode, records in (("db_kb_get_node", assets.nodes), ("db_kb_get_edge", assets.edges), ("db_kb_get_text", assets.texts))},
            "representative_navigation_chains": navigation_chains,
            "navigation_chain_total_characters": distribution(chain["total_characters"] for chain in navigation_chains),
            "projection_snapshot_reuse": {"enabled": bool(projection) if measure_new_tools else False,
                "equivalence_checks": snapshot_checks,
                "scope": "Only the five Projection wrappers reuse one explicit immutable assets snapshot. Query helpers execute their real read methods. Input-file hashes are rechecked after the batch; timings do not represent fresh-Projection latency when reuse is enabled."},
            "policy": "50k is a distribution/reasonableness signal; isolated necessary extremes may be accepted. Measurements do not themselves prove business QA or interface completeness."}


def _git_state(root):
    def command(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    return {"head": command("rev-parse", "HEAD"), "branch": command("branch", "--show-current"),
            "status_porcelain": command("status", "--porcelain"), "diff_stat": command("diff", "--stat")}


def audit_catalog(catalog: Path | str, output_dir: Path | str, *, full=False,
                  source_root=None, source_package=None, alignment=None,
                  search_queries=(), baseline_metadata=None, measure_new_tools=False,
                  reuse_projection_snapshot=False) -> dict[str, Any]:
    root, output = Path(catalog).resolve(), Path(output_dir).resolve()
    if output.is_relative_to(root):
        raise ValueError("Audit output must be outside the read-only Catalog")
    if source_root is not None and output.is_relative_to(Path(source_root).resolve()):
        raise ValueError("Audit output must be outside the read-only original-material directory")
    started = time.perf_counter()
    assets = load_knowledge_assets(root)
    files = file_manifest(root)
    identity = {"audit_version": AUDIT_VERSION, "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "catalog_root": str(root), "catalog_id": assets.catalog_id,
                "catalog_file_fingerprint": canonical_hash(files), "file_manifest": files,
                "counts": {"nodes": len(assets.nodes), "edges": len(assets.edges), "texts": len(assets.texts),
                           "pipelines": len(assets.pipeline_subgraphs), "domains": len(assets.metadata.get("domains", {})),
                           "source_versions": len(assets.source_versions)},
                "git": _git_state(Path(__file__).resolve().parents[2]),
                "baseline_metadata": baseline_metadata or {}, "input_modified": False}
    sizes = size_report(assets, files)
    sizes["source_comparison"] = source_report(assets,
        source_root=Path(source_root) if source_root else None,
        source_package=Path(source_package) if source_package else None, include_processing_index=full)
    original = sizes["source_comparison"]["original_material_denominator"]
    generated_bytes = sum(row["bytes"] for row in files if _file_group(row["path"]) in {
        "authoritative_knowledge", "derived_reading", "audit_and_other_delivery_files"})
    original_bytes = original.get("unique_bytes")
    sizes["generated_document_bytes"] = generated_bytes
    sizes["generated_to_declared_unique_source_bytes"] = generated_bytes / original_bytes if original_bytes else None
    sizes["complete_delivery_to_declared_unique_source_bytes"] = sizes["catalog_bytes"] / original_bytes if original_bytes else None
    sizes["ratio_policy"] = "Ratios use matching byte units, are not a one-size-fits-all limit, and cannot be judged without a complete declared original-material scope. Saved-source snapshot ratios are diagnostic only."
    candidates = merge_candidates(assets, alignment)
    queries = query_report(assets, full=full, search_queries=search_queries, measure_new_tools=measure_new_tools,
                           reuse_projection_snapshot=reuse_projection_snapshot)
    # Hash again: same-size edits, removals and newly added files also invalidate a baseline.
    final_files = file_manifest(root)
    initial_by_path = {row["path"]: row for row in files}
    final_by_path = {row["path"]: row for row in final_files}
    changed = sorted(path for path in initial_by_path.keys() | final_by_path.keys()
                     if initial_by_path.get(path) != final_by_path.get(path))
    identity["concurrent_input_changes"] = changed
    identity["input_stable_during_audit"] = not changed
    report = {"audit_version": AUDIT_VERSION, "catalog_id": assets.catalog_id,
              "catalog_file_fingerprint": identity["catalog_file_fingerprint"], "mode": queries["mode"],
              "counts": identity["counts"], "catalog_bytes": sizes["catalog_bytes"],
              "candidate_groups": candidates["candidate_group_count"],
              "configuration_covered_groups": candidates["configuration_covered_groups"],
              "query_cohorts": queries["cohorts"], "query_errors": sum(row["status"] == "error" for row in queries["rows"]),
              "new_read_coverage": queries["new_read_coverage"],
              "navigation_chain_total_characters": queries["navigation_chain_total_characters"],
              "projection_snapshot_reuse": queries["projection_snapshot_reuse"],
              "original_material_denominator_status": original["status"],
              "readable_source_status": sizes["source_comparison"]["readable_source"]["status"],
              "elapsed_seconds": round(time.perf_counter() - started, 3),
              "concurrent_input_changes": changed,
              "reports": {name: f"{name}.json" for name in ("identity", "size", "query", "merge_candidates")},
              "limitations": ["Measurement is not merge approval, interface-contract freeze, semantic correctness, or closed-book QA.",
                              "No actual LLM or SQL calls are made. Deterministic navigation chains measure costs only; semantic question-chain correctness still requires independent QA."]}
    output.mkdir(parents=True, exist_ok=True)
    for name, value in {"identity": identity, "size": sizes, "query": queries, "merge_candidates": candidates, "report": report}.items():
        (output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
