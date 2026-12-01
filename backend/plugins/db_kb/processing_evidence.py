"""Frozen, addressable source evidence for the M0-M3 processing pipeline.

The source directory is read-only. Every selected byte and every extracted natural
unit is retained under the candidate catalog; readers never depend on a live source.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from functools import cached_property
import hashlib
import json
import mimetypes
from pathlib import Path, PurePosixPath
import re
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import yaml

from .engine import normalize_table_identifier
from .material_sources import DOCUMENT_FORMATS, SQL_FORMATS, TEXT_FORMATS, dispatch_text, embedded_reads, material_format, notebook_cells
from .probes import (
    _normalize_family_key, _read_xlsx_preview, decode_bytes_auto, extract_sql_outline,
)


INDEX_PATH = "sources/processing/index.json"
_IDENTIFIER = r'[A-Za-z_][\w$.{}]*'
_DDL_START = re.compile(
    r'\bcreate\s+(?:temporary\s+|temp\s+)?table\s+(?:if\s+not\s+exists\s+)?'
    r'([\w.`"${}]+)\s*\(', re.I,
)


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _stable_id(prefix: str, value: Any) -> str:
    return prefix + _hash(_json_key(value).encode("utf-8"))[:24]


def _contained_file(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Evidence file is missing or outside catalog: {relative}")
    return path


def _sections(text: str, markdown: bool) -> list[tuple[str, dict, str]]:
    lines = text.splitlines()
    if not lines:
        return []
    starts = [0]
    if markdown:
        starts.extend(i for i, line in enumerate(lines) if i and re.match(r"^#{1,6}\s+", line))
    result = []
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        content = "\n".join(lines[start:end])
        if content.strip():
            title = next((line.lstrip("# ").strip() for line in lines[start:end] if line.strip()), "")
            result.append((content, {"lines": [start + 1, end]}, title[:160]))
    return result


def _split_columns(text: str, start: int) -> list[str]:
    """Read a CREATE TABLE column list, preserving nested type parentheses."""
    depth, quote, cursor = 1, "", start
    parts = []
    i = start
    while i < len(text):
        char = text[i]
        if quote:
            if char == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                parts.append(text[cursor:i])
                return parts
        elif char == "," and depth == 1:
            parts.append(text[cursor:i])
            cursor = i + 1
        i += 1
    return []


def _ddl_fields(text: str, evidence: dict) -> dict[str, list[dict]]:
    """Conservative column declarations only; SELECT expressions are not schemas."""
    clean = re.sub(r"/\*.*?\*/|--[^\n]*", " ", text, flags=re.S)
    result = {}
    for match in _DDL_START.finditer(clean):
        table = normalize_table_identifier(match[1])["canonical"]
        parts = _split_columns(clean, match.end())
        fields, primary = [], set()
        for part in parts:
            key = re.search(r"\bprimary\s+key\s*\(([^)]+)\)", part, re.I)
            if key:
                primary.update(x.strip().strip('`"').lower() for x in key[1].split(","))
            found = re.match(
                r'\s*(?:"([A-Za-z_][\w$]*)"|`([A-Za-z_][\w$]*)`|([A-Za-z_][\w$]*))'
                r'\s+([A-Za-z][\w]*(?:\s*\([^()]*\))?(?:\s+(?:with|without)\s+time\s+zone)?)', part,
                re.I,
            )
            if not found:
                continue
            name = next(x for x in found.groups()[:3] if x).lower()
            if name in {"constraint", "primary", "foreign", "unique", "check", "key", "index"}:
                continue
            field = {
                "field_id": name, "name": name,
                "data_type": re.sub(r"\s+", " ", found[4]).strip().upper(),
                "basis": "direct", "evidence": [deepcopy(evidence)],
            }
            if re.search(r"\bnot\s+null\b", part, re.I):
                field["nullable"] = False
            if re.search(r"\bprimary\s+key\b", part, re.I):
                primary.add(name)
            fields.append(field)
        for field in fields:
            if field["field_id"] in primary:
                field.update(role="primary_key", nullable=False)
        if fields:
            result.setdefault(table, []).extend(fields)
    return result


def _basic_document_units(path, ext, diagnostics):
    """Recover only addressable main-body or page text, keeping the loss of precision visible."""
    units = []
    try:
        if ext == ".docx":
            from .probes import _read_docx_as_markdown
            body = _read_docx_as_markdown(path, max_paragraphs=None)["content"]
            if body.strip():
                units.append((body, {"format": "docx", "part": "word/document.xml"}, "Word 正文"))
        else:
            from pypdf import PdfReader
            for page_no, page in enumerate(PdfReader(path).pages, 1):
                try:
                    body = page.extract_text() or ""
                except Exception as exc:
                    diagnostics.append({"code": "page_read_failed", "page": page_no, "detail": str(exc)})
                    continue
                if body.strip():
                    units.append((body, {"format": "pdf", "physical_page": page_no}, f"PDF 第 {page_no} 页"))
                else:
                    diagnostics.append({"code": "page_without_text", "page": page_no})
    except Exception as exc:
        diagnostics.append({"code": "basic_reader_failed", "detail": str(exc)})
    if units:
        diagnostics.append({"code": "document_basic_text", "detail": "仅恢复正文，定位精度为页或文档部件"})
    return units, diagnostics


def _document_units(path: Path, ext: str) -> tuple[list[tuple[str, dict, str]], list[dict]]:
    if ext == ".xlsx":
        return [
            (sheet["sheet_name"] + "\n" + "\n".join("\t".join(row) for row in sheet["sample_rows"]),
             {"format": "xlsx", "sheet_name": sheet["sheet_name"]}, sheet["sheet_name"])
            for sheet in _read_xlsx_preview(path, max_rows=None)["sheets"]
        ], []
    if ext in {".docx", ".pdf"}:
        try:
            from .doc_parser import parse_document
            document = parse_document(path, ocr_mode="off", verify=True)
        except Exception as exc:
            # Native parsers can fail on import or during physical locator verification.
            return _basic_document_units(path, ext, [{"code": "document_parser_failed", "detail": str(exc)}])
        diagnostics = list(document["integrity"].get("diagnostics", []))
        if document["parse_outcome"] != "success":
            diagnostics.append({"code": "document_" + document["parse_outcome"],
                                "detail": document["integrity"].get("summary", "")})
        groups, current = [], []
        for block in document.get("evidence", []):
            diagnostics.extend({"locator": block["locator"], **item} for item in block.get("diagnostics", []))
            if not block.get("raw_text") or block.get("kind") == "figure":
                continue
            if not block.get("extraction_method", {}).get("verified"):
                diagnostics.append({"code": "unverified_evidence", "locator": block["locator"]})
                continue
            loc = block["locator"]
            if ext == ".pdf":
                grouping = (loc.get("physical_page"),)
            elif loc.get("table"):
                grouping = (loc.get("part"), "table", loc["table"].get("table_index"))
            else:
                grouping = (loc.get("part"), "section")
            if current and (grouping != current[-1][0] or block.get("kind") == "heading"):
                groups.append(current)
                current = []
            current.append((grouping, block))
        if current:
            groups.append(current)
        if not groups:
            return _basic_document_units(path, ext, diagnostics)
        return [
            ("\n".join(block["raw_text"] for _, block in group),
             {"format": ext[1:], "anchors": [block["locator"] for _, block in group]},
             group[0][1]["raw_text"][:160])
            for group in groups
        ], diagnostics
    content, _ = decode_bytes_auto(path.read_bytes())
    if ext == ".ipynb":
        return notebook_cells(content), []
    safe = dispatch_text(content)
    if ext == ".py":
        # Handover TXT often contains several independent Python snippets separated by rules.
        lines = safe.splitlines()
        rules = [i for i, line in enumerate(lines) if re.fullmatch(r"\s*-{6,}\s*", line)]
        sections = []
        start = 0
        for end in [*rules, len(lines)]:
            block = "\n".join(lines[start:end])
            if block.strip():
                sections.append((block, {"lines": [start + 1, end]}, f"Python lines {start + 1}–{end}"))
            start = end + 1
        return sections, []
    return _sections(safe, ext == ".md"), []


def metadata_only_files(material_policy: dict | None) -> dict[str, str]:
    """Select approved source occurrences by exact package path and full content digest."""
    if material_policy is None:
        return {}
    if (not isinstance(material_policy, dict) or "metadata_only" not in material_policy or
            material_policy.keys() - {"metadata_only", "required_consumers"}):
        raise ValueError("material policy requires a metadata_only path-to-SHA256 mapping")
    files = material_policy["metadata_only"]
    if not isinstance(files, dict):
        raise ValueError("metadata_only must map exact original paths to SHA256 digests")
    for rel, digest in files.items():
        if (not isinstance(rel, str) or not rel or PurePosixPath(rel).is_absolute()
                or PurePosixPath(rel).as_posix() != rel or ".." in PurePosixPath(rel).parts
                or "\\" in rel or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError(f"Invalid metadata_only path or SHA256: {rel}")
    return dict(files)


def review_result_files(source_root, material_policy=None, name_terms=None):
    """List result-like names for review without parsing any document or assigning roles."""
    root = Path(source_root).resolve()
    if not root.is_dir():
        raise ValueError(f"Source directory does not exist: {root}")
    confirmed = metadata_only_files(material_policy)
    terms = ("结果", "样例", "样本", "result", "sample") if name_terms is None else tuple(name_terms)
    if not all(isinstance(term, str) and term.strip() for term in terms):
        raise ValueError("Search terms must be non-empty names")
    files = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if (any(part.startswith((".", "~$")) for part in rel.parts) or not path.is_file() or path.is_symlink()
                or path.suffix.lower() == ".bak"):
            continue
        key = rel.as_posix()
        matches = [term for term in terms if term.casefold() in path.stem.casefold()]
        if not matches and key not in confirmed:
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        status = "candidate"
        if key in confirmed:
            status = "confirmed_reference" if digest == confirmed[key] else "version_changed"
        files[key] = {"status": status, "name_matches": matches, "sha256": digest, "byte_count": path.stat().st_size}
    return {"name_terms": list(terms), "files": files, "missing_policy_paths": sorted(confirmed.keys() - files.keys())}


def build_processing_evidence(
    source_root: str | Path, catalog_root: str | Path, *,
    corpus_plan: dict | None = None, node_ids_by_table: dict[str, str] | None = None,
    material_policy: dict | None = None,
) -> dict:
    """Freeze sources, register readable units, and return draft text/field assets.

    ``catalog_root`` is a new/staging candidate, never the live source directory.
    Source units and script bytes are complete; semantic skeletons make no claims.
    The caller merges returned text and field assets into its candidate graph.
    """
    source_root, catalog_root = Path(source_root).resolve(), Path(catalog_root).resolve()
    if not source_root.is_dir():
        raise ValueError(f"Source directory does not exist: {source_root}")
    if catalog_root.is_relative_to(source_root):
        raise ValueError("Candidate catalog must be outside the source directory")
    nodes = node_ids_by_table or {}
    metadata_only = metadata_only_files(material_policy)
    metadata_records, inventory = {}, {}
    plan = corpus_plan or {}
    family_for = {
        rel: family for family, info in plan.get("script_families", {}).items() for rel in info["files"]
    }
    sources, items, units, script_groups, knowledge = {}, {}, {}, {}, []
    fields_by_table: dict[str, dict[str, dict]] = defaultdict(dict)
    diagnostics, fingerprints = [], {}
    files = sorted(p for p in source_root.rglob("*") if p.is_file())

    def write(relative: str, data: bytes) -> None:
        target = catalog_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    for path in files:
        rel = path.relative_to(source_root).as_posix()
        record = inventory[rel] = {"declared_format": path.suffix.lower(), "unit_count": 0}
        if (path.suffix.lower() == ".bak" or path.is_symlink()
                or any(part.startswith((".", "~$")) for part in path.relative_to(source_root).parts)):
            reason = ("backup" if path.suffix.lower() == ".bak" else
                      "symlink_not_processed" if path.is_symlink() else "temporary_or_hidden")
            record.update(status="excluded", reason=reason)
            if path.is_symlink():
                diagnostics.append({"rel_path": rel, "code": reason})
            continue
        try:
            payload = path.read_bytes()
        except OSError as exc:
            diagnostics.append({"rel_path": rel, "code": "source_read_failed", "detail": str(exc)})
            record.update(status="unreadable", reason="source_read_failed")
            continue
        digest = _hash(payload)
        fingerprints[rel] = digest
        source_id = "src_" + digest[:24]
        # Metadata-only sources remain opaque and are never opened by a format-specific reader.
        ext = path.suffix.lower() if rel in metadata_only else material_format(path, payload)
        record.update(source_version_id=source_id, status="no_units", reason="no_extractable_content")
        if rel not in metadata_only:
            record["detected_format"] = ext
        if source_id not in sources:
            source_path = f"sources/processing/files/{digest}{ext}"
            write(source_path, payload)
            sources[source_id] = {
                "source_version_id": source_id, "sha256": digest, "availability": "snapshot",
                "media_type": mimetypes.guess_type("source" + ext)[0] or "application/octet-stream",
                "snapshot_path": source_path, "byte_count": len(payload),
            }
            items[source_id] = {"source_item_id": "item_" + digest[:24], "source_version_id": source_id, "occurrences": []}
        items[source_id]["occurrences"].append({"path": rel})
        if rel in metadata_only:
            if digest != metadata_only[rel]:
                raise ValueError(f"Metadata-only source changed; confirm its new SHA256: {rel}")
            metadata_records[rel] = {
                "source_version_id": source_id, "sha256": digest, "byte_count": len(payload),
                "role": "result_data", "processing": "metadata_only",
            }
            record.update(status="reference", reason="material_policy")
            continue
        is_sql = ext in SQL_FORMATS or rel in family_for
        if not is_sql and ext not in DOCUMENT_FORMATS:
            diagnostics.append({"rel_path": rel, "code": "unsupported_format", "format": ext})
            record.update(status="unsupported", reason="unsupported_format")
            continue
        frozen_path = catalog_root / sources[source_id]["snapshot_path"]
        try:
            table_refs_by_locator = {}
            sql_summary_by_locator = {}
            if is_sql:
                text, encoding = decode_bytes_auto(payload)
                sources[source_id]["encoding"] = encoding
                sources[source_id]["line_count"] = len(text.splitlines())
                outline = extract_sql_outline(frozen_path)
                lines = text.splitlines()
                extracted = []
                for statement in outline["statements"]:
                    start, end = statement["start_line"], statement["end_line"]
                    locator = {"lines": [start, end], "statement_index": statement["stmt_index"]}
                    first, stop = statement["columns"]
                    fragment_lines = lines[start - 1:end]
                    if first or stop != len(fragment_lines[-1]):
                        locator["columns"] = [first, stop]
                        fragment_lines[-1] = fragment_lines[-1][:stop]
                        fragment_lines[0] = fragment_lines[0][first:]
                    fragment = "\n".join(fragment_lines)
                    extracted.append((fragment, locator, f"{path.stem}: {statement['op_type']} {statement['target_table'] or ''}"))
                    table_refs_by_locator[_json_key(locator)] = sorted(set(statement["source_tables"]) | ({statement["target_table"]} if statement["target_table"] else set()))
                    sql_summary_by_locator[_json_key(locator)] = {
                        k: statement[k] for k in ("op_type", "target_raw", "target_table", "source_tables")}
                if not extracted:
                    extracted = _sections(text, False)
                family = family_for.get(rel) or _normalize_family_key(Path(rel))
                text_id = _stable_id("script_", family)
                script = script_groups.setdefault(text_id, {
                    "raw": {"text_id": text_id, "kind": "script", "title": path.stem,
                            "domain_ids": [], "basis": "unknown", "status": "draft",
                            "links": [], "evidence": [], "script_versions": []},
                    "body": "Script bytes are captured; business explanation is pending semantic processing.",
                    "family_key": family,
                })
                if not any(v["source_version_id"] == source_id for v in script["raw"]["script_versions"]):
                    code_path = f"scripts/{text_id}/{source_id}{ext or '.sql'}"
                    write(code_path, payload)
                    script["raw"]["script_versions"].append({
                        "version_id": _stable_id("scriptver_", [text_id, source_id]),
                        "source_version_id": source_id, "code_path": code_path,
                        "content_sha256": digest, "language": "sql",
                        "validation": {"status": "unexecuted"},
                    })
            else:
                if ext in TEXT_FORMATS:
                    text, encoding = decode_bytes_auto(payload)
                    sources[source_id].update(encoding=encoding, line_count=len(text.splitlines()))
                extracted, parse_diagnostics = _document_units(frozen_path, ext)
                diagnostics.extend({"rel_path": rel, **d} for d in parse_diagnostics)

            for content, locator, title in extracted:
                if not content.strip():
                    continue
                unit_id = _stable_id("unit_", [source_id, locator])
                if unit_id in units:
                    if rel not in units[unit_id]["rel_paths"]:
                        units[unit_id]["rel_paths"].append(rel)
                    if is_sql:
                        existing = units[unit_id]
                        if text_id not in existing["text_ids"]:
                            existing["text_ids"].append(text_id)
                        ref = {"source_version_id": source_id, "locator": locator, "unit_id": unit_id}
                        if ref not in script["raw"]["evidence"]:
                            script["raw"]["evidence"].append(ref)
                        for version in script["raw"]["script_versions"]:
                            if version["source_version_id"] == source_id and ref not in version.setdefault("evidence", []):
                                version["evidence"].append(ref)
                        for table in existing["target_tables"]:
                            if table in nodes:
                                link = {"target_type": "node", "target_id": nodes[table], "role": "describes"}
                                if link not in script["raw"]["links"]:
                                    script["raw"]["links"].append(link)
                    continue
                text_path = f"sources/processing/units/{unit_id}.txt"
                write(text_path, content.encode("utf-8"))
                refs = table_refs_by_locator.get(_json_key(locator), [])
                if not is_sql:
                    if ext == ".py" or locator.get("cell_type") == "code":
                        refs = sorted(embedded_reads(content))
                    else:
                        words = {normalize_table_identifier(m.rstrip("."))["canonical"] for m in re.findall(_IDENTIFIER, content)}
                        refs = sorted(table for table in nodes if table in words)
                    text_id = _stable_id("text_", [source_id, locator])
                ref = {"source_version_id": source_id, "locator": locator, "unit_id": unit_id}
                unit = {
                    "unit_id": unit_id, "source_version_id": source_id,
                    "rel_path": rel, "rel_paths": [rel], "locator": locator,
                    "kind": "sql_statement" if is_sql else "document",
                    "format": ext.lstrip("."), "title": title,
                    "text_path": text_path, "text_sha256": _hash(content.encode("utf-8")),
                    "char_count": len(content), "target_tables": refs, "text_id": text_id, "text_ids": [text_id],
                }
                units[unit_id] = unit
                if is_sql:
                    unit["sql_outline"] = sql_summary_by_locator.get(_json_key(locator), {})
                    script["raw"]["evidence"].append(ref)
                    for version in script["raw"]["script_versions"]:
                        if version["source_version_id"] == source_id:
                            version.setdefault("evidence", []).append(ref)
                    for table, fields in _ddl_fields(content, ref).items():
                        for field in fields:
                            previous = fields_by_table[table].get(field["field_id"])
                            if previous is None:
                                fields_by_table[table][field["field_id"]] = field
                            else:
                                if previous["data_type"] != field["data_type"]:
                                    previous.update(data_type="UNKNOWN", basis="conflict", semantic_gap="DDL declarations disagree across captured sources; type requires review.")
                                if ref not in previous["evidence"]:
                                    previous["evidence"].append(deepcopy(ref))
                    links = script["raw"]["links"]
                else:
                    record = {"raw": {
                        "text_id": text_id, "kind": "knowledge", "title": title or path.stem,
                        "domain_ids": [], "basis": "unknown", "status": "draft",
                        "evidence": [ref], "claims": [], "links": [],
                    }, "body": "Source evidence is captured; knowledge claims are pending semantic processing."}
                    knowledge.append(record)
                    links = record["raw"]["links"]
                for table in refs:
                    if table in nodes:
                        link = {"target_type": "node", "target_id": nodes[table], "role": "describes"}
                        if link not in links:
                            links.append(link)
        except (OSError, ValueError, ImportError, KeyError, BadZipFile, ParseError) as exc:
            diagnostics.append({"rel_path": rel, "code": "extraction_failed", "detail": str(exc)})

    for unit in units.values():
        for rel in unit["rel_paths"]:
            inventory[rel]["unit_count"] += 1
    for record in inventory.values():
        if record["unit_count"]:
            record.update(status="extracted")
            record.pop("reason", None)
    for diagnostic in diagnostics:
        record = inventory[diagnostic["rel_path"]]
        codes = record.setdefault("diagnostic_codes", [])
        if diagnostic["code"] not in codes:
            codes.append(diagnostic["code"])
        if (diagnostic.get("affects_integrity") or diagnostic.get("page")
                or diagnostic["code"] in {"extraction_failed", "document_partial", "document_failed", "basic_reader_failed"}):
            detail = {k: diagnostic[k] for k in ("code", "page", "locator", "detail", "message") if k in diagnostic}
            record.setdefault("read_details", []).append(detail)
        if record["unit_count"] and diagnostic["code"] in {"document_partial", "document_failed", "document_basic_text", "unverified_evidence"}:
            record["read_quality"] = "partial"
        if record["status"] == "no_units":
            record["reason"] = "extraction_diagnostics"
    missing = metadata_only.keys() - metadata_records.keys()
    if missing:
        raise ValueError(f"Metadata-only source missing from snapshot: {sorted(missing)}")
    fingerprint = _hash(_json_key(fingerprints).encode("utf-8"))
    index = {
        "schema_version": "1.0", "source_fingerprint": fingerprint,
        "source_files": fingerprints, "sources": list(sources.values()),
        "occurrences": list(items.values()), "units": list(units.values()),
        "script_texts": list(script_groups.values()), "text_assets": knowledge,
        "fields_by_table": {table: list(fields.values()) for table, fields in fields_by_table.items()},
        "diagnostics": diagnostics, "material_inventory": inventory,
    }
    if metadata_records:
        index["metadata_only_materials"] = metadata_records
    snapshot = {"snapshot_id": "processing_" + fingerprint[:24], "versions": index["sources"], "items": index["occurrences"]}
    write(f"sources/snapshots/processing_{fingerprint[:24]}.yaml", yaml.safe_dump(snapshot, allow_unicode=True, sort_keys=False).encode("utf-8"))
    write(INDEX_PATH, json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"))
    return index


def _load_index(catalog_root: str | Path) -> tuple[Path, dict]:
    root = Path(catalog_root).resolve()
    return root, json.loads(_contained_file(root, INDEX_PATH).read_text(encoding="utf-8"))


def _verified_source(root: Path, source: dict) -> Path:
    path = _contained_file(root, source["snapshot_path"])
    if _hash(path.read_bytes()) != source["sha256"]:
        raise ValueError(f"Source snapshot hash mismatch: {source['source_version_id']}")
    return path


class FrozenEvidence:
    """One operation's index. Source snapshots and derived text are verified on each use."""

    def __init__(self, catalog_root: str | Path):
        self.root = Path(catalog_root).resolve()

    @cached_property
    def index(self):
        return _load_index(self.root)[1]

    @cached_property
    def units(self):
        return {u["unit_id"]: u for u in self.index["units"]}

    @cached_property
    def sources(self):
        return {s["source_version_id"]: s for s in self.index["sources"]}

    def _text(self, unit):
        data = _contained_file(self.root, unit["text_path"]).read_bytes()
        if _hash(data) != unit["text_sha256"]:
            raise ValueError(f"Evidence text hash mismatch: {unit['unit_id']}")
        return data.decode("utf-8")

    def read(self, unit_id: str, *, offset: int = 0, max_chars: int = 8000) -> dict:
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if type(max_chars) is not int or not 1 <= max_chars <= 64000:
            raise ValueError("max_chars must be between 1 and 64000")
        unit = self.units.get(unit_id)
        if unit is None:
            raise ValueError(f"Unknown evidence unit: {unit_id}")
        _verified_source(self.root, self.sources[unit["source_version_id"]])
        text = self._text(unit)
        if offset > len(text):
            raise ValueError("offset exceeds evidence unit length")
        end = min(len(text), offset + max_chars)
        return {
            "unit_id": unit_id, "source_version_id": unit["source_version_id"],
            "locator": deepcopy(unit["locator"]), "text": text[offset:end],
            "offset": offset, "next_offset": end if end < len(text) else None,
            "char_count": len(text), "truncated": end < len(text),
        }

    def validate(self, ref: dict) -> dict:
        if not isinstance(ref, dict) or not isinstance(ref.get("locator"), dict):
            raise ValueError("Evidence reference requires source_version_id and locator")
        source = self.sources.get(ref.get("source_version_id"))
        if source is None:
            raise ValueError(f"Unknown evidence source: {ref.get('source_version_id')}")
        path = _verified_source(self.root, source)
        if ref.get("unit_id") is not None:
            unit = self.units.get(ref["unit_id"])
            if (unit is None or unit["source_version_id"] != ref["source_version_id"]
                    or unit["locator"] != ref["locator"]):
                raise ValueError("Evidence unit and locator do not match")
        else:
            if "char_range" in ref:
                raise ValueError("A character range requires a registered evidence unit")
            unit = next((u for u in self.units.values()
                         if u["source_version_id"] == ref["source_version_id"] and u["locator"] == ref["locator"]), None)
        if unit is not None:
            text = self._text(unit)
            if "char_range" in ref:
                span = ref["char_range"]
                if (not isinstance(span, list) or len(span) != 2 or any(type(x) is not int for x in span)
                        or not 0 <= span[0] < span[1] <= len(text)):
                    raise ValueError("Evidence character range is outside the captured unit")
            return deepcopy(ref)
        lines = ref["locator"].get("lines")
        if (set(ref["locator"]) == {"lines"} and isinstance(lines, list) and len(lines) == 2
                and all(type(v) is int for v in lines) and "line_count" in source):
            text, _ = decode_bytes_auto(path.read_bytes())
            if 1 <= lines[0] <= lines[1] <= len(text.splitlines()):
                return deepcopy(ref)
        raise ValueError("Evidence locator is not registered or is outside captured source")


def read_processing_evidence(catalog_root: str | Path, unit_id: str, *, offset: int = 0, max_chars: int = 8000) -> dict:
    """Read a bounded slice of a registered source unit."""
    return FrozenEvidence(catalog_root).read(unit_id, offset=offset, max_chars=max_chars)


def validate_evidence_ref(catalog_root: str | Path, ref: dict) -> dict:
    return FrozenEvidence(catalog_root).validate(ref)
