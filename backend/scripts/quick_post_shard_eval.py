"""Gold-side excerpt retention probe; deliberately NOT a closed-book QA score.

One search/question measures cheap retrieval. Gold target IDs select excerpts for
independent retention grading; those IDs must never enter synthesis or answering.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import argparse
import json
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_projection import get_node, get_text
from plugins.db_kb.asset_queries import search
from plugins.db_kb.post_shard_explore import call_json, compact, flash_client, save


PROMPT = """你是独立证据保留评阅器，不是答题者。仅判断candidate_excerpts是否保留各key_point所需事实。
不能把criterion自身当作证据，不能用常识补全；未在摘录中见到不代表完整Catalog没有。
返回JSON {"points":[{"point_id":"原ID","score":0到1,
"quote":"从candidate_excerpts逐字复制的支持文本片段，最多100字，无支持填空串",
"reason":"一句话说明覆盖及缺口"}]}。完整明确1，主要部分0.75，约一半0.5，少量0.25，无依据0。
如果摘录与criterion矛盾，不能给完整分；正确表达证据不足本身可满足边界要求。只输出JSON。"""


def slim(value):
    if isinstance(value, dict):
        return {k: slim(v) for k, v in value.items() if k not in
                {"pages", "provenance", "evidence", "next_query", "contract", "catalog_fingerprint",
                 "expected_catalog_fingerprint", "detail_query", "query", "script_versions"}}
    if isinstance(value, list):
        return [slim(v) for v in value]
    return value


def quote_supported(quote, evidence):
    """Accept separately quoted spans, ignoring Markdown and whitespace only."""
    def normalize(text):
        return re.sub(r"\s+", "", text.replace("`", "").replace("**", ""))
    def strings(value):
        if isinstance(value, str):
            return [normalize(value)]
        if isinstance(value, list):
            return [s for v in value for s in strings(v)]
        if isinstance(value, dict):
            return [s for v in value.values() for s in strings(v)]
        return []
    spans = [normalize(s) for s in re.split(r"…+|\.{3,}|[；;]", quote) if normalize(s)]
    texts = strings(evidence)
    return bool(spans) and all(any(span in text for text in texts) for span in spans)


def excerpts(assets, question):
    result, canonical = [], set()
    for aid in question.get("expected_navigation_path", {}).get("target_asset_ids", []):
        try:
            if aid.startswith("node_"):
                row = get_node(assets, target=aid, section="fields", limit=100)
                canonical.add(row["identity"]["node_id"])
            else:
                row = get_text(assets, text_id=aid, section="body", body_limit=5000)
                canonical.add(row["text_id"])
            result.append(slim(row))
        except (KeyError, ValueError) as exc:
            result.append({"asset_id": aid, "unavailable": str(exc)[:150]})
    return result, canonical


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("gold", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--questions", help="Optional comma-separated subset, e.g. Q10,Q11,Q12,Q13,Q14")
    parser.add_argument("--run", action="store_true", required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.catalog.resolve()):
        parser.error("Evaluator output cannot change candidate")
    args.output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    assets = load_knowledge_assets(args.catalog)
    gold = json.loads(args.gold.read_text(encoding="utf-8"))
    if args.questions:
        selected = set(args.questions.split(","))
        if selected - {q["question_id"] for q in gold["questions"]}:
            parser.error("Unknown question IDs")
        gold["questions"] = [q for q in gold["questions"] if q["question_id"] in selected]
    llm = flash_client(args.config)
    prepared = []
    for q in gold["questions"]:
        evidence, targets = excerpts(assets, q)
        hits = search(assets, q["question"], asset_kinds=["node", "text"], limit=10)
        hit_ids = {r["asset_id"] for r in hits.get("results", [])}
        payload = {"question_id": q["question_id"], "question": q["question"],
                   "key_points": [{k: p[k] for k in ("point_id", "criterion", "weight")} for p in q["key_points"]],
                   "candidate_excerpts": evidence}
        prepared.append((q, payload, len(targets & hit_ids) / max(1, len(targets)), sorted(hit_ids)))
    records, scores = [], []
    with ThreadPoolExecutor(max_workers=4) as pool, (args.output / "calls.jsonl").open("w", encoding="utf-8") as log:
        futures = {pool.submit(call_json, llm, q["question_id"], PROMPT, payload): (q, payload, recall, hits)
                   for q, payload, recall, hits in prepared}
        for f in as_completed(futures):
            q, payload, recall, hits = futures[f]
            value, record = f.result()
            log.write(compact(record) + "\n")
            log.flush()
            records.append(record)
            by_id = {p.get("point_id"): p for p in value.get("points", []) if isinstance(p, dict)}
            points, invalid = [], []
            for point in q["key_points"]:
                row = by_id.get(point["point_id"], {})
                score = row.get("score")
                quote = row.get("quote")
                valid = type(score) in (int, float) and 0 <= score <= 1 and isinstance(quote, str)
                if valid and score > 0 and not quote_supported(quote, payload["candidate_excerpts"]):
                    valid = False
                if not valid:
                    invalid.append(point["point_id"])
                    score = 0
                points.append({**row, "point_id": point["point_id"], "score": score,
                               "weight": point["weight"], "quote_verified": valid})
            scores.append({"question_id": q["question_id"], "bucket": q["bucket"], "points": points,
                           "excerpt_score": sum(p["score"] * p["weight"] for p in points),
                           "search_target_recall_at_10": recall, "search_hits": hits,
                           "invalid_points": invalid, "call_status": record["status"]})
            print(compact({"question_id": q["question_id"], "excerpt_score": scores[-1]["excerpt_score"],
                           "invalid_points": invalid}), flush=True)
    report = {"kind": "gold_side_excerpt_retention_not_qa", "catalog": str(args.catalog.resolve()),
              "model": "deepseek-flash", "reasoning_effort": "low", "llm_calls": len(records),
              "question_count": len(scores), "criterion_count": sum(len(s["points"]) for s in scores),
              "elapsed_seconds": round(time.monotonic() - started, 3),
              "excerpt_macro_average": sum(s["excerpt_score"] for s in scores) / len(scores),
              "search_target_recall_at_10": sum(s["search_target_recall_at_10"] for s in scores) / len(scores),
              "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in records),
              "completion_tokens": sum(r.get("completion_tokens", 0) for r in records),
              "invalid_points": sum(len(s["invalid_points"]) for s in scores),
              "questions": sorted(scores, key=lambda s: s["question_id"])}
    save(args.output / "scores.json", report)
    print(compact({k: v for k, v in report.items() if k != "questions"}))


if __name__ == "__main__":
    main()
