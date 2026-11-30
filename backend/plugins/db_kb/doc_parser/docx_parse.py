"""Parse a DOCX into evidence blocks anchored to OOXML parts. Page numbers are never invented."""

from __future__ import annotations

import re
from zipfile import ZipFile

from lxml import etree as E

from .common import blank_evidence, derived_fields, diag, locator_docx
from .numbering import Numbering, q
from .ooxml_text import (
    NS,
    body_path,
    field_instructions,
    local,
    parse_xml,
    run_span,
    shape_label,
    visible_text,
)

MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
MAX_UNCOMPRESSED = 250 * 1024 * 1024
PART_KIND = {
    "header": "header",
    "footer": "footer",
    "footnote": "footnote",
    "endnote": "endnote",
    "body": "body",
}


def _style_names(styles_root) -> dict[str, str]:
    names = {}
    if styles_root is None:
        return names
    for style in styles_root.findall("w:style", NS):
        name = style.find("w:name", NS)
        names[style.get(q("styleId"))] = "" if name is None else name.get(q("val"), "")
    return names


def _doc_default_font(styles_root) -> str | None:
    if styles_root is None:
        return None
    fonts = styles_root.find("w:docDefaults/w:rPrDefault/w:rPr/w:rFonts", NS)
    return _explicit_font(fonts)


def _explicit_font(fonts) -> str | None:
    if fonts is None:
        return None
    for attr in ("eastAsia", "ascii", "hAnsi", "cs"):
        value = fonts.get(q(attr))
        if value:
            return value
    return None


def _theme_fonts(theme_root) -> dict[str, str]:
    found = {}
    if theme_root is None:
        return found
    for node in theme_root.iter():
        if local(node) not in ("latin", "ea", "cs"):
            continue
        face = node.get("typeface")
        parent = node.getparent()
        if not face or parent is None:
            continue
        major = "major" if "major" in local(parent).lower() else "minor"
        found[f"{major}:{local(node)}"] = face
    return found


def _resolve_theme(fonts, theme: dict[str, str]) -> str | None:
    if fonts is None:
        return None
    for attr, key in (
        ("eastAsiaTheme", "ea"),
        ("asciiTheme", "latin"),
        ("hAnsiTheme", "latin"),
        ("cstheme", "cs"),
    ):
        value = fonts.get(q(attr))
        if not value:
            continue
        group = "major" if value.lower().startswith("major") else "minor"
        face = theme.get(f"{group}:{key}")
        if face:
            return face
    return None


class _FontResolver:
    def __init__(self, styles_root, theme_root):
        self.styles = {}
        if styles_root is not None:
            for style in styles_root.findall("w:style", NS):
                self.styles[style.get(q("styleId"))] = style
        self.default = _doc_default_font(styles_root)
        self.theme = _theme_fonts(theme_root)
        self.unresolved = False

    def _from_style(self, style_id: str) -> str | None:
        seen = set()
        while style_id and style_id not in seen:
            seen.add(style_id)
            style = self.styles.get(style_id)
            if style is None:
                return None
            fonts = style.find("w:rPr/w:rFonts", NS)
            name = _explicit_font(fonts) or _resolve_theme(fonts, self.theme)
            if name:
                return name
            based = style.find("w:basedOn", NS)
            style_id = "" if based is None else based.get(q("val"), "")
        return None

    def run_font(self, run, paragraph) -> str | None:
        for fonts in (
            run.find("w:rPr/w:rFonts", NS),
            paragraph.find("w:pPr/w:rPr/w:rFonts", NS),
        ):
            name = _explicit_font(fonts) or _resolve_theme(fonts, self.theme)
            if name:
                return name
        style = paragraph.find("w:pPr/w:pStyle", NS)
        style_id = "" if style is None else style.get(q("val"), "")
        return self._from_style(style_id) or self.default

    def observe(self, paragraph) -> None:
        for run in paragraph.findall("w:r", NS):
            if run.find("w:t", NS) is None:
                continue
            if self.run_font(run, paragraph) is None:
                self.unresolved = True
                return


