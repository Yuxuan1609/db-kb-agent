"""Visible OOXML text. Field codes and deleted runs are not part of the visible text."""

from __future__ import annotations

from lxml import etree as E

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W}


def q(name: str) -> str:
    return f"{{{W}}}{name}"


def xml_parser():
    return E.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


def parse_xml(data: bytes):
    return E.fromstring(data, xml_parser())


def local(element) -> str:
    return E.QName(element).localname


def _skipped(element) -> bool:
    return element.tag in (q("del"), q("txbxContent"))


def visible_text(paragraph) -> str:
    """Text a reader sees in the accepted view of one paragraph, excluding nested text boxes."""
    parts: list[str] = []

    def walk(node) -> None:
        for child in node:
            if _skipped(child) or child.tag == q("p"):
                continue
            if child.tag == q("instrText"):
                continue
            if child.tag == q("t"):
                parts.append(child.text or "")
            elif child.tag == q("tab"):
                parts.append("\t")
            elif child.tag in (q("br"), q("cr")):
                parts.append("\n")
            else:
                walk(child)

    walk(paragraph)
    return "".join(parts)


def field_instructions(paragraph) -> list[str]:
    values = []
    for node in paragraph.findall(".//w:instrText", NS):
        if any(ancestor.tag == q("txbxContent") for ancestor in node.iterancestors()):
            continue
        text = "".join(node.itertext()).strip()
        if text:
            values.append(text)
    for node in paragraph.findall(".//w:fldSimple", NS):
        instr = node.get(q("instr"), "").strip()
        if instr:
            values.append(instr)
    return values


def run_span(paragraph) -> list[int]:
    indexes = []
    for index, run in enumerate(paragraph.findall(".//w:r", NS)):
        if any(ancestor.tag in (q("del"), q("txbxContent")) for ancestor in run.iterancestors()):
            continue
        if run.find(".//w:t", NS) is not None or run.find("w:tab", NS) is not None:
            indexes.append(index)
    return indexes


def body_path(element) -> str:
    parts = []
    current = element
    while current is not None and local(current) not in ("document", "hdr", "ftr", "footnotes", "endnotes"):
        parent = current.getparent()
        if parent is None:
            break
        same = [child for child in parent if child.tag == current.tag]
        parts.append(f"{local(current)}[{same.index(current)}]")
        current = parent
    return "/".join(reversed(parts))


def shape_label(element) -> str:
    for node in element.iter():
        if local(node) == "docPr":
            return node.get("descr") or node.get("name") or ""
        if local(node) == "shape":
            return node.get("alt") or node.get("id") or ""
    return ""
