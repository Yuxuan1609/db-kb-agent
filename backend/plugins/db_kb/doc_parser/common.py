"""Shared document_evidence shapes, diagnostics, and integrity rules."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

PARSE_VERSION = "term03-1.0.0"
STRUCTURES = (
    "textbox",
    "field",
    "cross_page",
    "multi_column",
    "font",
    "figure",
    "formula",
    "footnote",
    "numbering",
    "index",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def diag(code: str, message: str, severity: str = "info", structure: str | None = None, affects: bool = False) -> dict:
    if structure is not None and structure not in STRUCTURES:
        raise ValueError(f"unknown structure {structure}")
    item = {
        "code": code,
        "severity": severity,
        "message": message,
        "affects_integrity": affects,
    }
    if structure is not None:
        item["structure"] = structure
    return item


def judged(value: str, source: str) -> dict:
    return {"value": value, "judgment_source": source}


def unknown_identity(source: str) -> dict:
    return {name: judged("未知", source) for name in (
        "document_type", "level", "stage", "language", "adoption_status",
    )}


def locator_docx(**overrides) -> dict:
    locator = {
        "format": "docx",
        "anchor_kind": "paragraph",
        "anchor": "",
        "part": None,
        "paragraph_index": None,
        "body_path": None,
        "table": None,
        "run_span": None,
        "field": None,
        "physical_page": None,
        "page_number_status": "not_rendered",
        "bbox": None,
        "coordinate_space": None,
        "text_item_indexes": None,
        "image_index": None,
        "shape_index": None,
    }
    locator.update(overrides)
    return locator


def locator_pdf(**overrides) -> dict:
    locator = {
        "format": "pdf",
        "anchor_kind": "text_items",
        "anchor": "",
        "part": None,
        "paragraph_index": None,
        "body_path": None,
        "table": None,
        "run_span": None,
        "field": None,
        "physical_page": 1,
        "page_number_status": "physical",
        "bbox": None,
        "coordinate_space": None,
        "text_item_indexes": None,
        "image_index": None,
        "shape_index": None,
    }
    locator.update(overrides)
    return locator


def cleaned_text(raw: str) -> str:
    return re.sub(r"[ \t\u3000]+", " ", raw).replace("\r\n", "\n").replace("\r", "\n").strip()


def derived_fields(raw: str, number: dict | None) -> dict | None:
    derived: dict = {}
    cleaned = cleaned_text(raw)
    if cleaned != raw:
        derived["cleaned_text"] = cleaned
    if number and number.get("number_label"):
        derived["number_label"] = number["number_label"]
        derived["number_source"] = number["number_source"]
    return derived or None


def extraction(source: str, plugin: str | None = None, verified: bool = False) -> dict:
    return {"source": source, "ocr_plugin": plugin, "verified": verified}


def blank_evidence(kind: str, raw_text: str, locator: dict, source: str = "text_layer", plugin: str | None = None) -> dict:
    return {
        "evidence_id": "",
        "kind": kind,
        "raw_text": raw_text,
        "locator": locator,
        "extraction_method": extraction(source, plugin, False),
        "relationships": [],
        "diagnostics": [],
    }


def assign_ids(evidence: list[dict]) -> None:
    for index, block in enumerate(evidence, 1):
        block["evidence_id"] = f"ev-{index:04d}"


def document_shell(path: Path, data: bytes, fmt: str, source_id: str | None) -> dict:
    stem = path.stem if path.name else "document"
    return {
        "document_id": source_id or f"doc-{sha256_bytes(data)[:16]}",
        "source_sha256": sha256_bytes(data),
        "source_path": str(path),
        "source_id": source_id,
        "source_bytes": len(data),
        "format": fmt,
        "parse_version": PARSE_VERSION,
        "parse_outcome": "failed",
        "identity": unknown_identity("not_yet_inferred"),
        "evidence": [],
        "integrity": {
            "status": "failed",
            "summary": "尚未完成完整性判断。",
            "diagnostics": [],
            "unrecovered": [],
        },
        "_label": stem,
    }


def _summary(status: str, unrecovered: list[str], diagnostic_count: int) -> str:
    if status == "complete":
        return "解析完整：已恢复的文字层与定位锚点一致，没有未恢复结构。"
    if status == "partial":
        names = "、".join(unrecovered) if unrecovered else "见诊断"
        return f"部分恢复：未恢复结构 {names}。诊断 {diagnostic_count} 条。"
    return f"解析失败：没有形成合格文档。诊断 {diagnostic_count} 条。"


def finalize(doc: dict, hard_fail: bool = False) -> dict:
    unrecovered: list[str] = []
    affecting = False

    def consider(item: dict) -> None:
        nonlocal affecting
        if not item.get("affects_integrity"):
            return
        affecting = True
        structure = item.get("structure")
        if structure and structure not in unrecovered:
            unrecovered.append(structure)

    for item in doc["integrity"]["diagnostics"]:
        consider(item)
    for block in doc["evidence"]:
        for item in block["diagnostics"]:
            consider(item)

    nonempty = any(block["raw_text"].strip() for block in doc["evidence"])
    if hard_fail or doc.get("_hard_fail"):
        status = "failed"
    elif not nonempty:
        status = "failed"
        codes = {item["code"] for item in doc["integrity"]["diagnostics"]}
        if "no_text_recovered" not in codes:
            doc["integrity"]["diagnostics"].append(diag(
                "no_text_recovered",
                "没有恢复出任何可见文字，不能把该结果当成合格的空文档。",
                "error",
                affects=True,
            ))
    elif affecting:
        status = "partial"
    else:
        status = "complete"

    outcome = {"complete": "success", "partial": "partial", "failed": "failed"}[status]
    doc["integrity"]["status"] = status
    doc["integrity"]["unrecovered"] = unrecovered
    doc["integrity"]["summary"] = _summary(status, unrecovered, len(doc["integrity"]["diagnostics"]))
    doc["parse_outcome"] = outcome
    doc.pop("_hard_fail", None)
    doc.pop("_label", None)
    return doc