def _part_role(name: str) -> str | None:
    lower = name.lower()
    if lower == "word/document.xml":
        return "body"
    if re.fullmatch(r"word/header\d+\.xml", lower):
        return "header"
    if re.fullmatch(r"word/footer\d+\.xml", lower):
        return "footer"
    if lower == "word/footnotes.xml":
        return "footnote"
    if lower == "word/endnotes.xml":
        return "endnote"
    return None


def _element_index(nodes, element) -> int | None:
    """Match the XML node, not the Python proxy id. lxml may recreate proxies."""
    if element is None:
        return None
    for index, node in enumerate(nodes):
        if node == element:
            return index
    return None


def _table_locator(paragraph, tables) -> dict | None:
    cell = next((ancestor for ancestor in paragraph.iterancestors() if ancestor.tag == q("tc")), None)
    if cell is None:
        return None
    row = cell.getparent()
    table = row.getparent() if row is not None else None
    table_index = _element_index(tables, table)
    if table_index is None or row is None:
        return None
    rows = [child for child in table if child.tag == q("tr")]
    cells = [child for child in row if child.tag == q("tc")]
    paragraphs = [child for child in cell if child.tag == q("p")]
    return {
        "table_index": table_index,
        "row_index": _element_index(rows, row) or 0,
        "cell_index": _element_index(cells, cell) or 0,
        "paragraph_in_cell": _element_index(paragraphs, paragraph) or 0,
    }


def _kind(part_role: str, style_name: str, text: str, in_table: bool, index_table: bool) -> str:
    if part_role == "header":
        return "header"
    if part_role == "footer":
        return "footer"
    if part_role in ("footnote", "endnote"):
        return "footnote"
    name = style_name or ""
    compact = re.sub(r"\s+", "", text)
    if "toc" in name.lower() or "目录" in name or compact in ("目次", "目录"):
        return "toc"
    if compact.startswith("注：") or compact.startswith("注:") or "注" in name:
        return "note"
    if "图标题" in name or "图标号" in name:
        return "caption"
    if "表标题" in name or "表标号" in name:
        return "caption"
    if index_table or ("索引" in compact and len(compact) <= 40):
        return "index"
    if in_table:
        return "table"
    return "body"


def _formula_text(node) -> str:
    return "".join(text.text or "" for text in node.findall(f".//{{{MATH}}}t"))


def _complex_formula(node) -> bool:
    markers = ("f", "rad", "sSub", "sSup", "sSubSup", "nary", "func", "limLow", "m", "d", "eqArr")
    return any(local(child) in markers for child in node.iter())


