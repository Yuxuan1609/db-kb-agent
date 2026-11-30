"""Independent DB-KB-only QA: low reasoning, no budget caps by default."""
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
    QABudget, ReadOnlyCatalogSession, configure_qa_llm, load_blind_benchmark, load_evaluation_policy, offline_verify, run_benchmark,
    run_parallel_benchmark,
)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path, help="Fixed candidate Catalog; never switched by the model")
    parser.add_argument("blind", type=Path, help="Question-only benchmark; gold/answer-bearing files are rejected")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline-verify", action="store_true", help="Check format/capability isolation; never construct an LLM")
    mode.add_argument("--run", action="store_true", help="Explicitly authorize real configured LLM calls")
    parser.add_argument("--output", type=Path, help="Checkpoint outside Catalog, required for --run")
    parser.add_argument("--resume", action="store_true", help="Resume the same immutable Catalog/questions/policy")
    parser.add_argument("--questions", help="Comma-separated question IDs; default is the complete benchmark")
    parser.add_argument("--config", type=Path, help="Existing config.yaml used only when --run is explicit")
    parser.add_argument("--role", default="auxiliary", choices=("main", "auxiliary"))
    parser.add_argument("--pass-threshold", type=float, help="Freeze an explicit threshold before first call; benchmark itself defines none")
    parser.add_argument("--policy", type=Path, help="Predeclared QA policy, frozen into the answer checkpoint before calls")
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high"), default="low")
    parser.add_argument("--workers", type=int, default=4, help="Independent question workers; 1 selects sequential execution")
    parser.add_argument("--max-completion-tokens", type=int, help="Optional explicit cap; omitted by default")
    defaults = asdict(QABudget())
    for name, default in defaults.items():
        parser.add_argument("--" + name.replace("_", "-"), type=int, default=default)
    args = parser.parse_args(argv)
    if args.resume and not args.run:
        parser.error("--resume requires --run")
    if args.run and args.output is None:
        parser.error("--output is required for the real run")
    if args.max_completion_tokens is not None and args.max_completion_tokens < 1:
        parser.error("--max-completion-tokens must be positive")
    if args.workers < 1:
        parser.error("--workers must be positive")
    benchmark = load_blind_benchmark(args.blind)
    session = ReadOnlyCatalogSession(args.catalog)
    policy = load_evaluation_policy(args.policy) if args.policy else None
    verification = offline_verify(session, benchmark, pass_threshold=args.pass_threshold, policy=policy)
    budget = QABudget(**{name: getattr(args, name) for name in defaults})
    print(json.dumps({**verification, "budget": asdict(budget)}, ensure_ascii=False, indent=2), flush=True)
    if args.offline_verify:
        if args.output:
            output = args.output.resolve()
            if output.is_relative_to(session.root):
                parser.error("QA verification output must stay outside the read-only Catalog")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps({**verification, "budget": asdict(budget)}, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    # No LLM factory import, credentials loading or network operation occurs in
    # the verification route above. The explicit run flag is the only gateway.
    from core.llm_factory import build_llm_client
    llm = build_llm_client(config_path=args.config, temperature=0.1, role=args.role)
    configure_qa_llm(llm, reasoning_effort=args.reasoning_effort, max_completion_tokens=args.max_completion_tokens)
    runner = run_parallel_benchmark if args.workers > 1 else run_benchmark
    report = runner(session, benchmark, llm, args.output, budget=budget, resume=args.resume,
                           **({"workers": args.workers} if args.workers > 1 else {}),
                           pass_threshold=args.pass_threshold,
                           policy=policy,
                           question_ids=args.questions.split(",") if args.questions else None,
                           on_progress=lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
    print(json.dumps({"status": report["status"], "stop_reason": report.get("stop_reason"),
                      "usage": report["usage"], "qa_passed": report.get("qa_passed"),
                      "checkpoint": str(args.output.resolve())}, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "answers_complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
