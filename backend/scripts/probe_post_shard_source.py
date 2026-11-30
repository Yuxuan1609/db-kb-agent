"""Isolated source-prompt A/B; never writes M1/M2 prompts or candidate assets."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from plugins.db_kb.post_shard_explore import call_json, compact, flash_client, save
from plugins.db_kb.shard_task_pack import build_subagent_prompt

EXPLICIT = """补充四类显式摘录要求：
1. 字段别名：保留目标别名、实际表达式、分子/分母、零值分支与注释；命名和实际公式冲突时分别保留，不能按常识改公式。
2. 子查询：列出去重键、窗口分区与排序、过滤所在查询层、外层排序或聚合，明确执行先后；仅有row_number但无筛选不能称已经去重。
3. 阈值：保留精确运算符/端点、日期或逐发送日窗口、JOIN位置、控制组/测试任务排除、CASE分档。区分注释和活动代码、分区裁剪和归因窗。
4. 位置映射：按INSERT显式目标列顺序；无列清单时只用同限定名适用版本DDL，逐位置记录目标列、表达式、常量和排序方向。
缺可靠DDL/列序时标记未知，跨Schema同名不证明列序等价。"""

ADAPTER = """本次是离线提取机制探针，不是完整分片提交。上面的工具和目录流程由下面嵌入的原文替代，
不要执行命令或生成回执。其余取证原则保持。只输出JSON {"facts":[{"statement":"关键实现与语义事实",
"unit_ids":["所据单元ID"]}],"unknowns":["证据不足或需要确认的事项"]}；不新增业务假设，不写工作报告。"""


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_catalog", type=Path)
    parser.add_argument("--cases", type=Path, default=ROOT / "tests/fixtures/post_shard_source_probe_v1.json")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true", required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.source_catalog.resolve()):
        parser.error("Probe output must be separate from source")
    args.output.mkdir(parents=True, exist_ok=False)
    start = time.monotonic()
    index = json.loads((args.source_catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    units = {u["unit_id"]: u for u in index["units"]}
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    item = {"classification": {"category": "提取机制探针", "primary_chars": None,
                               "owned_tables": 0, "owned_edges": 0, "owned_texts": 0}, "owned_tables": []}
    baseline = build_subagent_prompt(args.output, "isolated_source_probe", item) + "\n" + ADAPTER
    jobs = []
    for case in cases:
        evidence = []
        for uid in case.get("unit_ids", []):
            u = units[uid]
            path = (args.source_catalog / u["text_path"]).resolve()
            if not path.is_relative_to(args.source_catalog.resolve()):
                raise ValueError("Unit escapes frozen source")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != u["text_sha256"]:
                raise ValueError("Source hash mismatch")
            evidence.append({**{k: u.get(k) for k in ("unit_id", "source_version_id", "locator", "rel_paths")},
                             "text": raw.decode("utf-8")})
        if case.get("synthetic_sql"):
            evidence.append({"unit_id": "synthetic_control", "text": case["synthetic_sql"]})
        for variant in ("A", "B"):
            jobs.append((case["case_id"] + variant, baseline + ("\n" + EXPLICIT if variant == "B" else ""),
                         {"evidence": evidence}))
    llm, records = flash_client(args.config), []
    with ThreadPoolExecutor(max_workers=4) as pool, (args.output / "calls.jsonl").open("w", encoding="utf-8") as log:
        futures = [pool.submit(call_json, llm, *job) for job in jobs]
        for future in as_completed(futures):
            value, record = future.result()
            records.append(record)
            log.write(compact(record) + "\n")
            log.flush()
            print(compact({"job": record["job"], "status": record["status"]}), flush=True)
    save(args.output / "run.json", {"kind": "isolated_extraction_not_full_M1_M2", "cases": len(cases),
         "calls": len(records), "elapsed_seconds": time.monotonic() - start, "model": "deepseek-flash",
         "reasoning_effort": "low", "max_completion_tokens": None,
         "actual_dispatch_prompt_source": "plugins/db_kb/shard_task_pack.py::build_subagent_prompt",
         "adapter": ADAPTER, "extra_requirements": EXPLICIT,
         "failed_calls": [r["job"] for r in records if r["status"] != "ok"],
         "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in records),
         "completion_tokens": sum(r.get("completion_tokens", 0) for r in records)})


if __name__ == "__main__":
    main()
