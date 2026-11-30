"""Parse a PDF text layer into page-anchored evidence. Coordinates come from pypdf."""

from __future__ import annotations

import math
import re

from pypdf import PdfReader
from pypdf.generic._font import Font

from .common import blank_evidence, derived_fields, diag, locator_pdf


def _combine(tm, cm) -> list[float]:
    """Tm × CTM, same six-number layout pypdf uses for visitor matrices."""
    m = [float(value) for value in tm]
    n = [float(value) for value in cm]
    return [
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5],
    ]


def _user_scales(matrix: list[float]) -> tuple[float, float]:
    """Horizontal and vertical scale of the text rendering matrix."""
    return math.hypot(matrix[0], matrix[1]), math.hypot(matrix[2], matrix[3])


def _loaded_font(resource, cache: dict):
    if not isinstance(resource, dict):
        return None
    key = id(resource)
    if key not in cache:
        try:
            cache[key] = Font.from_font_resource(resource)
        except Exception:
            cache[key] = None
    return cache[key]


def _explicit_units(font, char: str) -> float | None:
    """Font width in 1/1000 em. The default fallback is not a measured advance."""
    if font is None:
        return None
    widths = getattr(font, "character_widths", None) or {}
    if char not in widths:
        return None
    value = widths[char]
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _measured_advance(text: str, font, text_size: float, scale_x: float) -> tuple[float, float, bool]:
    """Return (glyph advance, space advance, known) in user space.

    Unknown characters, including a missing U+2003, make the whole chunk unknown.
    Callers must not invent a space from geometry in that case.
    """
    units = 0.0
    for char in text:
        width = _explicit_units(font, char)
        if width is None:
            return 0.0, 0.0, False
        units += width
    space_units = _explicit_units(font, " ")
    advance = text_size * (units / 1000.0) * scale_x
    space = text_size * (space_units / 1000.0) * scale_x if space_units is not None else 0.0
    if not math.isfinite(advance) or advance < 0:
        return 0.0, 0.0, False
    return advance, space, True


def pdf_text_items(page) -> list[dict]:
    """Visitor-order text items in PDF user space. Shared by parse and reread."""
    items: list[dict] = []
    fonts: dict = {}

    def visit(text, cm, tm, font_dict, font_size):
        if not text:
            return
        try:
            matrix = _combine(tm, cm)
            scale_x, scale_y = _user_scales(matrix)
            text_size = float(font_size or 0)
        except (TypeError, ValueError):
            return
        user_em = text_size * scale_x
        user_height = text_size * scale_y
        reliable = (
            math.isfinite(user_em)
            and math.isfinite(user_height)
            and user_em > 0.4
            and user_height > 0.4
        )
        font_name = ""
        if isinstance(font_dict, dict):
            font_name = str(font_dict.get("/BaseFont") or font_dict.get("BaseFont") or "")
        font = _loaded_font(font_dict, fonts)
        x, y = matrix[4], matrix[5]
        pieces = text.split("\n")
        for offset, piece in enumerate(pieces):
            if piece == "" and offset < len(pieces) - 1:
                continue
            if piece == "":
                continue
            advance, space, known = _measured_advance(piece, font, text_size, scale_x) if reliable else (0.0, 0.0, False)
            items.append({
                "index": len(items),
                "text": piece,
                "x": x,
                "y": y,
                "size": user_height if reliable else 0.0,
                "em": user_em if reliable else 0.0,
                "size_reliable": reliable,
                "width_known": known,
                "space_width": space if known else 0.0,
                "font": font_name,
                "x_end": x + advance if known else x,
            })

    page.extract_text(visitor_text=visit)
    return items


def coordinates_usable(items: list[dict]) -> bool:
    points = [(item["x"], item["y"]) for item in items if item["text"].strip()]
    if not points:
        return False
    return any(abs(x) > 0.5 or abs(y) > 0.5 for x, y in points)


def join_items(items: list[dict]) -> str:
    ordered = sorted(items, key=lambda item: (item["x"], item["index"]))
    parts: list[str] = []
    previous = None
    for item in ordered:
        if previous is not None and _needs_space(previous, item):
            parts.append(" ")
        parts.append(item["text"])
        previous = item
    return "".join(parts)


def _needs_space(previous: dict, item: dict) -> bool:
    if previous["text"].endswith((" ", "\t", "\u3000", "\u2003")) or item["text"].startswith((" ", "\t", "\u3000", "\u2003")):
        return False
    # Geometric gaps are only meaningful when every glyph advance was measured.
    if not previous.get("width_known") or previous.get("space_width", 0) <= 0:
        return False
    gap = item["x"] - previous["x_end"]
    return gap > previous["space_width"] * 0.95


