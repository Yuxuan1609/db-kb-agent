"""Compare raw v1, schema-aligned v1, and topology refinement on frozen materials."""
from pathlib import Path
import argparse
import json
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.db_kb.clustering_lab.contracts import load_case, read_json, write_json, separate, file_hash
from plugins.db_kb.clustering_lab.features import validate_feature_set, project_features
from plugins.db_kb.clustering_lab.runner import run_experiment
from plugins.db_kb.clustering_lab.observations import describe_partition, render_observations
from plugins.db_kb.schema_alignment import VERSION, align_features, schema_inventory
from plugins.db_kb.shard_clustering.deterministic import deterministic_strategy, resolve_parameters
from plugins.db_kb.shard_clustering.topology import topology_strategy, resolve_parameters as resolve_topology
from plugins.db_kb.processing import replan_asset_processing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('case', 'features', 'output'):
        parser.add_argument('--' + option, required=True)
    parser.add_argument('--bundle', help='Optional verified processing bundle for both aligned execution plans')
    parser.add_argument('--schema-alignment', help='Material-scoped JSON; alternatively specify one group below')
    parser.add_argument('--canonical-schema')
    parser.add_argument('--equivalent-schema', action='append', default=[])
    parser.add_argument('--preferred-schema', action='append', default=[])
    parser.add_argument('--alignment-note', default='Mapping supplied explicitly for this material package.')
    parser.add_argument('--relationship', choices=['migration', 'equivalent'], default='migration')
    parser.add_argument('--topology-weight', type=float, default=0.18)
    parser.add_argument('--max-execution-shards', type=int, default=50)
    args = parser.parse_args()
    case = load_case(args.case)
    raw = read_json(args.features)
    validate_feature_set(raw, case)
    if raw['preprocessing'].get('schema_alignment'):
        raise ValueError('The raw reference feature set must not already be schema-aligned')
    if args.schema_alignment:
        if args.canonical_schema or args.equivalent_schema or args.preferred_schema:
            raise ValueError('Choose either a config file or explicit schema names')
        config = read_json(args.schema_alignment)
    else:
        config = {'version': VERSION, 'groups': [{'canonical_schema': args.canonical_schema,
                  'schemas': [args.canonical_schema, *args.equivalent_schema], 'relationship': args.relationship,
                  'preferred_schemas': args.preferred_schema, 'note': args.alignment_note}]}
    inventory = schema_inventory(case, config)
    aligned = align_features(raw, case, config)
    output = separate(args.output, args.case, args.features, *([args.bundle] if args.bundle else []),
                      *([args.schema_alignment] if args.schema_alignment else []))
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / 'schema_alignment.json', inventory['config'])
    write_json(output / 'schema_inventory.json', inventory)
    write_json(output / 'aligned_features.json', aligned)
    trials = [('raw_v1', raw, deterministic_strategy, 'deterministic_dual_view', resolve_parameters(), None),
              ('aligned_v1', aligned, deterministic_strategy, 'deterministic_dual_view', resolve_parameters(), args.max_execution_shards),
              ('aligned_topology', aligned, topology_strategy, 'topology_refinement',
               resolve_topology({'topology_weight': args.topology_weight}), args.max_execution_shards)]
    reports = []
    for name, features, strategy, algorithm, parameters, limit in trials:
        projection = project_features(features, ['S', 'D', 'T', 'P'])
        trial = {'trial_id': name, 'channels': projection['channels'], 'fusion': parameters['fusion'],
                 'projection_id': projection['projection_id'], 'embedding': 'disabled'}
        report = run_experiment(args.case, output / name, strategy=strategy, algorithm_id=algorithm,
                                algorithm_version='1', parameters=parameters, feature_set=features,
                                trial=trial, max_clusters=limit)
        result = read_json(output / name / 'result.json')['result']
        manifest = read_json(output / name / 'manifest.json')
        logical_by_native = {native: o['object_id'] for o in features['objects'] if o['kind'] == 'table'
                             for native in o.get('native_ids', [o['native_id']])}
        logical_sizes = [len({logical_by_native[n] for n in c['member_ids']}) for c in result['clusters']]
        entry = {'trial': name, 'projection_id': projection['projection_id'],
                 'natural_core_clusters': manifest['natural_core_clusters'], 'core_clusters': len(result['clusters']),
                 'size': report['size'], 'singletons': sum(len(c['member_ids']) == 1 for c in result['clusters']),
                 'topology_merges': sum(d.get('phase') == 'topology_refinement' for d in result['decisions']),
                 'forced_core_merges': sum(d.get('phase') == 'execution_cap' for d in result['decisions'])}
        entry['logical_size'] = {'min': min(logical_sizes, default=0), 'max': max(logical_sizes, default=0),
                                 'median': statistics.median(logical_sizes) if logical_sizes else 0}
        entry['topology_diagnostics'] = [d for d in result['decisions'] if d.get('phase') == 'topology_summary']
        plan = None
        if args.bundle and name != 'raw_v1':
            execution = replan_asset_processing(args.bundle, output / name / 'execution',
                schema_alignment=inventory['config'], algorithm=algorithm, clustering_parameters=parameters,
                max_execution_shards=args.max_execution_shards)
            plan = read_json(output / name / 'execution/processing_plan.json')
            expected = sorted(sorted(c['member_ids']) for c in result['clusters'])
            actual = sorted(sorted(t['core_node_ids']) for t in plan['tasks'] if t['core_node_ids'])
            if expected != actual:
                raise ValueError('Offline experiment and execution core partitions differ')
            entry.update(execution_tasks=execution['tasks'], partition_matches_execution=True,
                         tasks_before_convergence=plan['parameters']['tasks_before_count_convergence'],
                         physical_catalog_unchanged=plan['baseline_fingerprint'] == read_json(Path(args.bundle) / 'processing_plan.json')['baseline_fingerprint'])
        observations = describe_partition(case, result, processing_plan=plan)
        write_json(output / name / 'observations.json', observations)
        (output / name / 'observations.md').write_text(render_observations(observations), encoding='utf-8')
        reports.append(entry)
        print(json.dumps(entry, ensure_ascii=False), flush=True)
    summary = {'case_id': case['case_id'], 'schema_alignment_id': inventory['config_id'],
               'schema_alignment': aligned['preprocessing']['schema_alignment'], 'trials': reports,
               'aligned_inputs_identical': reports[1]['projection_id'] == reports[2]['projection_id'],
               'quality_scored': False, 'llm_called': False, 'merged_to_main': False}
    repo = Path(__file__).resolve().parents[1]
    dependencies = [Path(__file__), repo / 'plugins/db_kb/schema_alignment.py', repo / 'plugins/db_kb/processing.py',
                    repo / 'plugins/db_kb/processing_planner.py', repo / 'plugins/db_kb/processing_capacity.py',
                    repo / 'plugins/db_kb/clustering_lab/features.py', repo / 'plugins/db_kb/clustering_lab/runner.py',
                    *sorted((repo / 'plugins/db_kb/shard_clustering').glob('*.py'))]
    summary['implementation_fingerprints'] = {p.relative_to(repo).as_posix(): file_hash(p) for p in dependencies}
    write_json(output / 'comparison.json', summary)
    lines = ['# Schema 对齐与拓扑辅助聚类对照', '',
             '固定冻结材料、词法/业务权重和路由；对齐后的两组使用相同投影，仅聚类策略不同。', '',
             '| 试验 | 自然核心簇 | 最终核心簇 | 单表簇 | 最大原始表数 | 最大逻辑表数 | 执行任务 | 拓扑合并 | 强制核心合并 |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for r in reports:
        sizes = r['size']
        lines.append(f"| {r['trial']} | {r['natural_core_clusters']} | {r['core_clusters']} | {r['singletons']} | {sizes.get('max')} | {r['logical_size']['max']} | {r.get('execution_tasks', '未重跑')} | {r['topology_merges']} | {r['forced_core_merges']} |")
    lines += ['', '原始 v1 为未施加调度上限的历史算法对照。对齐组总执行 Shard 上限为配置值，20 不进入算法。',
              '本轮仅记录成员、数量和执行一致性，不评分或宣称质量提升。各组 observations.md 保留成员明细。',
              '拓扑版本以 v1 为初始分区，复用现有 SCC/DAG 排序，按加权依赖边界收益做局部凝聚；不是论文完整复现。',
              '压缩路径成员仅作无序上下文关联；原资产、来源证据和冻结输入均保留。']
    (output / 'comparison.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