def parse_docx(path, data: bytes) -> tuple[list[dict], list[dict], str]:
    diagnostics = [diag(
        "page_numbers_not_assigned",
        "Word 未渲染，DOCX locator 不写页码。",
        "info",
    )]
    try:
        archive = ZipFile(path)
    except Exception as exc:
        raise ValueError(f"DOCX 无法作为 ZIP 打开：{exc}") from exc
    with archive:
        total = sum(info.file_size for info in archive.infolist())
        if total > MAX_UNCOMPRESSED:
            raise ValueError("DOCX 解压尺寸超过 250MB 限制")
        names = set(archive.namelist())
        if "word/document.xml" not in names:
            raise ValueError("DOCX 缺少 word/document.xml")
        styles_root = parse_xml(archive.read("word/styles.xml")) if "word/styles.xml" in names else None
        numbering_root = parse_xml(archive.read("word/numbering.xml")) if "word/numbering.xml" in names else None
        theme_root = parse_xml(archive.read("word/theme/theme1.xml")) if "word/theme/theme1.xml" in names else None
        numbering = Numbering(styles_root, numbering_root)
        fonts = _FontResolver(styles_root, theme_root)
        style_names = _style_names(styles_root)
        if "word/glossary/document.xml" in names:
            diagnostics.append(diag(
                "glossary_part_not_body",
                "word/glossary 是构建基块，不计入正文证据。",
                "info",
            ))
        evidence: list[dict] = []
        field_counter = 0
        saw_textbox = False
        empty_textbox = False
        saw_page_break = False
        multi_column = False
        toc_field_without_result = False
        real_footnotes = 0
        for part, role in _parts(names):
            root = parse_xml(archive.read(part))
            part_evidence, part_state = _parse_part(
                root, part, role, numbering, fonts, style_names, field_counter,
            )
            evidence.extend(part_evidence)
            field_counter = part_state["field_counter"]
            saw_textbox = saw_textbox or part_state["saw_textbox"]
            empty_textbox = empty_textbox or part_state["empty_textbox"]
            saw_page_break = saw_page_break or part_state["saw_page_break"]
            multi_column = multi_column or part_state["multi_column"]
            toc_field_without_result = toc_field_without_result or part_state["toc_field_without_result"]
            real_footnotes += part_state["real_footnotes"]
            if part_state["revisions"]:
                diagnostics.append(diag(
                    "revisions_present",
                    f"{part} 含修订标记；raw_text 采用接受修订后的可见文字，删除文字未混入。",
                    "info",
                ))
        if saw_textbox and not empty_textbox:
            diagnostics.append(diag("textbox_text_recovered", "文本框中的段落已按独立锚点提取。", "info"))
        if empty_textbox:
            diagnostics.append(diag(
                "textbox_empty",
                "存在文本框但没有提取到文字。",
                "warning",
                "textbox",
                True,
            ))
        if saw_page_break:
            diagnostics.append(diag(
                "cross_page_flow_not_reconstructed",
                "文档含分页符或上次渲染的分页标记，跨页阅读顺序未重建，也不据此编造页码。",
                "warning",
                "cross_page",
                True,
            ))
        if multi_column:
            diagnostics.append(diag(
                "multi_column_reading_order_not_reconstructed",
                "节属性声明了多栏，当前按 XML 顺序提取，未重建栏序。",
                "warning",
                "multi_column",
                True,
            ))
        if fonts.unresolved:
            diagnostics.append(diag(
                "font_unresolved",
                "有可见文字的运行无法从 rFonts、样式或主题解析出字体名。",
                "warning",
                "font",
                True,
            ))
        if numbering.unsupported:
            diagnostics.append(diag(
                "numbering_format_unsupported",
                "部分自动编号格式没有对应的恢复规则：" + "、".join(sorted(set(numbering.unsupported))),
                "warning",
                "numbering",
                True,
            ))
        if toc_field_without_result and not any(block["kind"] == "toc" and block["raw_text"].strip() for block in evidence):
            diagnostics.append(diag(
                "toc_field_not_recovered",
                "存在 TOC 域但没有目录结果文字。",
                "warning",
                "field",
                True,
            ))
        if real_footnotes == 0 and ("word/footnotes.xml" in names or "word/endnotes.xml" in names):
            diagnostics.append(diag(
                "footnote_part_has_separators_only",
                "脚注或尾注部件只有分隔符，没有可提取的注条目。",
                "info",
            ))
        joined = "\n".join(block["raw_text"] for block in evidence)
        return evidence, diagnostics, joined


def _parts(names: set[str]) -> list[tuple[str, str]]:
    ordered = [("word/document.xml", "body")]
    headers = sorted(name for name in names if re.fullmatch(r"word/header\d+\.xml", name.lower()))
    footers = sorted(name for name in names if re.fullmatch(r"word/footer\d+\.xml", name.lower()))
    ordered.extend((name, "header") for name in headers)
    ordered.extend((name, "footer") for name in footers)
    if "word/footnotes.xml" in names:
        ordered.append(("word/footnotes.xml", "footnote"))
    if "word/endnotes.xml" in names:
        ordered.append(("word/endnotes.xml", "endnote"))
    return ordered