def line_bbox(items: list[dict], mediabox=None) -> list[float] | None:
    if not coordinates_usable(items) or any(not item.get("size_reliable") for item in items):
        return None
    x0 = min(item["x"] for item in items)
    y0 = min(item["y"] - item["size"] * 0.2 for item in items)
    x1 = max(item["x_end"] for item in items)
    y1 = max(item["y"] + item["size"] for item in items)
    box = [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]
    if not all(_finite(value) for value in box):
        return None
    if mediabox is not None and not _inside_mediabox(box, mediabox):
        return None
    return box


def _inside_mediabox(box: list[float], mediabox, slack: float = 2.0) -> bool:
    left, bottom, right, top = (float(mediabox[0]), float(mediabox[1]), float(mediabox[2]), float(mediabox[3]))
    x0, y0, x1, y1 = box
    return left - slack <= x0 <= x1 <= right + slack and bottom - slack <= y0 <= y1 <= top + slack


def _finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def group_lines(items: list[dict]) -> list[list[dict]]:
    content = [item for item in items if item["text"] != ""]
    if not content:
        return []
    ordered = sorted(content, key=lambda item: (-round(item["y"], 1), item["x"], item["index"]))
    lines = [[ordered[0]]]
    for item in ordered[1:]:
        current = lines[-1][-1]
        tolerance = max(1.5, min(8.0, (current["size"] or 10) * 0.4))
        if abs(item["y"] - current["y"]) <= tolerance:
            lines[-1].append(item)
        else:
            lines.append([item])
    return lines


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _kinds_for_lines(texts: list[str]) -> list[str]:
    compact = [_compact(text) for text in texts]
    toc_at = next((index for index, text in enumerate(compact) if text in ("目次", "目录")), None)
    kinds = ["body"] * len(texts)
    if toc_at is not None:
        for index in range(toc_at, len(texts)):
            kinds[index] = "toc"
    for index, text in enumerate(compact):
        if text.startswith("注：") or text.startswith("注:"):
            kinds[index] = "note"
        elif "索引" in text and len(text) <= 40 and kinds[index] != "toc":
            kinds[index] = "index"
    return kinds


def _image_count(page) -> int:
    try:
        return len(list(page.images))
    except Exception:
        return 0


def parse_pdf_document(path, reader: PdfReader, ocr_mode: str, ocr_plugin) -> tuple[list[dict], list[dict], str]:
    diagnostics = []
    if len(reader.pages) > 1:
        diagnostics.append(diag(
            "cross_page_flow_not_reconstructed",
            "多页 PDF 按物理页提取，跨页段落没有合并。",
            "warning",
            "cross_page",
            True,
        ))
    diagnostics.append(diag(
        "pdf_tables_not_tagged",
        "PDF 文字层没有表格标签；表格内容按行保留，未重建表结构。",
        "info",
    ))
    evidence: list[dict] = []
    page_texts = []
    missing_font = False
    for number, page in enumerate(reader.pages, 1):
        items = pdf_text_items(page)
        lines = group_lines(items)
        texts = [join_items(line) for line in lines]
        kinds = _kinds_for_lines(texts)
        usable = coordinates_usable(items)
        if texts and not usable:
            diagnostics.append(diag(
                "coordinates_unavailable",
                f"第 {number} 页文字层没有可用的用户空间坐标。",
                "warning",
                affects=True,
            ))
        if any(not item["font"] for item in items if item["text"].strip()):
            missing_font = True
        if texts:
            for line, text, kind in zip(lines, texts, kinds):
                indexes = [item["index"] for item in line]
                box = line_bbox(line, page.mediabox) if usable else None
                size_known = all(item.get("size_reliable") for item in line)
                locator = locator_pdf(
                    anchor_kind="text_items",
                    anchor=f"page:{number}:items:{','.join(str(item) for item in indexes)}",
                    physical_page=number,
                    bbox=box,
                    coordinate_space="pdf_user_space" if box else None,
                    text_item_indexes=indexes,
                )
                block = blank_evidence(kind, text, locator)
                derived = derived_fields(text, None)
                if derived:
                    block["derived"] = derived
                if box is None and text.strip():
                    if not size_known:
                        block["diagnostics"].append(diag(
                            "user_space_font_size_unavailable",
                            "Tf 字号无法经文本矩阵换算到用户空间，不填写坐标。",
                            "warning",
                            affects=True,
                        ))
                    else:
                        block["diagnostics"].append(diag(
                            "coordinates_unavailable",
                            "该行坐标不可用或落在页面外，未写入 bbox。",
                            "warning",
                            affects=True,
                        ))
                evidence.append(block)
                page_texts.append(text)
            images = _image_count(page)
            for image_index in range(images):
                evidence.append(_figure_block(number, image_index))
            continue
        images = _image_count(page)
        for image_index in range(images):
            evidence.append(_figure_block(number, image_index))
        ocr_blocks, ocr_diags = _ocr_page(path, number, ocr_mode, ocr_plugin)
        diagnostics.extend(ocr_diags)
        if ocr_blocks:
            evidence.extend(ocr_blocks)
            page_texts.extend(block["raw_text"] for block in ocr_blocks)
        else:
            locator = locator_pdf(
                anchor_kind="page",
                anchor=f"page:{number}",
                physical_page=number,
            )
            block = blank_evidence("body", "", locator)
            block["diagnostics"].append(diag(
                "text_layer_empty",
                f"第 {number} 页文字层为空。",
                "warning",
                affects=True,
            ))
            evidence.append(block)
    if missing_font:
        diagnostics.append(diag(
            "font_unresolved",
            "部分 PDF 文字项没有 BaseFont。",
            "warning",
            "font",
            True,
        ))
    if any(block["kind"] == "figure" for block in evidence):
        diagnostics.append(diag(
            "figure_visual_not_recovered",
            "页面图像未提取像素，只保留了页码和图像序号。",
            "warning",
            "figure",
            True,
        ))
    return evidence, diagnostics, "\n".join(page_texts)


