"""Unified one-click Stage-2 shard dispatch setup and Coordinator Master Task Brief generator.

Usage examples:
1. Refresh MASTER_TASK.md and dispatch_prompts.json in-place on an existing dispatch pack
   (non-destructive; preserves all tasks/*/work, reads/, returns/, reviews/, notes/):
   python scripts/setup_shard_dispatch.py --refresh-pack runs/shard_macro_round3_v1/dispatch

2. One-click replan + pack + master brief from an existing prepare bundle:
   python scripts/setup_shard_dispatch.py --from-bundle runs/base_prepare \\
       --replan-output runs/round_new/prepare \\
       --output runs/round_new/dispatch \\
       --algorithm macro_workload --scope core --batch-size 4

3. One-click pack + master brief directly from a prepared bundle (no replan):
   python scripts/setup_shard_dispatch.py --from-bundle runs/shard_macro_round3_v1/prepare \\
       --output runs/shard_macro_round3_v1/dispatch \\
       --scope core --batch-size 4

4. Full one-click prepare + pack + master brief from raw evidence source:
   python scripts/setup_shard_dispatch.py --from-source path/to/raw_materials \\
       --output-root runs/round_full \\
       --algorithm macro_workload --scope core --batch-size 4
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.db_kb.processing import prepare_asset_processing, replan_asset_processing
from plugins.db_kb.shard_task_pack import make_pack, refresh_master_brief


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--refresh-pack",
        type=Path,
        metavar="PACK_DIR",
        help="Non-destructively generate/refresh MASTER_TASK.md, dispatch_prompts.json, and TASKS.md in an existing pack",
    )
    mode.add_argument(
        "--from-bundle",
        type=Path,
        metavar="BUNDLE_DIR",
        help="Create a new dispatch pack (and optional replanned bundle) from an existing prepare bundle",
    )
    mode.add_argument(
        "--from-source",
        type=Path,
        metavar="SOURCE_DIR",
        help="Run full prepare -> make_pack -> MASTER_TASK.md from raw source directory",
    )

    parser.add_argument(
        "--output",
        type=Path,
        metavar="PACK_DIR",
        help="Target dispatch pack directory (used with --from-bundle)",
    )
    parser.add_argument(
        "--replan-output",
        type=Path,
        metavar="NEW_BUNDLE_DIR",
        help="Optional output directory for replan_asset_processing before creating the pack (used with --from-bundle)",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        metavar="RUN_ROOT_DIR",
        help="Target run root directory containing prepare/ and dispatch/ (used with --from-source or --from-bundle)",
    )
    parser.add_argument(
        "--candidate-catalog",
        type=Path,
        help="Optional existing Stage-1 candidate catalog directory (used with --from-source)",
    )
    parser.add_argument(
        "--algorithm",
        default="macro_workload",
        help="Clustering algorithm ID for prepare/replan (default: macro_workload)",
    )
    parser.add_argument(
        "--scope",
        choices=("all", "core", "deferred"),
        default="core",
        help="Dispatch scope when building a pack (default: core)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=4,
        help="Recommended concurrent subagent batch size in MASTER_TASK.md and dispatch_prompts.json (default: 4)",
    )
    parser.add_argument(
        "--shards",
        nargs="*",
        help="Optional subset of shard IDs to include in MASTER_TASK.md / dispatch_prompts.json",
    )
    return parser


def run_setup(args: argparse.Namespace) -> dict:
    if args.refresh_pack:
        pack_dir = args.refresh_pack.resolve()
        brief_info = refresh_master_brief(pack_dir, batch_size=args.batch_size, selected_shards=args.shards)
        return {"mode": "refresh_pack", **brief_info}

    if args.from_bundle:
        bundle_dir = args.from_bundle.resolve()
        replan_dir = args.replan_output.resolve() if args.replan_output else (
            (args.output_root.resolve() / "prepare") if args.output_root else None
        )
        if args.output:
            pack_dir = args.output.resolve()
        elif args.output_root:
            pack_dir = (args.output_root.resolve() / "dispatch")
        else:
            raise ValueError("--from-bundle requires either --output <PACK_DIR> or --output-root <RUN_ROOT_DIR>")

        active_bundle = bundle_dir
        if replan_dir is not None:
            replan_asset_processing(bundle_dir, replan_dir, clustering_algorithm=args.algorithm)
            active_bundle = replan_dir

        pack_info = make_pack(active_bundle, pack_dir, scope=args.scope)
        brief_info = refresh_master_brief(pack_dir, batch_size=args.batch_size, selected_shards=args.shards)
        return {
            "mode": "from_bundle",
            "bundle": str(active_bundle),
            **pack_info,
            **brief_info,
        }

    source_dir = args.from_source.resolve()
    if not args.output_root:
        raise ValueError("--from-source requires --output-root <RUN_ROOT_DIR>")
    run_root = args.output_root.resolve()
    prepare_dir = run_root / "prepare"
    pack_dir = args.output.resolve() if args.output else (run_root / "dispatch")

    prepare_asset_processing(
        source_dir,
        prepare_dir,
        candidate_catalog=args.candidate_catalog.resolve() if args.candidate_catalog else None,
        clustering_algorithm=args.algorithm,
    )
    pack_info = make_pack(prepare_dir, pack_dir, scope=args.scope)
    brief_info = refresh_master_brief(pack_dir, batch_size=args.batch_size, selected_shards=args.shards)
    return {
        "mode": "from_source",
        "bundle": str(prepare_dir),
        **pack_info,
        **brief_info,
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_setup(args)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