def _parse_part(root, part: str, role: str, numbering: Numbering, fonts: _FontResolver, style_names, field_counter: int):
    state = {
        "field_counter": field_counter,
        "saw_textbox": False,
        "empty_textbox": False,
        "saw_page_break": False,
        "multi_column": False,
        "toc_field_without_result": False,
        "real_footnotes": 0,
        "revisions": bool(root.find(".//w:del", NS) is not None or root.find(".//w:ins", NS) is not None),
    }
    for cols in root.findall(".//w:cols", NS):
        if int(cols.get(q("num")) or "1") > 1:
            state["multi_column"] = True
    paragraphs = root.findall(".//w:p", NS)
    tables = list(root.iter(q("tbl")))
    index_tables = _index_tables(paragraphs, tables)
    evidence = []
    recent_text: list[str] = []
    for index, paragraph in enumerate(paragraphs):
        note_id = _note_id(paragraph, role) if role in ("footnote", "endnote") else None
        if role in ("footnote", "endnote") and note_id is None:
            continue
        number = numbering.label(paragraph) if role == "body" else None
        text = visible_text(paragraph)
        fonts.observe(paragraph)
        instructions = field_instructions(paragraph)
        table = _table_locator(paragraph, tables)
        table_index = None if table is None else table["table_index"]
        style = paragraph.find("w:pPr/w:pStyle", NS)
        style_id = "" if style is None else style.get(q("val"), "")
        style_name = style_names.get(style_id, "")
        in_textbox = any(ancestor.tag == q("txbxContent") for ancestor in paragraph.iterancestors())
        if in_textbox:
            state["saw_textbox"] = True
            if not text.strip():
                state["empty_textbox"] = True
        if paragraph.find(".//w:br", NS) is not None:
            for br in paragraph.findall(".//w:br", NS):
                if br.get(q("type")) in ("page", "column"):
                    state["saw_page_break"] = True
        if paragraph.find(".//w:lastRenderedPageBreak", NS) is not None:
            state["saw_page_break"] = True
        formulas = paragraph.findall(f".//{{{MATH}}}oMath")
        has_formula = bool(formulas)
        if not text.strip() and number is None and not instructions and not has_formula and not in_textbox:
            continue
        kind = _kind(role, style_name, text, table is not None, table_index in index_tables)
        if "索引" in re.sub(r"\s+", "", text) and len(re.sub(r"\s+", "", text)) <= 40 and kind not in ("toc", "header", "footer"):
            kind = "index"
        locator = locator_docx(
            anchor_kind="paragraph",
            anchor=f"{part}#p[{index}]",
            part=part,
            paragraph_index=index,
            body_path=body_path(paragraph),
            table=table,
            run_span=run_span(paragraph) or None,
        )
        if instructions:
            locator["field"] = {"field_index": state["field_counter"], "instrs": instructions}
            state["field_counter"] += 1
        block = blank_evidence(kind, text, locator)
        derived = derived_fields(text, number)
        if derived:
            block["derived"] = derived
        if instructions and not text.strip():
            if any("TOC" in item.upper() for item in instructions):
                state["toc_field_without_result"] = True
                block["diagnostics"].append(diag("toc_field_result_elsewhere", "TOC 域本段没有结果文字。", "info"))
            else:
                block["diagnostics"].append(diag(
                    "field_result_missing",
                    "域没有可见结果：" + "；".join(instructions)[:180],
                    "warning",
                    "field",
                    True,
                ))
        elif instructions:
            block["diagnostics"].append(diag(
                "field_result_recovered",
                "域代码已记入 locator.field，raw_text 只保留可见结果。",
                "info",
            ))
        if has_formula:
            formula_text = " ".join(piece for piece in (_formula_text(node) for node in formulas) if piece).strip()
            if formula_text and not text.strip():
                block["raw_text"] = formula_text
                block["kind"] = "formula"
            else:
                block["kind"] = "formula" if not text.strip() else block["kind"]
            if any(_complex_formula(node) for node in formulas) or not formula_text:
                block["diagnostics"].append(diag(
                    "formula_not_fully_recovered",
                    "公式结构（分数、上下标或矩阵）未还原为可复核的版式，只保留了能读到的 m:t 文字。",
                    "warning",
                    "formula",
                    True,
                ))
        if in_textbox:
            block["diagnostics"].append(diag("textbox_paragraph", "该段位于文本框。", "info"))
        refs = [node.get(q("id")) for node in paragraph.findall(".//w:footnoteReference", NS)]
        refs = [item for item in refs if item]
        if refs:
            block["_footnote_refs"] = refs
        endrefs = [node.get(q("id")) for node in paragraph.findall(".//w:endnoteReference", NS)]
        endrefs = [item for item in endrefs if item]
        if endrefs:
            block["_endnote_refs"] = endrefs
        if role == "footnote" and note_id:
            block["_footnote_id"] = note_id
            state["real_footnotes"] += 1
        if role == "endnote" and note_id:
            block["_endnote_id"] = note_id
            state["real_footnotes"] += 1
        if text.strip():
            recent_text.append(text)
        evidence.append(block)
        if kind == "note":
            block["relationships"].append({
                "type": "note_of",
                "target_evidence_id": "",
                "detail": "注指向其前方证据",
                "_previous": True,
            })

    shapes = [
        node for node in root.iter()
        if node.tag in (q("drawing"), q("pict")) and node.find(".//w:txbxContent", NS) is None
    ]
    for shape_index, shape in enumerate(shapes):
        label = shape_label(shape)
        locator = locator_docx(
            anchor_kind="shape",
            anchor=f"{part}#shape[{shape_index}]",
            part=part,
            body_path=body_path(shape),
            shape_index=shape_index,
        )
        block = blank_evidence("figure", label, locator)
        block["diagnostics"].append(diag(
            "figure_visual_not_recovered",
            "图式只保存了名称或替代文本，没有恢复绘制内容或图像字节。",
            "warning",
            "figure",
            True,
        ))
        block["_order"] = _tree_index(root, shape)
        evidence.append(block)
    for block in evidence:
        if "_order" not in block and block["locator"].get("paragraph_index") is not None:
            block["_order"] = block["locator"]["paragraph_index"]
    evidence.sort(key=lambda block: block.get("_order", 0))
    for block in evidence:
        block.pop("_order", None)
    return evidence, state


