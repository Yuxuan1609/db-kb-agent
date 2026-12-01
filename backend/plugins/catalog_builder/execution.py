"""Bound material reading per execution window while retaining one M3 writer per asset."""
from pathlib import Path

from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.shard_reads import recorded_ranges, merge_ranges


def windows(context, profile):
    # Upper estimate for material text: up to four UTF-8 bytes per Unicode scalar.
    # Fractions reserve the remainder of the model context for tools, history and writing.
    target = int(profile["context_tokens"] * profile["target_fraction"])
    maximum = int(profile["context_tokens"] * profile["max_fraction"])
    current, size = [], 0
    evidence = context["evidence"]
    required = context.get("required_evidence_ranges", {})
    for uid in context.get("primary_evidence_unit_ids", sorted(evidence)):
        for start, end in merge_ranges(required.get(uid, [[0, evidence[uid]["char_count"]]])):
            header_bytes = len(f"{uid} [{end}:{end}]\r\n\r\n".encode("utf-8"))
            if maximum < header_bytes + 4:
                raise ValueError("Execution window too small for an evidence reference")
            while start < end:
                if current and (size >= target or maximum - size < header_bytes + 4):
                    yield current
                    current, size = [], 0
                stop = min(end, start + (maximum - size - header_bytes) // 4)
                current.append({"unit_id": uid, "char_range": [start, stop]})
                size += header_bytes + 4 * (stop - start)
                start = stop
    if current:
        yield current


def execution_todo(root, profile, statuses=None):
    """Rebuild the visible checklist from actual range receipts and validated shard returns."""
    pack = root / "dispatch"
    manifest = read_json(pack / "manifest.json")
    lines = ["# 分片 TODO", "", "每个阅读批次完成后把摘录和证据位置保存到本片草稿，再进入下一批。"
             "可以在新上下文打开此清单继续。分片提交后运行 inspect 刷新清单。"]
    if not profile["supports_subagents"]:
        lines.append("单代理模式：按顺序亲自处理，每片提交一次 M3。")
    else:
        lines.append("允许子代理并行：每片由一个执行者负责，小任务可由主代理完成。")
    lines.extend(["", "阅读命令（替换 PACK、SHARD 和清单路径）：",
                  '`python -m plugins.db_kb.shard_materials "PACK" SHARD --read-manifest "清单路径" --compact-text`', ""])
    first, total, done = [], 0, 0
    for sid in sorted(manifest["tasks"]):
        slot = pack / "tasks" / sid
        context = read_json(slot / "context.json")
        lines.append(f"## {sid}")
        read = {}
        for index, requests in enumerate(windows(context, profile), 1):
            path = slot / "reading" / f"{index:04}.json"
            if not path.is_file() or read_json(path) != requests:
                write_json(path, requests)
            for item in requests:
                uid = item["unit_id"]
                if uid not in read:
                    unit = context["evidence"][uid]
                    expected = {"plan_id": manifest["plan_id"], "unit_id": uid, "text_sha256": unit["text_sha256"]}
                    read[uid] = recorded_ranges(pack, sid, uid, expected, unit["char_count"])
            finished = all(any(a <= row["char_range"][0] and row["char_range"][1] <= b
                               for a, b in read[row["unit_id"]]) for row in requests)
            label = f"{sid} 阅读 {index} · {path.relative_to(pack).as_posix()}"
            lines.append(f"- [{'x' if finished else ' '}] {label}")
            if not finished and len(first) < 3:
                first.append(label)
            total += 1
            done += int(finished)
        valid = (statuses or {}).get(sid, {}).get("status") == "validated"
        label = f"{sid} 审阅并提交 {slot / 'work'}"
        lines.append(f"- [{'x' if valid else ' '}] {label}")
        if not valid and len(first) < 3:
            first.append(label)
        total += 1
        done += int(valid)
    path = pack / "TODO.md"
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=pack, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        stream.write("\n".join(lines) + "\n")
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return {"todo_path": str(path), "todo_total": total, "todo_done": done,
            "next_todos": first, "supports_subagents": profile["supports_subagents"]}


def attach_execution(root, profile, result):
    if not profile:
        return result
    result.update(execution_todo(root, profile))
    todo = Path(result["todo_path"])
    if not profile["supports_subagents"]:
        result.update(master_task=str(todo), recommended_parallelism=1,
                      next_step="先向用户展示 TODO，再按 TODO.md 顺序执行、保存草稿并提交。用 inspect 从已验证的进度续做。")
    else:
        result["next_step"] = ("允许子代理并行。小任务可亲自处理，也可按推荐批次分工。"
                               "每片按 TODO.md 逐批阅读、保存草稿，提交后由主代理 inspect 核对。")
    from core.session import report_tool_progress
    report_tool_progress({"event": "catalog_todo", "todo_path": str(todo), "next_todos": result["next_todos"],
                          "done": result["todo_done"], "total": result["todo_total"]})
    return result
