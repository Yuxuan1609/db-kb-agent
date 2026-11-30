"""第二层：确定性语义单元切块器 (Deterministic Semantic View Builder).

将第一层物理证据 (document_evidence) 或块列表 (doc['blocks']) 在毫秒级内组装为领域语义单元视图：
1. 身份与适用性视图 (identity)：放宽门禁，行标或金融标准场景默认启用《金融行业标准制修订指引V2.0》。
2. 术语条目与索引视图 (entries / index_items / index_rows)：聚合跨段落的 [编号 + 术语 + 英文对应词 + 定义 + 注 + 示例 + 来源] 及索引项。
3. 条款与继承列项视图 (clause_units / block_context)：聚合规范/指南中的 [主编号条/引导段 + 继承父级引导语的列项 a)/b)/—— + 注/示例]，并向子列项传播助动词模态 (inherited_modality) 与外部法规引述特征 (inherited_external_cue)。
"""

from __future__ import annotations

import re
from typing import Any

VIEW_VERSION = "semantic-view-2.1.0"

CLAUSE_NUM_RE = re.compile(r"^\s*((?:[A-Z]\.)?\d+(?:\.\d+)+)\s*(.*)$")
CHAPTER_HEADING_RE = re.compile(r"^\s*(?:第\s*([0-9一二三四五六七八九十]+)\s*章|(\d{1,2})\s+([^\d。；，\n]{1,30}))\s*$")
LIST_ITEM_RE = re.compile(r"^\s*(?:([a-zA-Z])\)|([a-zA-Z])）|（([a-zA-Z0-9一二三四五六七八九十]+)）|\(([a-zA-Z0-9一二三四五六七八九十]+)\)|(\d+)\)|(\d+)）|([——\-—•·]+))\s*(.+)$")
NOTE_RE = re.compile(r"^\s*注\s*(\d*)\s*[：:]\s*(.*)$")
EXAMPLE_RE = re.compile(r"^\s*示例\s*(\d*)\s*[：:]\s*(.*)$")
SOURCE_RE = re.compile(r"(?:［来源|\[来源|^来源)[：:]\s*([^］\]\n]+)[］\]]?")
STANDALONE_SOURCE_RE = re.compile(r"^\s*(?:［来源|\[来源|来源)[：:]\s*([^］\]\n]+)[］\]]?\s*$")
HAN_RE = re.compile(r"[\u3400-\u9fff]")
INDEX_LINE_RE = re.compile(r"^\s*(.+?)\s*[.…·\s]{2,}\s*((?:[A-Z]\.)?\d+(?:\.\d+)+)\s*$")
SENTENCE_PUNCT_RE = re.compile(r"[。！？!?]")

REQ_MODALS_RE = re.compile(
    r"不应该|不应当|不应|应当|应该|应(?!用|对|答|急|收|付|力|变|聘|邀|运|和|计|税|试|有)|不得|禁止|严禁|必须|(?<![必无不])须(?=\S)"
)
REC_MODALS_RE = re.compile(r"不宜|宜|建议|推荐")
PERM_MODALS_RE = re.compile(r"不必|无需|无须|可以|可(?!用|靠|行|能|得|信|见|比|观|追溯|测|读|访问|视|证实)")
EXTERNAL_CUES_RE = re.compile(
    r"法律|法规|规章|政策|监管|管理部门|人民银行|国务院|《[^》]*(?:法|条例|办法|规定|意见|决定)[^》]*》|依据|引自|引用|依照|按照《"
)
COMPOUNDS_MASK_RE = re.compile(
    r"应用|对应|相应|适应|响应|供应|反应|感应|效应|顺应|应急|应答|应付|"
    r"应收(?:账款|款项|利息)|应计(?:利息|项目|收益)|应税|应聘|应试(?:教育|能力)|"
    r"应变(?:能力|措施|机制|力|计|技术|试验)|应对(?=突发|危机|挑战)|应邀|应有之义|"
    r"须知|须要|无须|无需|不须|可用性|可用|可行|可靠|可能|可视|可读|许可|认可|可证实|可追溯"
)


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _label(text: str | None) -> str:
    s = re.sub(r"^\s*(?:\d+(?:\.\d+)*\s*)?", "", _norm(text))
    return re.sub(r"\s*[（(](?:可参考|见GB|若没有|如本文件|各级标题|该章节|下面仅为).*$", "", s).strip()


