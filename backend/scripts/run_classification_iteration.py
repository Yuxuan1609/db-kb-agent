"""Reproducible macro classification trials; no publication and no model calls."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.clustering_lab import load_case, validate_result
from plugins.db_kb.clustering_lab.contracts import fingerprint, read_json, write_json, file_hash
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features, restore_result
from plugins.db_kb.clustering_lab.macro_case import with_macro_graph, physical_result
from plugins.db_kb.shard_clustering.registry import get_strategy


def run(bundle, physical_case_root, output, alignment):
    if output.exists():
        raise FileExistsError(output)
    plan = read_json(bundle / 'processing_plan.json')
    assets = load_knowledge_assets(bundle / plan['candidate_catalog'])
    physical = load_case(physical_case_root)
    case = with_macro_graph(physical, assets, plan)
    bodies = {u['unit_id']: (physical_case_root / u['text_path']).read_text('utf-8') for u in case['evidence_units']}
    features = build_feature_set(case, bodies, schema_alignment=alignment)
    projection = project_features(features, ['S', 'D', 'T', 'P'])
    output.mkdir(parents=True)
    write_json(output / 'macro_case.json', case)
    write_json(output / 'features.json', features)
    write_json(output / 'projection.json', projection)
    variants = {'control_19': (deepcopy(case['baseline']), 'frozen_anchor_v2_control', '2', {})}
    for name, algorithm in [('macro_unweighted', 'anchor_relation_profile'), ('macro_cost', 'macro_anchor_cost'),
                            ('macro_basin', 'anchor_basin'),('macro_workload','macro_workload')]:
        descriptor = get_strategy(algorithm)
        parameters = descriptor.resolve_parameters({'defer_unattached_ddl': False})
        opaque = descriptor.strategy(deepcopy(projection), parameters=parameters, rng=random.Random(0),
            features={'status': 'disabled', 'case_id': case['case_id'], 'projection_id': projection['projection_id']})
        result = restore_result(opaque, features, projection['channels'])
        variants[name] = (result, algorithm, descriptor.algorithm_version, parameters)
    identities = {}
    for name, (result, algorithm, version, params) in variants.items():
        validate_result(result, case, allow_unassigned=True)
        physical_view = physical_result(result, physical)
        validate_result(physical_view, physical, allow_unassigned=True)
        write_json(output / f'{name}_result.json', {'case_id': case['case_id'], 'result': result})
        write_json(output / f'{name}_physical_result.json', {'case_id': physical['case_id'], 'result': physical_view})
        identities[name] = {'algorithm_id': algorithm, 'algorithm_version': version, 'parameters': params,
            'result_fingerprint': fingerprint(result), 'physical_result_fingerprint': fingerprint(physical_view),
            'clusters': len(result['clusters']), 'unassigned': result.get('unassigned_node_ids', [])}
    root=Path(__file__).resolve().parents[1]
    implementation = {p.relative_to(root).as_posix(): file_hash(p)
        for folder in ('plugins/db_kb','scripts','config/materials') for p in (root/folder).rglob('*')
        if p.is_file() and p.suffix in {'.py','.yaml','.json'}}
    manifest = {'experiment_round_id': output.name, 'round': 3, 'fact_enrichment_version': '1.1+macro-pipeline/2',
        'phase2_eval_version': '2.2', 'case_id': case['case_id'],
        'physical_case_id': physical['case_id'], 'graph_interface_version': 'macro-pipeline/2',
        'projection_id': projection['projection_id'], 'schema_alignment': alignment, 'seed': 0,
        'input_scope': 'controlled_projection_except_frozen_historical_control', 'external_reference_in_algorithm': False,
        'bundle_plan_id': plan['plan_id'], 'catalog_fingerprint': plan['baseline_fingerprint'],
        'implementation_fingerprints': implementation, 'variants': identities}
    write_json(output / 'manifest.json', manifest)
    print(json.dumps({k: {'clusters': v['clusters'], 'unassigned': len(v['unassigned'])} for k,v in identities.items()}))
    return manifest


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', required=True, type=Path)
    p.add_argument('--case', required=True, type=Path)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--schema-alignment', required=True, type=Path)
    a=p.parse_args()
    run(a.bundle.resolve(), a.case.resolve(), a.output.resolve(), read_json(a.schema_alignment))


if __name__ == '__main__':
    main()