def _tree_index(root, target) -> int:
    for index, node in enumerate(root.iter()):
        if node is target:
            return index
    return 0


def _index_tables(paragraphs, tables) -> set[int]:
    found = set()
    recent: list[str] = []
    seen = set()
    for paragraph in paragraphs:
        cell = next((ancestor for ancestor in paragraph.iterancestors() if ancestor.tag == q("tc")), None)
        text = visible_text(paragraph).strip()
        if cell is None:
            if text:
                recent.append(text)
                recent = recent[-4:]
            continue
        marker = _element_index(tables, cell.getparent().getparent())
        if marker is None or marker in seen:
            continue
        seen.add(marker)
        if any("索引" in item for item in recent):
            found.add(marker)
    return found


def _note_id(paragraph, role: str) -> str | None:
    tag = q("footnote" if role == "footnote" else "endnote")
    for ancestor in paragraph.iterancestors():
        if ancestor.tag != tag:
            continue
        if ancestor.get(q("type")) in ("separator", "continuationSeparator", "continuationNotice"):
            return None
        return ancestor.get(q("id"), "")
    return None


def link_notes(evidence: list[dict]) -> None:
    footnotes = {block.get("_footnote_id"): block for block in evidence if block.get("_footnote_id")}
    endnotes = {block.get("_endnote_id"): block for block in evidence if block.get("_endnote_id")}
    previous_id = ""
    for block in evidence:
        kept = []
        for relation in block["relationships"]:
            if relation.pop("_previous", False):
                if previous_id:
                    relation["target_evidence_id"] = previous_id
                    kept.append(relation)
                continue
            kept.append(relation)
        block["relationships"] = kept
        for ref in block.pop("_footnote_refs", []):
            target = footnotes.get(ref)
            if target is None:
                block["diagnostics"].append(diag(
                    "footnote_target_missing",
                    f"脚注引用 {ref} 没有对应条目。",
                    "warning",
                    "footnote",
                    True,
                ))
                continue
            block["relationships"].append({
                "type": "footnote_of",
                "target_evidence_id": target["evidence_id"],
                "detail": f"footnote id {ref}",
            })
            target["relationships"].append({
                "type": "footnote_of",
                "target_evidence_id": block["evidence_id"],
                "detail": f"footnote id {ref}",
            })
        for ref in block.pop("_endnote_refs", []):
            target = endnotes.get(ref)
            if target is None:
                block["diagnostics"].append(diag(
                    "endnote_target_missing",
                    f"尾注引用 {ref} 没有对应条目。",
                    "warning",
                    "footnote",
                    True,
                ))
                continue
            block["relationships"].append({
                "type": "endnote_of",
                "target_evidence_id": target["evidence_id"],
                "detail": f"endnote id {ref}",
            })
        block.pop("_footnote_id", None)
        block.pop("_endnote_id", None)
        if block["evidence_id"]:
            previous_id = block["evidence_id"]
