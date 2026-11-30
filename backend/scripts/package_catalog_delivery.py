"""Package a complete candidate into a standalone, dependency-closed delivery."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.db_kb.catalog_delivery import package_catalog_delivery


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("output", type=Path, help="New directory outside the complete candidate; existing paths are refused")
    parser.add_argument("--manifest", type=Path, help="External exhaustive manifest; default runs/delivery_format_query_v1/delivery/<output>.manifest.json")
    args = parser.parse_args(argv)
    manifest_path = args.manifest or ROOT / "runs/delivery_format_query_v1/delivery" / f"{args.output.name}.manifest.json"
    manifest = package_catalog_delivery(args.candidate, args.output, manifest_path=manifest_path)
    print(json.dumps({"status": manifest["status"], "summary": manifest["summary"], "invariants": manifest["invariants"],
                      "content_fingerprint": manifest["output_content_fingerprint"],
                      "manifest": str(manifest_path.resolve())}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
