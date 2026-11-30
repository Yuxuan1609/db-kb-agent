"""Independent gold-only scoring; never exposes gold to the answering runner."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.db_kb.qa_runner import (
    GradeBudget, build_compact_answers, build_review_pack, configure_qa_llm,
    load_evaluation_policy, prepare_grading, score_benchmark, score_recorded_grades,
)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gold", type=Path, help="Gold benchmark, available only to this independent scoring process")
    parser.add_argument("answers", type=Path, help="Read-only answer-run checkpoint")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline-verify", action="store_true", help="Check fingerprints and policy without an LLM")
    mode.add_argument("--run", action="store_true", help="Explicitly authorize independent configured grader LLM calls")
    mode.add_argument("--recorded-grades", type=Path, help="Validate current-session judgments and aggregate offline")
    mode.add_argument("--prepare-review", type=Path, help="Export compact side-by-side review pack (.md or .json)")
    parser.add_argument("--baseline-grades", type=Path, help="Optional v1 baseline grades to include in review pack")
    parser.add_argument("--current-grades", type=Path, help="Optional v2 current grades to include in review pack")
    parser.add_argument("--output", type=Path, help="Independent grading checkpoint, required for --run")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--policy", type=Path, help="Must match the policy frozen before answering")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--role", choices=("main", "auxiliary"), default="auxiliary")
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high"), default="low")
    parser.add_argument("--max-completion-tokens", type=int, help="Optional explicit cap; omitted by default")
    defaults = asdict(GradeBudget())
    for name, default in defaults.items():
        parser.add_argument("--" + name.replace("_", "-"), type=int, default=default)
    args = parser.parse_args(argv)
    if (args.run or args.recorded_grades) and args.output is None:
        parser.error("--run and --recorded-grades require --output")
    if args.resume and not args.run:
        parser.error("--resume requires --run")
    if args.max_completion_tokens is not None and args.max_completion_tokens < 1:
        parser.error("--max-completion-tokens must be positive")
    gold = json.loads(args.gold.read_text(encoding="utf-8"))
    answers = json.loads(args.answers.read_text(encoding="utf-8"))
    policy = load_evaluation_policy(args.policy) if args.policy else None
    prepared = prepare_grading(gold, answers, policy=policy)
    budget = GradeBudget(**{name: getattr(args, name) for name in defaults})
    print(json.dumps({**prepared, "budget": asdict(budget)}, ensure_ascii=False, indent=2), flush=True)
    if args.prepare_review:
        base_g = json.loads(args.baseline_grades.read_text(encoding="utf-8")) if args.baseline_grades else None
        curr_g = json.loads(args.current_grades.read_text(encoding="utf-8")) if args.current_grades else None
        pack, md_text = build_review_pack(gold, answers, baseline_grades=base_g, current_grades=curr_g)
        target = args.prepare_review.resolve()
        if target.is_relative_to(Path(answers["catalog_root"]).resolve()):
            parser.error("Review pack output must stay outside the candidate Catalog")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.suffix.lower() == ".md":
            target.write_text(md_text, encoding="utf-8")
            target.with_suffix(".json").write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            target.write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
            target.with_suffix(".md").write_text(md_text, encoding="utf-8")
        compact_path = args.answers.with_name(args.answers.stem + ".compact.json")
        if not compact_path.exists():
            compact_path.write_text(json.dumps(build_compact_answers(answers), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"status": "review_pack_prepared", "output": str(target), "question_count": len(pack["questions"])}, ensure_ascii=False, indent=2))
        return 0
    if args.recorded_grades:
        review = json.loads(args.recorded_grades.read_text(encoding="utf-8"))
        report = score_recorded_grades(gold, answers, review, args.output, policy=policy)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        return 0 if report["summary"]["qa_passed"] is True else 2
    if args.offline_verify:
        if args.output:
            if args.output.resolve().is_relative_to(Path(answers["catalog_root"]).resolve()):
                parser.error("Grading output must stay outside the candidate Catalog")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    from core.llm_factory import build_llm_client
    grader = build_llm_client(config_path=args.config, temperature=0.1, role=args.role)
    configure_qa_llm(grader, reasoning_effort=args.reasoning_effort, max_completion_tokens=args.max_completion_tokens)
    report = score_benchmark(gold, answers, grader, args.output, budget=budget, policy=policy, resume=args.resume,
                             on_progress=lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
    print(json.dumps({"status": report["status"], "summary": report.get("summary"), "usage": report["usage"],
                      "checkpoint": str(args.output.resolve())}, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "grading_complete" and report["summary"]["qa_passed"] is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
