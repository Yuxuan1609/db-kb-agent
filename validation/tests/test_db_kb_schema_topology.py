"""Schema identity, topology refinement, and execution limits on synthetic facts."""
from copy import deepcopy
import random

import pytest

from plugins.db_kb.schema_alignment import VERSION, align_features, resolve_alignment, schema_inventory
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features, restore_result
from plugins.db_kb.shard_clustering.deterministic import deterministic_strategy
from plugins.db_kb.shard_clustering.topology import topology_strategy
from plugins.db_kb.shard_clustering.capacity import limit_clusters
from plugins.db_kb.processing_capacity import converge_independent_tasks


def configuration():
    return {'version': VERSION, 'groups': [{'schemas': ['legacy', 'prod'], 'canonical_schema': 'prod',
            'relationship': 'migration', 'preferred_schemas': ['prod'], 'note': 'Confirmed migration; preserve physical names.'}]}


def case_fixture():
    names = {'old_a': 'legacy.a', 'new_a': 'prod.a', 'new_b': 'prod.b',
             'old_mid': 'legacy.middle', 'other_a': 'other.a'}
    return {'case_id': 'case_test', 'target_node_ids': sorted(names),
            'tables': [{'node_id': nid, 'table_name': name, 'metadata': {'title': name, 'fields': []},
                        'sql_facts': {}, 'evidence_unit_ids': []} for nid, name in names.items()],
            'families': [{'family_id': 'family', 'metadata': {'files': ['pipeline.sql'],
                          'read_tables': ['prod.a', 'prod.middle'], 'written_tables': ['prod.b']}, 'evidence_unit_ids': []}],
            'documents': [], 'evidence_units': [], 'provenance': {'source_fingerprint': 'fixed'},
            'sql_view': {'compressed_lineage_edges': [{'from_table': 'prod.a', 'to_table': 'prod.b',
                                                      'via_compressed_tables': ['prod.middle', 'prod.unrepresented']}]}}


def run(strategy, projection, parameters=None):
    return strategy(projection, parameters=parameters or {}, rng=random.Random(0), features={'status': 'disabled'})


def memberships(result):
    return sorted(tuple(sorted(c['member_ids'])) for c in result['clusters'])


def test_alignment_collapses_only_confirmed_names_and_restores_every_native_target():
    case = case_fixture()
    original = deepcopy(case)
    raw = build_feature_set(case, {})
    before = deepcopy(raw)
    aligned = align_features(raw, case, configuration())
    assert case == original and raw == before
    assert len(aligned['objects']) == len(raw['objects']) - 1
    tables = {o.get('canonical_name'): o for o in aligned['objects'] if o['kind'] == 'table'}
    assert tables['prod.a']['physical_names'] == ['legacy.a', 'prod.a']
    assert tables['prod.a']['preferred_names'] == ['prod.a']
    assert tables['other.a']['native_ids'] == ['other_a']
    result = restore_result(run(deterministic_strategy, project_features(aligned, ['S', 'D', 'T', 'P'])), aligned)
    assert sorted(n for c in result['clusters'] for n in c['member_ids']) == case['target_node_ids']
    assert any({'old_a', 'new_a'} <= set(c['member_ids']) for c in result['clusters'])
    # Alias resolution bridges a compressed intermediate without inventing its order.
    structural = [r['value'] for r in aligned['rows'] if r['channel'] == 'S']
    assert any(v.get('relation') == 'processing_path_context' and tables['prod.middle']['object_id'] in v['object_ids'] for v in structural)
    edges = [(r['object_id'], n) for r in aligned['rows'] if isinstance(r['value'], dict)
             and r['value'].get('relation') == 'lineage' for n in r['value']['object_ids']]
    assert edges == [(tables['prod.a']['object_id'], tables['prod.b']['object_id'])]
    assert align_features(raw, case, {'version': VERSION, 'groups': []}) == raw
    case['target_node_ids'].remove('new_a')
    aligned = build_feature_set(case, {}, schema_alignment=configuration())
    result = restore_result(run(deterministic_strategy, project_features(aligned, ['S', 'D', 'T', 'P'])), aligned)
    assert sorted(n for c in result['clusters'] for n in c['member_ids']) == case['target_node_ids']


def test_inventory_suggests_but_does_not_apply_and_config_errors_fail_early():
    report = schema_inventory(case_fixture(), configuration())
    assert any('other' in c['schemas'] and c['status'] == 'unconfirmed_not_applied' for c in report['candidates'])
    for change in ('overlap', 'unknown', 'canonical', 'preferred'):
        config = configuration()
        if change == 'overlap':
            config['groups'].append(deepcopy(config['groups'][0]))
        elif change == 'unknown':
            config['groups'][0]['schemas'].append('absent')
        elif change == 'canonical':
            config['groups'][0]['canonical_schema'] = 'absent'
        else:
            config['groups'][0]['preferred_schemas'] = ['absent']
        with pytest.raises(ValueError):
            schema_inventory(case_fixture(), config)