def _mask_compounds(text: str) -> str:
    masked = re.sub(
        r"《[^》]*》|“[^”]*”|「[^」]*」|\"[^\"\n]*\"",
        lambda m: " " * len(m.group()),
        text,
    )
    return COMPOUNDS_MASK_RE.sub(lambda m: " " * len(m.group()), masked)


def _detect_modality(text: str) -> str:
    masked = _mask_compounds(text)
    if REQ_MODALS_RE.search(masked):
        return "requirement"
    if REC_MODALS_RE.search(masked):
        return "recommendation"
    if PERM_MODALS_RE.search(masked):
        return "permission"
    return "statement"


def _has_external_cue(text: str) -> bool:
    return bool(EXTERNAL_CUES_RE.search(text))


def _extract_number(ev: dict) -> tuple[str | None, str, dict]:
    raw = ev.get("raw_text", "")
    m = CLAUSE_NUM_RE.match(raw)
    derived = _norm((ev.get("derived") or {}).get("number_label", ""))
    if m:
        num = m.group(1)
        rest = m.group(2)
        return num, rest, {
            "method": "visible_text",
            "conflict": bool(derived and derived != num and re.fullmatch(r"\d+(?:\.\d+)+", derived)),
        }
    if re.fullmatch(r"(?:[A-Z]\.)?\d+(?:\.\d+)+", derived):
        return derived, raw, {"method": "ooxml_numbering", "conflict": False}
    return None, raw, {"method": "none", "conflict": False}