def _figure_block(page_number: int, image_index: int) -> dict:
    locator = locator_pdf(
        anchor_kind="image",
        anchor=f"page:{page_number}:image:{image_index}",
        physical_page=page_number,
        image_index=image_index,
    )
    block = blank_evidence("figure", "", locator)
    block["diagnostics"].append(diag(
        "figure_image_not_recovered",
        "PDF 图像对象未恢复为文字或像素。",
        "warning",
        "figure",
        True,
    ))
    return block


def _ocr_page(path, page_number: int, ocr_mode: str, ocr_plugin):
    if ocr_mode == "off" or ocr_plugin is None:
        return [], [diag(
            "ocr_not_attempted",
            f"第 {page_number} 页文字层为空，本次 ocr_mode={ocr_mode}，没有调用 OCR。",
            "warning",
            affects=True,
        )]
    try:
        recognized = ocr_plugin.recognize_page(path, page_number)
    except Exception as exc:
        code = getattr(exc, "code", "ocr_failed")
        return [], [diag(
            code,
            f"第 {page_number} 页 OCR 失败：{exc}",
            "error",
            affects=True,
        )]
    plugin_name = recognized.get("plugin") or getattr(ocr_plugin, "name", "ocr")
    words = recognized.get("words") or []
    if not words and recognized.get("text"):
        words = [{"text": line, "bbox": None} for line in recognized["text"].splitlines() if line.strip()]
    if not words:
        return [], [diag(
            "ocr_empty",
            f"第 {page_number} 页 OCR 没有返回文字。",
            "warning",
            affects=True,
        )]
    blocks = []
    missing_box = False
    for index, word in enumerate(words):
        text = word.get("text") or ""
        box = word.get("bbox")
        if not box:
            missing_box = True
        locator = locator_pdf(
            anchor_kind="text_items",
            anchor=f"page:{page_number}:ocr:{index}",
            physical_page=page_number,
            bbox=box,
            coordinate_space="ocr_pixel" if box else None,
        )
        block = blank_evidence("body", text, locator, source="ocr", plugin=plugin_name)
        derived = derived_fields(text, None)
        if derived:
            block["derived"] = derived
        block["diagnostics"].append(diag(
            "ocr_text",
            "该块来自 OCR，不是 PDF 文字层。",
            "info",
        ))
        blocks.append(block)
    diags = [diag(
        "ocr_applied",
        f"第 {page_number} 页文字层为空，已使用 OCR 插件 {plugin_name}。",
        "info",
    )]
    if missing_box:
        diags.append(diag(
            "coordinates_unavailable",
            f"第 {page_number} 页 OCR 结果缺少坐标。",
            "warning",
            affects=True,
        ))
    return blocks, diags


def open_pdf(path):
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        raise ValueError("不支持加密 PDF")
    return reader
