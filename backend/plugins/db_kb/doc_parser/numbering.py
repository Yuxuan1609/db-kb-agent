"""Recover OOXML automatic numbering without writing the label back into raw text."""

from __future__ import annotations

from lxml import etree as E

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W}


def q(name: str) -> str:
    return f"{{{W}}}{name}"


def _val(node, path: str, default: str = "") -> str:
    found = node.find(path, NS) if node is not None else None
    if found is None:
        return default
    return found.get(q("val"), default)


def _letters(value: int) -> str:
    if value <= 0:
        return str(value)
    chars = []
    while value:
        value, remainder = divmod(value - 1, 26)
        chars.append(chr(97 + remainder))
    return "".join(reversed(chars))


def _roman(value: int) -> str:
    if value <= 0 or value >= 4000:
        return str(value)
    pairs = (
        (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"),
        (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
        (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
    )
    out = []
    current = value
    for number, glyph in pairs:
        while current >= number:
            out.append(glyph)
            current -= number
    return "".join(out)


def _chinese(value: int) -> str:
    digits = "零一二三四五六七八九"
    if value <= 0:
        return str(value)
    if value < 10:
        return digits[value]
    if value < 20:
        return "十" + (digits[value % 10] if value % 10 else "")
    if value < 100:
        tens, ones = divmod(value, 10)
        return digits[tens] + "十" + (digits[ones] if ones else "")
    return str(value)


def format_number(fmt: str, value: int) -> str | None:
    if fmt in ("", "none"):
        return ""
    if fmt == "decimal":
        return str(value)
    if fmt == "decimalZero":
        return f"{value:02d}" if value < 100 else str(value)
    if fmt == "upperLetter":
        return _letters(value).upper()
    if fmt == "lowerLetter":
        return _letters(value)
    if fmt == "upperRoman":
        return _roman(value).upper()
    if fmt == "lowerRoman":
        return _roman(value)
    if fmt == "bullet":
        return ""
    if fmt in ("chineseCounting", "chineseCountingThousand", "japaneseCounting", "ideographDigital", "taiwaneseCounting"):
        return _chinese(value)
    if fmt in ("ordinal", "cardinalText", "ordinalText"):
        return str(value)
    return None


class Numbering:
    """Word numbering engine. Counters advance in call order, which must be document order."""

    def __init__(self, styles_root, numbering_root):
        self.styles = {}
        self.nums: dict[str, str] = {}
        self.levels: dict[tuple[str, int], object] = {}
        self.overrides: dict[tuple[str, int], object] = {}
        self.counts: dict[str, dict[int, int]] = {}
        self.unsupported: list[str] = []
        if styles_root is not None:
            for style in styles_root.findall("w:style", NS):
                self.styles[style.get(q("styleId"))] = style
        if numbering_root is None:
            return
        for abstract in numbering_root.findall("w:abstractNum", NS):
            abstract_id = abstract.get(q("abstractNumId"))
            for level in abstract.findall("w:lvl", NS):
                self.levels[(abstract_id, int(level.get(q("ilvl"))))] = level
        for num in numbering_root.findall("w:num", NS):
            num_id = num.get(q("numId"))
            self.nums[num_id] = _val(num, "w:abstractNumId")
            for override in num.findall("w:lvlOverride", NS):
                ilvl = int(override.get(q("ilvl")))
                level = override.find("w:lvl", NS)
                if level is not None:
                    self.overrides[(num_id, ilvl)] = level
                elif override.find("w:startOverride", NS) is not None:
                    self.overrides[(num_id, ilvl)] = override

    def _style_chain(self, paragraph):
        style_id = _val(paragraph, "w:pPr/w:pStyle")
        seen = set()
        chain = []
        while style_id and style_id not in seen and style_id in self.styles:
            seen.add(style_id)
            style = self.styles[style_id]
            chain.append((style_id, style))
            style_id = _val(style, "w:basedOn")
        return chain

    def resolve(self, paragraph):
        nodes = [("paragraph", paragraph)] + [(style_id, style) for style_id, style in self._style_chain(paragraph)]
        num_id = ""
        ilvl = ""
        style_id = None
        for name, node in nodes:
            if not num_id:
                found = _val(node, "w:pPr/w:numPr/w:numId")
                if found:
                    num_id = found
                    if name != "paragraph":
                        style_id = name
            if not ilvl:
                found = _val(node, "w:pPr/w:numPr/w:ilvl")
                if found != "":
                    ilvl = found
                    if style_id is None and name != "paragraph":
                        style_id = name
        if not num_id or num_id == "0" or num_id not in self.nums:
            return None
        return num_id, int(ilvl or "0"), style_id

    def _definition(self, num_id: str, ilvl: int, abstract_id: str):
        return self.overrides.get((num_id, ilvl)) or self.levels.get((abstract_id, ilvl))

    def _start(self, definition) -> int:
        override = _val(definition, "w:startOverride")
        if override:
            return int(override)
        return int(_val(definition, "w:start", "1") or "1")

    def _level_value(self, abstract_id: str, level: int, counts: dict[int, int]) -> tuple[str, str]:
        definition = self.levels.get((abstract_id, level))
        fmt = _val(definition, "w:numFmt", "decimal") if definition is not None else "decimal"
        if level in counts:
            value = counts[level]
        else:
            value = self._start(definition) if definition is not None else 1
        rendered = format_number(fmt, value)
        if rendered is None:
            self.unsupported.append(fmt)
            rendered = str(value)
        return rendered, fmt

    def label(self, paragraph) -> dict | None:
        resolved = self.resolve(paragraph)
        if resolved is None:
            return None
        num_id, ilvl, style_id = resolved
        abstract_id = self.nums.get(num_id, "")
        definition = self._definition(num_id, ilvl, abstract_id)
        if definition is None:
            self.unsupported.append(f"missing:{num_id}:{ilvl}")
            return None
        counts = self.counts.setdefault(num_id, {})
        start = self._start(definition)
        counts[ilvl] = start if ilvl not in counts else counts[ilvl] + 1
        for key in list(counts):
            if key > ilvl:
                del counts[key]
        lvl_text = _val(definition, "w:lvlText")
        fmt = _val(definition, "w:numFmt", "decimal")
        rendered_parts = []
        index = 0
        while index < len(lvl_text):
            if lvl_text[index] == "%" and index + 1 < len(lvl_text) and lvl_text[index + 1] in "123456789":
                level = int(lvl_text[index + 1]) - 1
                text, _level_fmt = self._level_value(abstract_id, level, counts)
                rendered_parts.append(text)
                index += 2
            else:
                rendered_parts.append(lvl_text[index])
                index += 1
        label = "".join(rendered_parts)
        if fmt == "bullet" and not label.strip():
            label = lvl_text
        if not label.strip():
            return None
        return {
            "number_label": label,
            "number_source": {
                "method": "ooxml_numbering",
                "part": "word/numbering.xml",
                "num_id": num_id,
                "ilvl": ilvl,
                "abstract_num_id": abstract_id,
                "num_fmt": fmt,
                "lvl_text": lvl_text,
                "style_id": style_id,
                "detail": "编号由 word/numbering.xml 的 numPr 计数恢复，未写回 raw_text。",
            },
        }
