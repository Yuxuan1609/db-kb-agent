"""Measure a read-only Catalog and emit separate identity/size/query/merge reports."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.db_kb.delivery_audit import audit_catalog


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=("quick", "full"), default="quick")
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--source-package", type=Path)
    parser.add_argument("--schema-alignment", type=Path)
    parser.add_argument("--baseline-metadata", type=Path, help="Optional JSON handoff/run metadata, copied into identity report")
    parser.add_argument("--search-query", action="append", default=[])
    parser.add_argument("--measure-new-tools", action="store_true", help="Also measure the eight registered new read tools and deterministic navigation chains")
    parser.add_argument("--reuse-projection-snapshot", action="store_true", help="Reuse one immutable Projection for five read wrappers, verifying representative final compact responses against normal handlers")
    args = parser.parse_args(argv)
    alignment = json.loads(args.schema_alignment.read_text(encoding="utf-8-sig")) if args.schema_alignment else None
    metadata = json.loads(args.baseline_metadata.read_text(encoding="utf-8-sig")) if args.baseline_metadata else None
    report = audit_catalog(args.catalog, args.output_dir, full=args.mode == "full",
        source_root=args.source_root, source_package=args.source_package, alignment=alignment,
        search_queries=args.search_query, baseline_metadata=metadata, measure_new_tools=args.measure_new_tools,
        reuse_projection_snapshot=args.reuse_projection_snapshot)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["query_errors"] or report["concurrent_input_changes"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