def chain_projection():
    first, second = [f'a{i}' for i in range(8)], [f'b{i}' for i in range(8)]
    targets = first + second + ['isolated']
    edges = list(zip(first, first[1:])) + list(zip(second, second[1:]))
    return {'target_node_ids': targets, 'objects': [{'object_id': n, 'kind': 'table', 'is_target': True} for n in targets],
            'rows': [{'object_id': a, 'channel': 'S', 'value': {'relation': 'lineage', 'object_ids': [b]}} for a, b in edges],
            'channels': ['S'], 'business_profiles': []}


def test_topology_consolidates_chains_without_joining_disconnected_flows_and_zero_is_ablation():
    projection = chain_projection()
    reference = run(deterministic_strategy, projection)
    disabled = run(topology_strategy, projection, {'topology_weight': 0})
    assert memberships(disabled) == memberships(reference)
    assert disabled['decisions'] == reference['decisions']
    candidate = run(topology_strategy, projection)
    assert len(candidate['clusters']) < len(reference['clusters'])
    assert memberships(candidate) == [tuple(f'a{i}' for i in range(8)), tuple(f'b{i}' for i in range(8)), ('isolated',)]
    for key in ('objects', 'rows', 'target_node_ids'):
        projection[key].reverse()
    assert run(topology_strategy, projection) == candidate


def test_forced_count_convergence_is_logged_and_preserves_coverage():
    projection = chain_projection()
    original = run(deterministic_strategy, projection)
    result = limit_clusters(original, projection, 2)
    assert len(result['clusters']) == 2 and len(original['clusters']) > 2
    assert sorted(n for c in result['clusters'] for n in c['member_ids']) == sorted(projection['target_node_ids'])
    assert any(d.get('phase') == 'execution_cap' for d in result['decisions'])
    with pytest.raises(ValueError):
        limit_clusters(original, projection, True)


def test_independent_material_convergence_retains_ownership_and_internal_groups():
    tasks = [{'shard_id': name, 'kind': 'tables' if name == 'core' else 'text',
              'core_node_ids': ['node'] if name == 'core' else [],
              'owned_node_ids': ['node'] if name == 'core' else [], 'owned_edge_ids': [],
              'owned_text_ids': [] if name == 'core' else [name], 'readonly_text_ids': []}
             for name in ('core', 'doc1', 'doc2')]
    ownership = {'nodes': {'node': 'core'}, 'edges': {}, 'texts': {'doc1': 'doc1', 'doc2': 'doc2'}}
    units = {'u1': {'source_version_id': 'source'}, 'u2': {'source_version_id': 'source'}}
    diagnostics = converge_independent_tasks(tasks, ownership, {}, units,
                                             {'doc1': {'u1'}, 'doc2': {'u2'}}, {'node': {'u1': 1}}, 1)
    assert len(tasks) == 1 and tasks[0]['core_node_ids'] == ['node']
    assert tasks[0]['owned_text_ids'] == ['doc1', 'doc2']
    assert set(ownership['texts'].values()) == {'core'}
    assert len(diagnostics) == 2 and tasks[0]['absorbed_material_groups']


def test_alignment_reaches_dossiers_and_runner_without_rewriting_query_names(tmp_path):
    import json
    from plugins.db_kb.processing import prepare_asset_processing, replan_asset_processing
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.processing_contracts import catalog_fingerprint, compute_plan_id, validate_processing_plan
    from plugins.db_kb.processing_runner import _task_context

    source = tmp_path / 'materials'
    source.mkdir()
    (source / 'ddl.sql').write_text('CREATE TABLE legacy.output(id INT);', encoding='utf-8')
    (source / 'flow.sql').write_text('CREATE TABLE prod.output(id INT); INSERT INTO prod.output SELECT id FROM prod.raw;', encoding='utf-8')
    bundle = tmp_path / 'bundle'
    prepare_asset_processing(source, bundle, schema_alignment=configuration())
    original = catalog_fingerprint(bundle / 'candidate_catalog')
    plan = json.loads((bundle / 'processing_plan.json').read_text(encoding='utf-8'))
    assets = load_knowledge_assets(bundle / 'candidate_catalog')
    names = {n.raw['object']['fully_qualified_name'] for n in assets.nodes.values()}
    assert {'legacy.output', 'prod.output'} <= names
    task = next(t for t in plan['tasks'] if t['core_node_ids'])
    context = _task_context(task, assets)
    assert context['schema_alignment']['groups']
    assert {'legacy.output', 'prod.output'} <= {n['object']['fully_qualified_name'] for n in context['owned']['nodes']}
    output = tmp_path / 'replanned'
    replan_asset_processing(bundle, output, algorithm='topology_refinement')
    assert catalog_fingerprint(output / 'candidate_catalog') == original
    updated = json.loads((output / 'processing_plan.json').read_text(encoding='utf-8'))
    assert updated['clustering']['schema_alignment']['config'] == plan['clustering']['schema_alignment']['config']
    updated['parameters']['max_execution_shards'] = 0
    updated['plan_id'] = compute_plan_id(updated)
    with pytest.raises(ValueError, match='execution shard limit'):
        validate_processing_plan(updated, assets)
