"""Publish a separately validated candidate; never overwrite the frozen input."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.db_kb.catalog_migration import migrate_catalog


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--rules', type=Path)
    parser.add_argument('--groups', type=Path, help='Reviewed node_groups/edge_groups/text_groups JSON')
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--catalog-id')
    args = parser.parse_args(argv)
    rules = json.loads(args.rules.read_text(encoding='utf-8-sig')) if args.rules else None
    groups = json.loads(args.groups.read_text(encoding='utf-8-sig')) if args.groups else {}
    report = migrate_catalog(args.source, args.output, rules=rules, catalog_id=args.catalog_id,
                             report_path=args.report, **groups)
    print(json.dumps({key: value for key, value in report.items() if key not in {'nodes', 'edges', 'texts'}},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
