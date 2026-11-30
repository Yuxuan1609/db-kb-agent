"""Generate and publish an isolated experimental candidate within a wall-clock budget."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def retry_file_access(operation):
    for attempt in range(2):
        try:
            return operation()
        except PermissionError:
            if attempt:
                raise
            time.sleep(0.5)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", type=Path, required=True)
    parser.add_argument("--assembled", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--route", choices=("direct", "hybrid", "rules"), default="direct")
    parser.add_argument("--run", action="store_true", help="Authorize real Flash low calls")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--deadline-seconds", type=int, default=1080)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--scratch", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.route != "rules" and (not args.run or not args.config):
        parser.error("Model routes require --run and --config")
    if not 1 <= args.workers <= 8 or not 1 <= args.deadline_seconds <= 1140:
        parser.error("workers must be 1..8; deadline must be 1..1140 seconds")
    for source in (args.prepare, args.assembled, args.catalog):
        if args.output.resolve().is_relative_to(source.resolve()) or source.resolve().is_relative_to(args.output.resolve()):
            parser.error("Output must be separate from all frozen inputs")
    if args.output.exists():
        parser.error("Use a new output directory; experiment inputs and previous runs are immutable")
    started = time.monotonic()
    if not args.worker:
        # A parent process deadline also covers stalled network calls, local IO,
        # validation, deterministic fallback, migration and delivery packaging.
        # Parent owns cleanup even when the worker is killed by the deadline.
        with tempfile.TemporaryDirectory(prefix="dbkb-post-") as scratch:
            if not Path(scratch).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
                raise ValueError("Unexpected scratch directory")
            command = [sys.executable, str(Path(__file__).resolve()), *(argv or sys.argv[1:]),
                       "--worker", "--scratch", scratch]
            process = subprocess.Popen(command)
            try:
                code = process.wait(timeout=args.deadline_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                args.output.mkdir(parents=True, exist_ok=True)
                (args.output / "deadline.json").write_text(json.dumps({
                    "status": "deadline_exceeded", "complete_candidate": False,
                    "elapsed_seconds": round(time.monotonic() - started, 3)}, indent=2), encoding="utf-8")
                return 2
        if (args.output / "run.json").exists():
            report = json.loads((args.output / "run.json").read_text(encoding="utf-8"))
            report["total_seconds"] = round(time.monotonic() - started, 3)
            if code:
                report.update(status="pipeline_failed", complete_candidate=False)
            for _ in range(2):
                report["persisted_bytes"] = sum(p.stat().st_size for p in args.output.rglob("*") if p.is_file())
                (args.output / "run.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return code
    from plugins.db_kb.post_shard_explore import generate, save
    from plugins.db_kb.post_shard_lab import apply_post_shard_synthesis
    from plugins.db_kb.catalog_migration import migrate_catalog
    from plugins.db_kb.catalog_delivery import package_catalog_delivery
    report = generate(args.prepare, args.assembled, args.catalog, args.output,
                      config=args.config, route=args.route, workers=args.workers)
    # Short system-temp paths avoid Windows long-path/file-watcher interference;
    # neither intermediate Catalog is part of the persisted result.
    with (nullcontext(args.scratch) if args.scratch else tempfile.TemporaryDirectory(prefix="dbkb-post-")) as scratch:
        scratch = Path(scratch).resolve()
        if not scratch.is_relative_to(Path(tempfile.gettempdir()).resolve()):
            raise ValueError("Unexpected scratch directory")
        stage, logical = scratch / "post", scratch / "logical"
        print(json.dumps({"stage": "copy_and_apply", "seconds": time.monotonic() - started}), flush=True)
        shutil.copytree(args.catalog, stage)
        report["application"] = retry_file_access(lambda: apply_post_shard_synthesis(
            stage, args.prepare, args.assembled, synthesis_pack=args.output / "post_shard_synthesis_pack.json",
            strict_provenance=True))
        print(json.dumps({"stage": "migrate", "seconds": time.monotonic() - started}), flush=True)
        migration = retry_file_access(lambda: migrate_catalog(stage, logical))
        delivery = retry_file_access(lambda: package_catalog_delivery(logical, args.output / "delivery_catalog",
                                            manifest_path=args.output / "delivery_manifest.json"))
    report.update(total_seconds=round(time.monotonic() - started, 3),
                  deadline_seconds=args.deadline_seconds, migration_status=migration["status"],
                  delivery_status=delivery["status"], delivery_invariants=delivery["invariants"],
                  complete_candidate=True, quality_status="not_yet_evaluated",
                  persisted_bytes=sum(p.stat().st_size for p in args.output.rglob("*") if p.is_file()),
                  delivery_catalog=str((args.output / "delivery_catalog").resolve()))
    save(args.output / "run.json", report)
    print(json.dumps({k: v for k, v in report.items() if k not in
                     ("application", "input_files", "added_source_units")}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
