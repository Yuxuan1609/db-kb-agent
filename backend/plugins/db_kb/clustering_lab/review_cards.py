"""Evidence-bound calibration cards with separate business/execution judgments."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re

from .contracts import contained, file_hash, fingerprint, load_case, separate, write_json

CHOICES = {
    "business_relation": {"related": "明确相关", "weak": "弱相关", "unrelated": "无明显关系", "uncertain": "不确定"},
    "execution_boundary": {"together": "同一 Shard 更合理", "separate": "分开更合理", "either": "两种都可", "uncertain": "不确定"},
    "confidence": {"high": "较有把握", "medium": "一般", "low": "把握较低"},
    "evidence_sufficiency": {"sufficient": "足够判断", "partial": "只能部分判断", "insufficient": "不足以判断"},
}


def _validate_pack(pack, case):
    if (pack.get("schema_version") != "clustering-review-1" or pack.get("case_id") != case["case_id"]
            or pack.get("purpose") != "calibration_only"
            or pack.get("pack_id") != "review_" + fingerprint({k: v for k, v in pack.items() if k != "pack_id"})):
        raise ValueError("Review pack identity, purpose or case mismatch")


def create_review_pack(case_root, selections, output):
    """Selections contain prompts and exact character ranges, never answer labels."""
    output = separate(output, case_root)
    if output.exists():
        raise FileExistsError(output)
    case = load_case(case_root)
    if selections.get("case_id") != case["case_id"]:
        raise ValueError("Card selections belong to a different case")
    indexes = {"node_ids": {t["node_id"] for t in case["tables"]},
               "family_ids": {f["family_id"] for f in case["families"]},
               "document_ids": {d["document_id"] for d in case["documents"]}}
    units = {u["unit_id"]: u for u in case["evidence_units"]}
    object_evidence = {"node_ids": {t["node_id"]: t["evidence_unit_ids"] for t in case["tables"]},
                       "family_ids": {f["family_id"]: f["evidence_unit_ids"] for f in case["families"]},
                       "document_ids": {d["document_id"]: d["evidence_unit_ids"] for d in case["documents"]}}
    cards, ids = [], set()
    for selected in selections["cards"]:
        allowed = {"scenario_id", "title", "question", "scope", "left", "right", "excerpts", "sampling_note"}
        if set(selected) - allowed:
            raise ValueError("Unexpected review-card field (answer labels are not allowed)")
        card = deepcopy(selected)
        sid = card.get("scenario_id")
        if not isinstance(sid, str) or not sid or sid in ids:
            raise ValueError("Scenario IDs must be unique")
        ids.add(sid)
        for field in ("title", "question", "scope"):
            if not isinstance(card.get(field), str) or not card[field].strip():
                raise ValueError("Review card requires title, question and scope")
        referenced_units = set()
        for side in ("left", "right"):
            group = card[side]
            if set(group) - {"label", "description", *indexes}:
                raise ValueError("Unexpected review group field")
            if not group.get("label") or not group.get("description"):
                raise ValueError("Each review group needs a label and factual description")
            count = 0
            for key, allowed_ids in indexes.items():
                values = group.get(key, [])
                if not isinstance(values, list) or len(set(values)) != len(values) or set(values) - allowed_ids:
                    raise ValueError("Unknown or duplicate object in review group")
                count += len(values)
                for value in values:
                    referenced_units.update(object_evidence[key][value])
            if not count:
                raise ValueError("Review groups must reference material objects")
        if not card.get("excerpts"):
            raise ValueError("Review card requires source evidence")
        for excerpt in card["excerpts"]:
            if set(excerpt) - {"unit_id", "start", "end", "label"}:
                raise ValueError("Excerpts must select source ranges, not supplied quotes")
            if excerpt["unit_id"] not in referenced_units:
                raise ValueError("Excerpt is unrelated to the card's declared objects")
            unit = units[excerpt["unit_id"]]
            body = contained(case_root, unit["text_path"]).read_text(encoding="utf-8")
            start, end = excerpt["start"], excerpt["end"]
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(body):
                raise ValueError("Invalid evidence character range")
            excerpt.update(text=body[start:end], text_sha256=unit["text_sha256"],
                           source_version_id=unit["source_version_id"], locator=unit["locator"],
                           source_path=unit["rel_path"], full_text_path=str(contained(case_root, unit["text_path"])),
                           unit_char_count=len(body))
        cards.append(card)
    if not cards:
        raise ValueError("Review pack must contain cards")
    pack = {"schema_version": "clustering-review-1", "case_id": case["case_id"],
            "purpose": "calibration_only", "cards": cards, "choices": CHOICES,
            "selection_note": "Author-selected real scenarios; not a random sample or sealed holdout."}
    pack["pack_id"] = "review_" + fingerprint(pack)
    responses = {"pack_id": pack["pack_id"], "case_id": case["case_id"],
                 "answers": [{"scenario_id": c["scenario_id"], **{key: None for key in CHOICES},
                              "reason": "", "missing_context": "", "rubric_feedback": ""} for c in cards]}
    full_evidence = read_full_evidence(case_root, pack)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "review_pack.json", pack)
    write_json(output / "responses.json", responses)
    (output / "review_cards.md").write_text(render_cards(pack, full_evidence=full_evidence), encoding="utf-8")
    (output / "full_evidence.md").write_text(render_full_evidence(pack, full_evidence), encoding="utf-8")
    return pack


def summarize_responses(pack, responses, case):
    _validate_pack(pack, case)
    if responses.get("pack_id") != pack["pack_id"] or responses.get("case_id") != case["case_id"]:
        raise ValueError("Responses belong to another review pack")
    expected = {c["scenario_id"] for c in pack["cards"]}
    seen, pending, answered, uncertain, confident = set(), [], [], [], []
    recorded, partial, missing_fields, preferences = [], [], {}, []
    allowed = {"scenario_id", *CHOICES, "reason", "missing_context", "rubric_feedback"}
    optional = {"execution_preference", "preference_strength"}
    for answer in responses["answers"]:
        sid = answer.get("scenario_id")
        if sid not in expected or sid in seen or not allowed <= set(answer) or set(answer) - allowed - optional:
            raise ValueError("Unknown, duplicate or malformed review answer")
        seen.add(sid)
        for key, choices in CHOICES.items():
            if answer[key] is not None and answer[key] not in choices:
                raise ValueError(f"Invalid choice: {key}")
        if any(not isinstance(answer[k], str) for k in ("reason", "missing_context", "rubric_feedback")):
            raise ValueError("Review explanations must be strings")
        preference, strength = answer.get("execution_preference"), answer.get("preference_strength")
        if preference not in {None, "together", "separate"} or strength not in {None, "slight"}:
            raise ValueError("Invalid optional execution preference")
        if (preference is not None and answer["execution_boundary"] != "either") or (strength is not None and preference is None):
            raise ValueError("Soft preference requires an either boundary; strength requires a preference")
        if preference is not None:
            preferences.append({"scenario_id": sid, "direction": preference, "strength": strength})
        received = any(answer[k] is not None for k in CHOICES) or any(answer[k].strip() for k in ("reason", "missing_context", "rubric_feedback"))
        if received:
            recorded.append(sid)
        if any(answer[k] is None for k in CHOICES):
            pending.append(sid)
            missing_fields[sid] = [k for k in CHOICES if answer[k] is None]
            if received:
                partial.append(sid)
            continue
        if not answer["reason"].strip():
            raise ValueError("An answered card requires a brief reason")
        answered.append(sid)
        if (answer["business_relation"] == "uncertain" or answer["execution_boundary"] == "uncertain"
                or answer["evidence_sufficiency"] != "sufficient"):
            uncertain.append(sid)
        if (answer["confidence"] == "high" and answer["evidence_sufficiency"] == "sufficient"
                and answer["execution_boundary"] in {"together", "separate"}):
            confident.append(sid)
    if seen != expected:
        raise ValueError("Responses must retain all cards, including unanswered ones")
    return {"pack_id": pack["pack_id"], "purpose": "calibration_only", "total_cards": len(expected),
            "answered_ids": answered, "pending_ids": pending, "uncertain_or_insufficient_ids": uncertain,
            "recorded_ids": recorded, "partial_ids": partial, "missing_fields": missing_fields,
            "execution_preferences": preferences,
            "confident_execution_judgment_ids": confident, "accuracy": None,
            "notes": ["Business relatedness is not an execution must-link.",
                      "Pilot answers must not be reused as sealed acceptance labels."]}


def render_cards(pack, *, full_evidence=None):
    lines = ["# 真实材料试评卡", "", "这批卡片用于试用评估标准，没有预设正确答案，也不计入后续封存验收集。",
             "请按所列局部范围判断；不用给整包材料分类。不确定、两种都可、材料不足都可以直接选。",
             "", "业务关系与执行边界分别判断：属于同一业务主题的材料，也可以放在不同 Shard。",
             "Shard 指一起解释和加工一组资产的任务，可以分阶段阅读；共享文档可以供多个 Shard 使用。", "",
             "每张卡回复：业务关系 / 执行边界 / 把握程度 / 材料是否够用，再补一句理由。",
             "也请指出问题措辞是否难理解，或还需要哪段材料。可直接在聊天中按卡号回复，无需编辑 JSON。", ""]
    for field, choices in CHOICES.items():
        lines.append(f"- {field}：{' / '.join(choices.values())}")
    for card in pack["cards"]:
        lines += ["", f"## {card['scenario_id']} · {card['title']}", "", card["scope"], "",
                  f"**本卡问题：** {card['question']}", ""]
        for key in ("left", "right"):
            group = card[key]
            lines += [f"**{group['label']}**：{group['description']}", ""]
        for i, excerpt in enumerate(card["excerpts"], 1):
            lines += [f"**材料 {i}：{excerpt.get('label', '')}**", "",
                      f"来源：`{excerpt['source_path']}`。本证据单元字符范围 {excerpt['start']}–{excerpt['end']} / {excerpt['unit_char_count']}。",
                      f"[查看完整证据单元](<{excerpt['full_text_path'].replace(chr(92), '/')}>)", "",
                      "~~~~text", excerpt["text"], "~~~~", ""]
        lines += ["**你的判断（均待填写）：**", "",
                  "- 业务关系：", "- 执行边界：", "- 把握程度：", "- 材料是否够用：",
                  "- 一句话理由／还缺什么：", "- 这张卡或选项哪里不好用："]
    if full_evidence is not None:
        lines += ["", "---", "", render_full_evidence(pack, full_evidence)]
    return "\n".join(lines) + "\n"


def read_full_evidence(case_root, pack):
    """Resolve from a verified case, not stored viewer paths, and preserve pack identity."""
    case = load_case(case_root)
    _validate_pack(pack, case)
    units = {u["unit_id"]: u for u in case["evidence_units"]}
    result = {}
    for card in pack["cards"]:
        for excerpt in card["excerpts"]:
            uid = excerpt["unit_id"]
            unit = units[uid]
            path = contained(case_root, unit["text_path"])
            if file_hash(path) != excerpt["text_sha256"]:
                raise ValueError("Review evidence changed since the pack was created")
            body = path.read_text(encoding="utf-8")
            if body[excerpt["start"]:excerpt["end"]] != excerpt["text"]:
                raise ValueError("Review quote does not match frozen evidence")
            result[uid] = body
    return result


def render_full_evidence(pack, bodies):
    lines = ["# 试评卡完整证据附录", "", "以下为卡片已引用的完整解析证据单元，可直接向下阅读，无需打开外部文件。",
             "完整单元不等于整份 SQL 脚本或整篇文档；来源路径、原始定位和单元 ID 保留供追溯。",
             "本附录未改变原卡片范围、引文或身份，也未补充判断结论。", ""]
    seen = {}
    for card in pack["cards"]:
        lines += [f"## {card['scenario_id']} · {card['title']}", ""]
        for index, excerpt in enumerate(card["excerpts"], 1):
            uid = excerpt["unit_id"]
            label = f"{card['scenario_id']} 材料 {index}"
            if uid in seen:
                lines += [f"{label} 与本附录中的 {seen[uid]} 是同一个完整单元，参见上文。", ""]
                continue
            seen[uid] = label
            body = bodies[uid]
            # Use a longer fence than any run in the source text.
            fence = "~" * max(4, max((len(part) for part in re.findall(r"~+", body)), default=0) + 1)
            locator = excerpt["locator"]
            where = f"原始行号 {locator['lines']}" if "lines" in locator else f"{locator.get('format', 'document')} 原始锚点保存在 review_pack.json"
            lines += [f"### {label} · {excerpt.get('label', '')}", "",
                      f"来源：`{excerpt['source_path']}`；{where}。", f"单元：`{uid}`；共 {len(body)} 字符。", "",
                      fence + "text", body, fence, ""]
    return "\n".join(lines) + "\n"