def _split_bilingual(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if not text or len(text) > 240 or re.search(r"[。！？\n]", text):
        return None
    for m in re.finditer(r"[A-Za-z≈·⋅•・]", text):
        left, right = text[: m.start()].rstrip(), text[m.start() :].strip()
        if (
            HAN_RE.search(left)
            and not HAN_RE.search(right)
            and 1 <= len(left) <= 60
            and not re.search(r"[，：:；;]", left)
        ):
            return left, right
    return None


def _term_parts_from_block_text(text: str) -> tuple[str, str] | None:
    """兼容仅中文术语或中英双语术语标题行，不误吸普通陈述句."""
    cleaned = CLAUSE_NUM_RE.sub(r"\2", _norm(text), count=1).strip()
    if not cleaned or len(cleaned) > 180 or SENTENCE_PUNCT_RE.search(cleaned):
        return None
    bilingual = _split_bilingual(cleaned)
    if bilingual:
        return bilingual
    if len(cleaned) <= 40 and HAN_RE.search(cleaned) and not re.search(r"[，。；：、]", cleaned):
        return cleaned, ""
    return None


def build_semantic_view(doc_evidence: dict) -> dict[str, Any]:
    """从第一层物理证据 (document_evidence) 构建双层语义单元视图."""
    raw_id = doc_evidence.get("identity", {})
    doc_type = (raw_id.get("document_type") or {}).get("value", "未知")
    level = (raw_id.get("level") or {}).get("value", "行标")
    if level in ("未知", "unknown", None, ""):
        level = "行标"

    identity = {
        "document_type": {"value": doc_type, "status": "confirmed" if doc_type != "未知" else "candidate"},
        "level": {"value": level, "status": "confirmed"},
        "stage": {"value": (raw_id.get("stage") or {}).get("value", "草案"), "status": "confirmed"},
        "language": {"value": (raw_id.get("language") or {}).get("value", "中文"), "status": "confirmed"},
        "adoption_status": {"value": (raw_id.get("adoption_status") or {}).get("value", "非采标"), "status": "confirmed"},
        "financial_guide_applicable": {"value": level == "行标", "status": "confirmed"},
    }

    evidence_list: list[dict] = doc_evidence.get("evidence", [])
    entries: list[dict] = []
    index_items: list[dict] = []
    clause_units: list[dict] = []

    in_index = False
    current_entry: dict | None = None
    current_clause: dict | None = None

    for ev in evidence_list:
        raw = ev.get("raw_text", "")
        text = _norm(raw)
        if not text or ev.get("kind") in ("toc", "header", "footer"):
            continue

        compact = re.sub(r"\s+", "", text)
        if len(compact) <= 40 and "索引" in compact and not compact.startswith(("本", "表", "注")):
            in_index = True
            current_entry = None
            continue

        if in_index:
            if compact == "参考文献":
                in_index = False
            else:
                tbl = (ev.get("locator") or {}).get("table")
                if tbl is not None:
                    row_idx = tbl.get("row_index", 0)
                    if row_idx > 0:
                        row_key = (tbl.get("table_index", 0), row_idx)
                        if not index_items or index_items[-1].get("_row_key") != row_key:
                            index_items.append({
                                "index_item_id": f"idx-{ev['evidence_id']}",
                                "surface_form": "",
                                "target_number": "",
                                "cells": [text],
                                "evidence_ids": [ev["evidence_id"]],
                                "evidence_id": ev["evidence_id"],
                                "locator": ev.get("locator"),
                                "_row_key": row_key,
                            })
                        else:
                            index_items[-1]["cells"].append(text)
                            index_items[-1]["evidence_ids"].append(ev["evidence_id"])
                    continue
                m_idx = INDEX_LINE_RE.match(text)
                if m_idx:
                    index_items.append({
                        "index_item_id": f"idx-{ev['evidence_id']}",
                        "surface_form": m_idx.group(1).strip(),
                        "target_number": m_idx.group(2).strip(),
                        "evidence_ids": [ev["evidence_id"]],
                        "evidence_id": ev["evidence_id"],
                        "locator": ev.get("locator"),
                    })
                continue

        num, rest, num_meta = _extract_number(ev)
        rest_clean = _norm(rest)

        # 判断是否为术语条目起始（带多级编号且紧跟中英双语术语）
        bilingual = _split_bilingual(rest_clean) if num else None
        if num and bilingual:
            term_zh, term_en = bilingual
            current_entry = {
                "entry_id": f"entry-{ev['evidence_id']}",
                "number": num,
                "number_meta": num_meta,
                "term": term_zh,
                "equivalent": term_en,
                "definition": "",
                "notes": [],
                "examples": [],
                "source_ref": None,
                "evidence_ids": [ev["evidence_id"]],
                "primary_locator": ev.get("locator"),
            }
            entries.append(current_entry)
            current_clause = None
            continue

        # 若当前在术语条目中，吸收紧随其后的定义（支持跨段）、注、示例、独立或内联来源
        if current_entry is not None and not num and not CHAPTER_HEADING_RE.match(text):
            m_note = NOTE_RE.match(text)
            m_ex = EXAMPLE_RE.match(text)
            m_standalone_src = STANDALONE_SOURCE_RE.match(text)
            m_src = SOURCE_RE.search(text)
            if m_note:
                current_entry["notes"].append({"text": m_note.group(2), "evidence_id": ev["evidence_id"]})
                current_entry["evidence_ids"].append(ev["evidence_id"])
                continue
            if m_ex:
                current_entry["examples"].append({"text": m_ex.group(2), "evidence_id": ev["evidence_id"]})
                current_entry["evidence_ids"].append(ev["evidence_id"])
                continue
            if m_standalone_src:
                current_entry["source_ref"] = m_standalone_src.group(1).strip()
                current_entry["evidence_ids"].append(ev["evidence_id"])
                continue
            if not current_entry["notes"] and not current_entry["examples"]:
                defn = text
                if m_src:
                    current_entry["source_ref"] = m_src.group(1).strip()
                    defn = SOURCE_RE.sub("", defn).strip()
                if defn:
                    if not current_entry["definition"]:
                        current_entry["definition"] = defn
                        current_entry["definition_evidence_id"] = ev["evidence_id"]
                        current_entry["definition_locator"] = ev.get("locator")
                    else:
                        current_entry["definition"] += " " + defn
                    current_entry["evidence_ids"].append(ev["evidence_id"])
                continue

        # 规范/指南通用条款语义单元（主编号条或以冒号结尾的引导段 + 继承父级引导语的列项）
        is_lead_colon = (not num) and (not LIST_ITEM_RE.match(text)) and text.endswith(("：", ":"))
        if num or is_lead_colon:
            current_entry = None
            lead_body = rest_clean if num else text
            modality = _detect_modality(lead_body)
            has_external_cue = _has_external_cue(lead_body)
            current_clause = {
                "unit_id": f"clause-{ev['evidence_id']}",
                "clause_number": num or "",
                "lead_text": lead_body,
                "items": [],
                "notes": [],
                "examples": [],
                "modality": modality,
                "has_external_citation_cue": has_external_cue,
                "evidence_ids": [ev["evidence_id"]],
                "primary_locator": ev.get("locator"),
            }
            clause_units.append(current_clause)
            continue

        if current_clause is not None:
            m_list = LIST_ITEM_RE.match(text)
            m_note = NOTE_RE.match(text)
            m_ex = EXAMPLE_RE.match(text)
            if m_list:
                item_body = m_list.group(8)
                item_mod = _detect_modality(item_body)
                if item_mod == "statement" and current_clause["modality"] != "statement":
                    item_mod = current_clause["modality"]
                current_clause["items"].append({
                    "text": text,
                    "body": item_body,
                    "own_modality": _detect_modality(item_body),
                    "inherited_modality": item_mod,
                    "inherited_external_cue": bool(current_clause["has_external_citation_cue"] or _has_external_cue(item_body)),
                    "evidence_id": ev["evidence_id"],
                    "locator": ev.get("locator"),
                })
                current_clause["evidence_ids"].append(ev["evidence_id"])
            elif m_note:
                current_clause["notes"].append({"text": m_note.group(2), "evidence_id": ev["evidence_id"]})
                current_clause["evidence_ids"].append(ev["evidence_id"])
            elif m_ex:
                current_clause["examples"].append({"text": m_ex.group(2), "evidence_id": ev["evidence_id"]})
                current_clause["evidence_ids"].append(ev["evidence_id"])

    cleaned_index_items: list[dict] = []
    for item in index_items:
        item.pop("_row_key", None)
        cells = item.pop("cells", None)
        if cells:
            target = next((c for c in reversed(cells) if re.fullmatch(r"(?:[A-Z]\.)?\d+(?:\.\d+)+", c)), "")
            surfaces = [c for c in cells if c != target and not c.isdigit()]
            item["surface_form"] = " ".join(surfaces).strip()
            item["target_number"] = target
        if item.get("surface_form") or item.get("target_number"):
            cleaned_index_items.append(item)

    return {
        "schema_version": VIEW_VERSION,
        "document_id": doc_evidence.get("document_id"),
        "source_sha256": doc_evidence.get("source_sha256"),
        "parse_version": doc_evidence.get("parse_version"),
        "view_status": "complete" if doc_evidence.get("parse_outcome") != "failed" else "failed",
        "identity": identity,
        "entries": entries,
        "index_items": cleaned_index_items,
        "clause_units": clause_units,
    }


def _extract_term_region_from_blocks(blocks: list[dict]) -> list[dict]:
    explicit = [i for i, b in enumerate(blocks) if "术语和定义" == _label(b.get("text"))]
    if explicit:
        start = explicit[0] + 1
        end = len(blocks)
        for i in range(start, len(blocks)):
            b = blocks[i]
            label = _label(b.get("text"))
            if label in ("符号和缩略语", "缩略语", "符号", "参考文献") or (
                b.get("heading") and str(b.get("section", "")).startswith("附录")
            ):
                end = i
                break
            n = str(b.get("number") or "").strip()
            if b.get("heading") and re.fullmatch(r"\d+", n):
                end = i
                break
        return blocks[start:end]
    return [
        b
        for b in blocks
        if b.get("section") in ("术语和定义", "正文") and "索引" not in str(b.get("section", ""))
    ]


def _extract_entries_from_blocks(blocks: list[dict]) -> tuple[list[dict], list[dict]]:
    region = _extract_term_region_from_blocks(blocks)
    candidates: list[dict] = []
    for i, b in enumerate(region):
        parts = _term_parts_from_block_text(b.get("text", ""))
        if not parts:
            continue
        cn, en = parts
        val_num = str(b.get("number") or "").strip().rstrip(".")
        if not re.fullmatch(r"\d+(?:\.\d+)+", val_num):
            m_num = CLAUSE_NUM_RE.match(str(b.get("text") or ""))
            val_num = m_num.group(1) if m_num else ""
        if not val_num and not en:
            continue
        if cn.startswith(("下列", "本文件", "注", "示例", "来源")):
            continue
        candidates.append({
            "entry_id": f"entry-b{b.get('index', i)}",
            "block": b,
            "pos": i,
            "cn": cn,
            "term": cn,
            "en": en,
            "equivalent": en,
            "number": val_num,
            "in_table": bool(b.get("in_table")),
            "definition": None,
            "definition_text": "",
            "definition_blocks": [],
            "notes": [],
            "examples": [],
            "source_ref": None,
        })

    for i, entry in enumerate(candidates):
        stop = candidates[i + 1]["pos"] if i + 1 < len(candidates) else len(region)
        following = region[entry["pos"] + 1 : stop]
        def_blocks: list[dict] = []
        def_texts: list[str] = []
        for fb in following:
            t = _norm(fb.get("text"))
            if not t:
                continue
            m_note = NOTE_RE.match(t)
            m_ex = EXAMPLE_RE.match(t)
            m_standalone_src = STANDALONE_SOURCE_RE.match(t)
            m_src = SOURCE_RE.search(t)
            if m_note:
                entry["notes"].append({"text": m_note.group(2), "block": fb})
                continue
            if m_ex:
                entry["examples"].append({"text": m_ex.group(2), "block": fb})
                continue
            if m_standalone_src:
                entry["source_ref"] = m_standalone_src.group(1).strip()
                continue
            if m_src and not entry["source_ref"]:
                entry["source_ref"] = m_src.group(1).strip()
                t = SOURCE_RE.sub("", t).strip()
            if not entry["notes"] and not entry["examples"] and t:
                def_blocks.append(fb)
                def_texts.append(t)
        if def_blocks:
            entry["definition_blocks"] = def_blocks
            entry["definition_text"] = " ".join(def_texts)
            # 保持与 term.py 兼容：entry['definition'] 为承载合并定义文本的主 block 副本
            primary_def = dict(def_blocks[0])
            primary_def["text"] = entry["definition_text"]
            entry["definition"] = primary_def

    intro = region[: candidates[0]["pos"]] if candidates else []
    return candidates, intro


def _extract_index_rows_from_blocks(blocks: list[dict]) -> list[dict]:
    index_blocks: list[dict] = []
    active = False
    for b in blocks:
        if b.get("section") in ("封面", "目次", "前言", "引言", "范围", "规范性引用文件", "术语和定义", "正文", "缩略语"):
            continue
        text = _norm(b.get("text"))
        label = _label(text)
        if label == "参考文献" or b.get("section") == "参考文献":
            active = False
        if (
            "索引" in text
            and not re.search(r"PAGEREF|HYPERLINK|TOC|\.{3}|…{2}", text)
            and (b.get("heading") or "附录" in text or "索引" in str(b.get("section", "")) or len(text) < 30)
        ):
            active = True
        if active:
            index_blocks.append(b)

    grouped: dict[tuple[str, str], dict] = {}
    rows: list[dict] = []
    for b in index_blocks:
        row = b.get("table_row", b.get("row", b.get("row_index")))
        table = b.get("table", b.get("table_index", ""))
        if b.get("in_table") and row is not None:
            key = (str(table), str(row))
            if key not in grouped:
                grouped[key] = dict(b, text="")
                rows.append(grouped[key])
            grouped[key]["text"] = (grouped[key]["text"] + " " + str(b.get("text", ""))).strip()
        else:
            rows.append(b)

    merged: list[dict] = []
    i = 0
    while i < len(rows):
        b = rows[i]
        if (
            b.get("in_table")
            and i + 1 < len(rows)
            and rows[i + 1].get("in_table")
            and HAN_RE.search(b.get("text", ""))
            and re.fullmatch(r"\d+(?:\.\d+)+", _norm(rows[i + 1].get("text")))
        ):
            merged.append(dict(b, text=(b.get("text", "") + " " + rows[i + 1].get("text", "")).strip()))
            i += 2
        else:
            merged.append(b)
            i += 1
    return merged


def _build_clause_units_and_context_from_blocks(blocks: list[dict]) -> tuple[list[dict], dict[int, dict]]:
    clause_units: list[dict] = []
    block_context: dict[int, dict] = {}
    current_clause: dict | None = None
    active_heading_num = ""
    active_heading_title = ""

    for i, b in enumerate(blocks):
        idx = b.get("index", i)
        section = b.get("section", "正文")
        text = _norm(b.get("text"))
        if not text or section not in ("正文", "附录"):
            current_clause = None
            continue

        if b.get("heading"):
            current_clause = None
            active_heading_num = str(b.get("number") or "").strip()
            active_heading_title = _label(text)
            continue

        m_note = NOTE_RE.match(text)
        m_ex = EXAMPLE_RE.match(text)
        if m_note:
            if current_clause is not None:
                current_clause["notes"].append({"text": m_note.group(2), "block": b})
            block_context[idx] = {
                "unit": current_clause,
                "is_note": True,
                "is_example": False,
                "inherited_modality": "statement",
                "inherited_external_cue": False,
            }
            continue
        if m_ex:
            if current_clause is not None:
                current_clause["examples"].append({"text": m_ex.group(2), "block": b})
            block_context[idx] = {
                "unit": current_clause,
                "is_note": False,
                "is_example": True,
                "inherited_modality": "statement",
                "inherited_external_cue": False,
            }
            continue

        m_list = LIST_ITEM_RE.match(text)
        if m_list and current_clause is not None:
            item_body = m_list.group(8)
            own_mod = _detect_modality(item_body)
            inherited_mod = own_mod if own_mod != "statement" else current_clause["modality"]
            inherited_ext = bool(current_clause["has_external_citation_cue"] or _has_external_cue(item_body))
            item_obj = {
                "text": text,
                "body": item_body,
                "own_modality": own_mod,
                "inherited_modality": inherited_mod,
                "inherited_external_cue": inherited_ext,
                "block": b,
            }
            current_clause["items"].append(item_obj)
            block_context[idx] = {
                "unit": current_clause,
                "item": item_obj,
                "is_list_item": True,
                "is_note": False,
                "is_example": False,
                "own_modality": own_mod,
                "inherited_modality": inherited_mod,
                "inherited_external_cue": inherited_ext,
            }
            continue

        # 新的父级引导段或独立条文段落
        num = str(b.get("number") or "").strip()
        if not num:
            m_num = CLAUSE_NUM_RE.match(text)
            if m_num:
                num = m_num.group(1)
        if not num and active_heading_num:
            num = active_heading_num
        own_mod = _detect_modality(text)
        ext_cue = _has_external_cue(text)
        current_clause = {
            "unit_id": f"clause-b{idx}",
            "clause_number": num,
            "heading_title": active_heading_title,
            "section": section,
            "lead_text": text,
            "lead_block": b,
            "items": [],
            "notes": [],
            "examples": [],
            "modality": own_mod,
            "has_external_citation_cue": ext_cue,
        }
        clause_units.append(current_clause)
        block_context[idx] = {
            "unit": current_clause,
            "item": None,
            "is_list_item": False,
            "is_note": False,
            "is_example": False,
            "own_modality": own_mod,
            "inherited_modality": own_mod,
            "inherited_external_cue": ext_cue,
        }

    return clause_units, block_context


def ensure_semantic_view(doc: dict) -> dict[str, Any]:
    """确保 doc 拥有绑定了下游 block 引用与继承模态上下文的完整 semantic_view.

    既支持 CLI 挂载了双层证据的真实文档，也支持单元测试直接传入 {'blocks': [...]} 的轻量合成文档。
    """
    blocks = doc.get("blocks", [])
    existing = doc.get("semantic_view")
    if isinstance(existing, dict) and existing.get("_blocks_bound") is True and existing.get("_bound_block_count") == len(blocks):
        return existing

    block_entries, term_intro_blocks = _extract_entries_from_blocks(blocks)
    index_rows = _extract_index_rows_from_blocks(blocks)
    block_clause_units, block_context = _build_clause_units_and_context_from_blocks(blocks)

    view: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {
        "schema_version": VIEW_VERSION,
        "view_status": "complete",
        "entries": block_entries,
        "index_items": [
            {"surface_form": _norm(r.get("text")), "target_number": "", "block": r}
            for r in index_rows
        ],
        "clause_units": block_clause_units,
    }

    # 若已有从 document_evidence 构建的 entries，补充合并 source_ref 与多段 definition
    if isinstance(existing, dict) and existing.get("entries") and block_entries:
        ev_by_num = {e.get("number"): e for e in existing["entries"] if e.get("number")}
        for be in block_entries:
            ev_e = ev_by_num.get(be.get("number"))
            if ev_e:
                if not be.get("source_ref") and ev_e.get("source_ref"):
                    be["source_ref"] = ev_e["source_ref"]
                if not be.get("definition_text") and ev_e.get("definition"):
                    be["definition_text"] = ev_e["definition"]

    view["block_entries"] = block_entries
    view["term_intro_blocks"] = term_intro_blocks
    view["index_rows"] = index_rows
    view["block_clause_units"] = block_clause_units
    view["block_context"] = block_context
    view["_blocks_bound"] = True
    view["_bound_block_count"] = len(blocks)
    doc["semantic_view"] = view
    return view
