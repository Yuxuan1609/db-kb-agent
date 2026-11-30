"""Infer document identity. Unknown stays unknown and always records where the value came from."""

from __future__ import annotations

import re

from .common import judged


def infer_identity(text: str, filename: str) -> dict:
    sample = text[:8000]
    compact = re.sub(r"\s+", "", sample)
    filename_compact = re.sub(r"\s+", "", filename)

    if "术语" in compact[:500] or "术语" in filename_compact:
        document_type = judged("术语", "title_or_filename_contains_术语")
    elif "指南" in compact[:500] or "导则" in compact[:500]:
        document_type = judged("指南", "opening_text_contains_指南_or_导则")
    elif "规范" in compact[:400]:
        document_type = judged("规范", "opening_text_contains_规范")
    else:
        document_type = judged("未知", "title_and_filename_have_no_type_signal")

    if "金融行业标准" in compact or re.search(r"JR/?T", sample):
        level = judged("行标", "cover_or_filename_has_JR/T_or_金融行业标准")
    elif "国家标准" in compact or re.search(r"GB/?T", sample):
        level = judged("国标", "cover_or_filename_has_GB/T_or_国家标准")
    elif "团体标准" in compact:
        level = judged("团标", "cover_text_contains_团体标准")
    else:
        level = judged("未知", "no_gb_or_jr_signal_in_opening_text")

    if re.search(r"X{2,}", sample) or re.search(r"20\d{2}\s*[-–]\s*XX", sample):
        stage = judged("草案", "cover_number_or_date_contains_placeholder_X")
    elif "发布" in compact and re.search(r"20\d{2}", sample):
        stage = judged("已发布", "opening_text_has_a_calendar_date_and_发布")
    else:
        stage = judged("未知", "no_draft_placeholder_or_publication_date")

    cjk = len(re.findall(r"[\u4e00-\u9fff]", sample))
    latin = len(re.findall(r"[A-Za-z]", sample))
    if cjk >= 8:
        language = judged("zh", "opening_text_cjk_count")
    elif latin >= 20 and cjk == 0:
        language = judged("en", "opening_text_latin_only")
    else:
        language = judged("未知", "not_enough_text_to_judge_language")

    adoption = re.search(r"IDT|MOD|EQV|NEQ|采标|一致性程度", sample)
    if adoption:
        adoption_status = judged(adoption.group(0), "opening_text_adoption_marker")
    else:
        adoption_status = judged("未知", "no_adoption_marker_in_recovered_text")

    return {
        "document_type": document_type,
        "level": level,
        "stage": stage,
        "language": language,
        "adoption_status": adoption_status,
    }
