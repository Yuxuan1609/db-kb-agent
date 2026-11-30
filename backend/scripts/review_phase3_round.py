"""Score existing experiment results on one fact bundle and write the round's audit inputs."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.db_kb.clustering_lab import (
    build_partition_view, build_phase1_enrichment_bundle, load_case, load_phase2_config,
    rank_variants, render_ranking_markdown, validate_result,
)
from plugins.db_kb.clustering_lab.contracts import fingerprint, read_json, separate, write_json
from plugins.db_kb.schema_alignment import schema_inventory


def review_round(case_root, output, number, variants, *, alignment=None, reference=None):
    output = separate(output, case_root, *(p.parent for p in variants.values()))
    if type(number) is not int or number < 1 or not variants:
        raise ValueError('A positive round number and at least one variant are required')
    if output.exists():
        raise FileExistsError(output)
    case = load_case(case_root)
    alignment_id = schema_inventory(case, alignment)['config_id'] if alignment else None
    results, identities = {}, {}
    for name, path in variants.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError('Invalid variant ID')
        envelope = read_json(path)
        run = read_json(path.parent / 'manifest.json')
        result = envelope['result']
        if (envelope.get('case_id') != case['case_id'] or run.get('case_id') != case['case_id']
                or run.get('status') != 'completed' or run['result_fingerprint'] != fingerprint(result)
                or (run.get('schema_alignment') or {}).get('config_id') != alignment_id):
            raise ValueError(f'{name}: case, schema alignment or result fingerprint differs')
        validate_result(result, case, allow_unassigned=True)
        missing = set(case['target_node_ids']) - {n for c in result['clusters'] for n in c['member_ids']}
        if missing != set(result.get('unassigned_node_ids', ())):
            raise ValueError(f'{name}: implicit omissions must be declared')
        results[name] = result
        identities[name] = {k: run[k] for k in ('algorithm_id', 'algorithm_version', 'projection_id',
                                                 'parameters', 'seed', 'strategy_source_fingerprint', 'result_fingerprint')}
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix='.round-') as tmp:
        stage = Path(tmp) / 'report'
        facts = build_phase1_enrichment_bundle(case_root, schema_alignment=alignment, reference_csv_path=reference,
                                               output_dir=stage / 'facts')
        config = load_phase2_config()
        scores = rank_variants(results, case=case, phase1_bundle=facts, config=config)
        manifest = {'experiment_round_id': output.name, 'round': number, 'case_id': case['case_id'],
                    'fact_enrichment_version': facts['summary']['fact_enrichment_version'],
                    'phase2_eval_version': config['evaluation_config_version'],
                    'config_fingerprint': fingerprint(config), 'fact_fingerprint': fingerprint(facts),
                    'schema_alignment': alignment, 'variants': identities,
                    'reference_csv_sha256': (facts['external_reference'] or {}).get('reference_csv_sha256')}
        write_json(stage / 'manifest.json', manifest)
        prefix = f'round{number}_'
        write_json(stage / (prefix + 'ranking_and_diagnostics.json'), scores)
        (stage / (prefix + 'ranking_summary.md')).write_text(render_ranking_markdown(scores), encoding='utf-8')
        lines = [f'# Round {number} cluster breakdown', '', f"Case `{case['case_id']}`", '']
        for name, result in results.items():
            write_json(stage / f'{name}_result.json', {'case_id': case['case_id'], 'result': result})
            view = build_partition_view(case, result, facts)
            profiles = view['profiles_by_lid']
            lines.extend([f'## {name}', ''])
            for dim, report in scores['variant_reports'][name]['dimensions'].items():
                lines.append(f"- {dim} = {report['score']}, {json.dumps(report.get('sub_metrics', {}), ensure_ascii=False)}")
            lines.extend(['', '| Shard | Logical tables | Families | Transformation units | D4 labels |',
                          '| --- | --- | ---: | ---: | --- |'])
            external = (facts['external_reference'] or {}).get('logical_tables', {})
            for shard in view['shards']:
                members = shard['logical_member_ids']
                labels = Counter(label for lid in members for label in external.get(lid, {}).get('dim1_specific', []))
                cols = [shard['shard_id'], ', '.join(profiles[n]['canonical_name'] for n in members),
                        str(len(shard['family_ids'])), str(len(shard['transformation_logical_unit_ids'])), str(dict(labels))]
                lines.append('| ' + ' | '.join(cols) + ' |')
            missing = view['unassigned_active_core_lids'] + view['unassigned_optional_core_lids']
            lines.extend(['', 'Unassigned: ' + ', '.join(profiles[n]['canonical_name'] for n in missing), ''])
        (stage / (prefix + 'cluster_breakdown.md')).write_text('\n'.join(lines), encoding='utf-8')
        stage.rename(output)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--round', required=True, type=int)
    parser.add_argument('--variant', nargs=2, metavar=('ID', 'RESULT_JSON'), action='append', required=True)
    parser.add_argument('--schema-alignment', type=Path)
    parser.add_argument('--reference-csv', type=Path)
    args = parser.parse_args()
    variants = {name: Path(path) for name, path in args.variant}
    if len(variants) != len(args.variant):
        parser.error('Each variant requires a unique ID')
    review_round(args.case, args.output, args.round, variants, reference=args.reference_csv,
                 alignment=read_json(args.schema_alignment) if args.schema_alignment else None)


if __name__ == '__main__':
    main()
