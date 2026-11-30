"""Unattended document_evidence entry. Returns success, partial, or failed; it never prompts."""

from __future__ import annotations

from pathlib import Path

from .common import assign_ids, diag, document_shell, finalize, sha256_bytes
from .docx_parse import link_notes, parse_docx
from .identity import infer_identity
from .ocr_plugin import BaiduOcrPlugin
from .pdf_parse import open_pdf, parse_pdf_document
from .verify_locator import verify_document


def parse_document(path, *, source_id: str | None = None, ocr_mode: str = "off", ocr_plugin=None, verify: bool = True) -> dict:
    """Parse path into a document_evidence object.

    ocr_mode is ``off``, ``auto``, or ``force``. ``auto`` calls the plugin only for PDF
    pages whose text layer is empty. Credentials are read by the plugin, not by this function.
    """
    path = Path(path)
    if ocr_mode not in ("off", "auto", "force"):
        raise ValueError("ocr_mode 只能是 off、auto 或 force")
    if not path.is_file():
        doc = document_shell(path, b"", "unknown", source_id)
        doc["integrity"]["diagnostics"].append(diag("file_missing", f"找不到文件：{path}", "error", affects=True))
        doc["_hard_fail"] = True
        return finalize(doc, hard_fail=True)
    data = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix == ".docx":
        fmt = "docx"
    elif suffix == ".pdf":
        fmt = "pdf"
    else:
        doc = document_shell(path, data, "unknown", source_id)
        doc["integrity"]["diagnostics"].append(diag(
            "unsupported_format",
            f"不支持的格式 {suffix or '无后缀'}。",
            "error",
            affects=True,
        ))
        return finalize(doc, hard_fail=True)
    doc = document_shell(path, data, fmt, source_id)
    doc["source_sha256"] = sha256_bytes(data)
    plugin = ocr_plugin if ocr_plugin is not None else BaiduOcrPlugin()
    try:
        if fmt == "docx":
            evidence, diagnostics, text = parse_docx(path, data)
        else:
            reader = open_pdf(path)
            evidence, diagnostics, text = parse_pdf_document(path, reader, ocr_mode, plugin)
    except Exception as exc:
        doc["integrity"]["diagnostics"].append(diag("parse_failed", f"解析失败：{exc}", "error", affects=True))
        return finalize(doc, hard_fail=True)
    assign_ids(evidence)
    if fmt == "docx":
        link_notes(evidence)
    doc["evidence"] = evidence
    doc["integrity"]["diagnostics"].extend(diagnostics)
    doc["identity"] = infer_identity(text, path.name)
    if verify and path.is_file():
        verify_document(path, doc)
    return finalize(doc)
