"""Re-open the source and read the visible text at a locator."""

from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

from pypdf import PdfReader

from .common import diag
from .ooxml_text import parse_xml, q, shape_label, visible_text
from .pdf_parse import join_items, pdf_text_items


def reread_visible_text(path, locator: dict) -> str:
    path = Path(path)
    if locator.get("format") == "docx":
        return _reread_docx(path, locator)
    if locator.get("format") == "pdf":
        return _reread_pdf(path, locator)
    raise ValueError("locator.format 无法重读")


def _docx_root(archive, cache: dict, locator: dict):
    part = locator.get("part")
    if not part:
        raise ValueError("DOCX locator 缺少 part")
    if part not in cache:
        cache[part] = parse_xml(archive.read(part))
    return cache[part]


def _reread_docx_root(root, locator: dict) -> str:
    if locator.get("anchor_kind") == "shape":
        txbx = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}txbxContent"
        shapes = [
            node for node in root.iter()
            if node.tag in (q("drawing"), q("pict")) and node.find(f".//{txbx}") is None
        ]
        index = locator.get("shape_index")
        if index is None or index >= len(shapes):
            raise ValueError("shape 锚点越界")
        return shape_label(shapes[index])
    paragraphs = root.findall(".//w:p", {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"})
    index = locator.get("paragraph_index")
    if index is None or index >= len(paragraphs):
        raise ValueError("paragraph 锚点越界")
    return visible_text(paragraphs[index])


def _reread_docx(path: Path, locator: dict) -> str:
    part = locator.get("part")
    if not part:
        raise ValueError("DOCX locator 缺少 part")
    with ZipFile(path) as archive:
        root = parse_xml(archive.read(part))
    return _reread_docx_root(root, locator)


def _pdf_page_items(reader, cache: dict, page_number: int) -> list:
    if page_number not in cache:
        if not page_number or page_number > len(reader.pages):
            raise ValueError("PDF 物理页越界")
        cache[page_number] = pdf_text_items(reader.pages[page_number - 1])
    return cache[page_number]


def _text_from_items(items: list, locator: dict) -> str:
    if locator.get("anchor_kind") in ("image", "page"):
        return ""
    indexes = locator.get("text_item_indexes")
    if not indexes:
        return ""
    by_index = {item["index"]: item for item in items}
    return join_items([by_index[index] for index in indexes])


def _reread_pdf_cached(reader, cache: dict, locator: dict) -> str:
    if locator.get("anchor_kind") in ("image", "page"):
        return ""
    page_number = locator.get("physical_page")
    return _text_from_items(_pdf_page_items(reader, cache, page_number), locator)


def _reread_pdf(path: Path, locator: dict) -> str:
    if locator.get("anchor_kind") in ("image", "page"):
        return ""
    reader = PdfReader(str(path))
    return _reread_pdf_cached(reader, {}, locator)


def verify_document(path, doc: dict) -> dict:
    if doc.get("format") not in ("docx", "pdf") or doc.get("_hard_fail"):
        return doc
    reader = None
    docx_parts: dict[str, object] = {}
    pdf_pages: dict[int, list] = {}
    if doc["format"] == "pdf":
        reader = PdfReader(str(path))
    elif doc["format"] == "docx":
        archive = ZipFile(path)
    mismatches = 0
    try:
        for block in doc["evidence"]:
            method = block["extraction_method"]
            if method["source"] != "text_layer":
                method["verified"] = False
                block["diagnostics"].append(diag(
                    "ocr_not_rechecked_against_text_layer",
                    "OCR 文字不按文字层锚点核对，未标为已核对。",
                    "info",
                ))
                continue
            try:
                if doc["format"] == "docx":
                    found = _reread_docx_root(_docx_root(archive, docx_parts, block["locator"]), block["locator"])
                else:
                    found = _reread_pdf_cached(reader, pdf_pages, block["locator"])
            except Exception as exc:
                method["verified"] = False
                mismatches += 1
                block["diagnostics"].append(diag(
                    "text_reread_failed",
                    f"按 locator 重读失败：{exc}",
                    "error",
                    affects=True,
                ))
                continue
            if found == block["raw_text"]:
                method["verified"] = True
            else:
                method["verified"] = False
                mismatches += 1
                block["diagnostics"].append(diag(
                    "text_reread_mismatch",
                    "按 locator 重读的可见文字与 raw_text 不一致，该块未标为已核对。",
                    "error",
                    affects=True,
                ))
    finally:
        if doc["format"] == "docx":
            archive.close()
    if mismatches:
        doc["integrity"]["diagnostics"].append(diag(
            "text_reread_mismatch",
            f"{mismatches} 个文字层证据块与原件锚点不一致。",
            "error",
            affects=True,
        ))
    return doc
