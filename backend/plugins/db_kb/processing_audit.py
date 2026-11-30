"""Offline construction audits and reproducibility comparison; no model calls."""
import argparse
from collections import Counter
import json
from pathlib import Path

from .asset_loader import load_knowledge_assets
from .clustering_lab.contracts import contained, read_json, write_json
from .processing_contracts import canonical_hash, catalog_fingerprint, validate_processing_plan
from .shard_reads import merge_ranges


def audit_preparation(bundle, *, baseline_plan=None):
    bundle = Path(bundle).resolve()
    plan = read_json(bundle / 'processing_plan.json')
    catalog = contained(bundle, plan['candidate_catalog'])
    if catalog_fingerprint(catalog) != plan['baseline_fingerprint']:
        raise ValueError('Catalog differs from frozen preparation')
    assets = load_knowledge_assets(catalog)
    validate_processing_plan(plan, assets)
    index = read_json(contained(bundle, plan['evidence_manifest']))
    if canonical_hash(index['source_files']) != plan['source_fingerprint']:
        raise ValueError('Source inventory differs from frozen preparation')
    units = {u['unit_id']: u for u in index['units']}
    tasks, diagnostics = [], []
    for task in plan['tasks']:
        reading = task.get('required_evidence_ranges', {})
        if reading and set(reading) != set(task['primary_evidence_unit_ids']):
            raise ValueError(f"Required range coverage differs from primary units: {task['shard_id']}")
        cost = 0
        for uid, ranges in reading.items():
            if uid not in task['candidate_evidence_unit_ids'] or uid not in units:
                raise ValueError('Reading plan crosses authorized evidence scope')
            for span in ranges:
                if (not isinstance(span, list) or len(span) != 2 or any(type(x) is not int for x in span)
                        or not 0 <= span[0] < span[1] <= units[uid]['char_count']):
                    raise ValueError(f'Invalid frozen reading range: {uid}')
            cost += sum(hi - lo for lo, hi in merge_ranges(ranges))
        if reading and cost != task['planned_range_chars']:
            raise ValueError('Reading cost is not the range union')
        tasks.append({'shard_id': task['shard_id'], 'scope': 'core' if task['core_node_ids'] else 'deferred',
                      'physical_nodes': len(set(task['owned_node_ids']) - assets.pipeline_subgraphs.keys()),
                      'pipelines': len(set(task['owned_node_ids']) & assets.pipeline_subgraphs.keys()),
                      'primary_chars': cost, 'primary_units': len(reading),
                      'whole_unit_fallbacks': [uid for uid, row in task.get('reading_plan', {}).items() if row.get('fallback')],
                      'review_large_source': cost > 200000})
    inherited_changes = []
    if baseline_plan is not None:
        previous = read_json(baseline_plan) if not isinstance(baseline_plan, dict) else baseline_plan
        for nid, record in assets.nodes.items():
            if record.raw['object'].get('type') == 'temp_pipeline':
                continue
            old = previous['ownership']['nodes'].get(nid)
            if old != plan['ownership']['nodes'][nid]:
                inherited_changes.append({'node_id': nid, 'previous_owner': old, 'owner': plan['ownership']['nodes'][nid]})
        if inherited_changes:
            diagnostics.append({'code': 'physical_owner_changed', 'changes': inherited_changes})
    migration_file = bundle / 'pipeline_migration.json'
    migration = read_json(migration_file) if migration_file.is_file() else {}
    pipes = assets.pipeline_subgraphs
    return {'schema_version': 'pipeline-audit/1', 'plan_id': plan['plan_id'],
            'source_fingerprint': plan['source_fingerprint'], 'catalog_fingerprint': plan['baseline_fingerprint'],
            'counts': {'physical_nodes': len(assets.nodes) - len(pipes), 'pipelines': len(pipes),
                       'physical_nodes_with_fields': sum(bool(n.raw.get('fields')) for n in assets.nodes.values()),
                       'edges_by_level': dict(Counter(e.raw.get('lineage_level', e.raw['kind']) for e in assets.edges.values())),
                       'texts': len(assets.texts), 'core_tasks': sum(bool(t['core_node_ids']) for t in plan['tasks']),
                       'deferred_tasks': sum(not t['core_node_ids'] for t in plan['tasks']),
                       'retired_compressed_edges': len(migration.get('retired_edges', [])),
                       'migration_pending': len(migration.get('pending', [])),
                       'physical_owner_changes': len(inherited_changes)},
            'sql_statuses': dict(Counter(u['sql_structure']['status'] for u in units.values() if 'sql_structure' in u)),
            'pipeline_diagnostics': dict(Counter(d['code'] for graph in pipes.values() for d in graph['diagnostics'])),
            'pipeline_fingerprints': {pid: graph['structure_fingerprint'] for pid, graph in sorted(pipes.items())},
            'primary_chars': sum(t['primary_chars'] for t in tasks if t['scope'] == 'core'),
            'tasks': sorted(tasks, key=lambda t: (-t['primary_chars'], t['shard_id'])),
            'diagnostics': diagnostics, 'llm_called': False, 'business_summary_accuracy': 'deferred_manual_review'}


def compare_preparations(left, right):
    first, second = audit_preparation(left), audit_preparation(right)
    keys = ('plan_id', 'source_fingerprint', 'catalog_fingerprint', 'pipeline_fingerprints', 'tasks', 'counts')
    differences = [key for key in keys if first[key] != second[key]]
    return {'schema_version': 'pipeline-reproducibility/1', 'equal': not differences,
            'compared': list(keys), 'differences': differences,
            'left_plan_id': first['plan_id'], 'right_plan_id': second['plan_id']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    audit = commands.add_parser('bundle')
    audit.add_argument('bundle', type=Path)
    audit.add_argument('--baseline-plan', type=Path)
    compare = commands.add_parser('compare')
    compare.add_argument('left', type=Path)
    compare.add_argument('right', type=Path)
    for command in (audit, compare):
        command.add_argument('--output', type=Path)
    args = parser.parse_args()
    try:
        result = (audit_preparation(args.bundle, baseline_plan=args.baseline_plan) if args.command == 'bundle'
                  else compare_preparations(args.left, args.right))
        if args.output:
            protected = [args.bundle] if args.command == 'bundle' else [args.left, args.right]
            if args.output.exists() or any(args.output.resolve().is_relative_to(p.resolve()) for p in protected):
                raise ValueError('Write the audit to a fresh path outside the frozen bundles')
            write_json(args.output, result)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'compare' and not result['equal']:
        parser.exit(1)


if __name__ == '__main__':
    main()
