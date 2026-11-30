"""Counterexamples from the Round 1 ledger using synthetic SQL and graph inputs."""
import pytest

from plugins.db_kb.clustering_lab import build_phase1_enrichment_bundle, prepare_case, rank_variants
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features
from plugins.db_kb.clustering_lab.sql_writes import static_writes
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.shard_clustering.stages import horizontal_stages, sibling_pairs


def test_routine_steps_keep_order_and_evidence_without_executing_quoted_sql(tmp_path):
    source = tmp_path / 'materials'
    source.mkdir()
    (source / 'tables.sql').write_text(
        'CREATE TABLE test.first(id INT);\nCREATE TABLE test.second(id INT);\n'
        'CREATE TABLE test.spare(id INT);\n', encoding='utf8')
    sql = """CREATE FUNCTION test.build() RETURNS void AS $routine$
    BEGIN
    -- INSERT INTO test.spare SELECT * FROM test.fake;
    EXECUTE 'UPDATE test.spare SET id=1';
    INSERT INTO test.first SELECT id FROM test.raw;
    INSERT INTO test.second SELECT id FROM test.first;
    END; $routine$ LANGUAGE plpgsql;
    """
    (source / 'routine.sql').write_text(sql, encoding='utf8')
    prepare_asset_processing(source, tmp_path / 'bundle')
    root = tmp_path / 'case'
    case = prepare_case(tmp_path / 'bundle', root)
    bundle = build_phase1_enrichment_bundle(root)
    routine = next(v for v in bundle['statement_roles']['statements'].values() if v['is_routine_op'])
    assert routine['write_tables'] == ['test.first', 'test.second']
    assert [s['read_tables'] for s in routine['body_steps']] == [['test.raw'], ['test.first']]
    units = [u for u in bundle['sql_logical_units']['logical_units'] if routine['unit_id'] in u['statement_unit_ids']]
    assert len({u['logical_unit_id'] for u in units}) == 2
    assert all(u['unit_type'] == 'table_transformation' for u in units)
    assert any(e['via_canonical_table'] == 'test.first' for e in bundle['sql_logical_units']['intra_file_step_edges'])
    bodies = {u['unit_id']: (root/u['text_path']).read_text(encoding='utf8') for u in case['evidence_units']}
    features = build_feature_set(case, bodies)
    names = {n['node_id']: n['table_name'] for n in case['tables']}
    table_names = {o['object_id']: names[o['native_id']] for o in features['objects'] if o['kind'] == 'table'}
    projection = project_features(features, ['S'])
    writes = {table_names[row['object_id']]: row['value']['has_data_mutation_write']
              for row in projection['rows'] if isinstance(row['value'], dict) and 'has_data_mutation_write' in row['value']}
    assert writes == {'test.first': True, 'test.second': True, 'test.spare': False}
    assert all('has_data_mutation_write' not in row['value'] for row in project_features(features, ['D'])['rows'])


@pytest.mark.parametrize('sql,op,mutation', [
    ('MERGE INTO ops.out USING ops.src ON true WHEN MATCHED THEN UPDATE SET x=1', 'MERGE_INTO', True),
    ('UPDATE ops.out SET id=4 FROM ops.src', 'UPDATE', True),
    ('CREATE TABLE ops.out AS (SELECT id FROM ops.src)', 'CREATE_TABLE', True),
    ('CREATE TABLE ops.out (id INT)', 'CREATE_TABLE', False),
])
def test_static_write_roles(sql, op, mutation):
    step, = static_writes(sql)
    assert (step['target'], step['op_type'], step['mutation']) == ('ops.out', op, mutation)


def test_two_routines_in_one_frozen_locator_have_distinct_scopes():
    sql = """CREATE FUNCTION f() RETURNS void AS $$ BEGIN
    INSERT INTO ops.a SELECT * FROM ops.input; END; $$ LANGUAGE plpgsql;
    CREATE FUNCTION g() RETURNS void AS $body$ BEGIN
    EXECUTE $text$UPDATE ops.fake SET id=0;$text$;
    INSERT INTO ops.b SELECT * FROM ops.a; END; $body$ LANGUAGE plpgsql;"""
    assert [(step['target'], step['routine_index']) for step in static_writes(sql)] == [('ops.a', 1), ('ops.b', 2)]


def test_consumer_fanout_distinguishes_shared_hubs_from_preparation_tables():
    from plugins.db_kb.clustering_lab.flow_structure import dispersed_consumers

    targets = {'prep', 'main', 'aux', 'other'}
    writes = {'a': {'main', 'aux'}, 'b': {'main'}, 'c': {'main', 'other'}}
    assert not dispersed_consumers('prep', writes, writes, targets)
    writes['d'] = {'other'}
    assert dispersed_consumers('prep', writes, writes, targets)


def test_horizontal_cut_keeps_parallel_tracks_and_flat_batches():
    from collections import defaultdict
    names = [f's{i}{suffix}' for i in range(8) for suffix in ('', '_alternate')]
    forward = defaultdict(set)
    for suffix in ('', '_alternate'):
        for i in range(7):
            forward[f's{i}{suffix}'].add(f's{i+1}{suffix}')
    projection = {'rows': [{'channel': 'D', 'object_id': n, 'value': 'demo.' + n} for n in names]}
    pairs = sibling_pairs(projection, forward)
    assert len(pairs) == 8
    params = {'max_shard_active_tables': 8, 'min_stage_split_tables': 2}
    groups, decisions = horizontal_stages(tuple(names), forward, pairs, params)
    assert decisions and len(groups) == 2
    assert all(any(a in g and b in g for g in groups) for a,b in pairs)
    flat = {names[0]: set(names[1:])}
    assert horizontal_stages(tuple(names), flat, [], params)[1] == []
    # The unobserved edges of a procedural sister track must not be invented.
    # A common read/write job can corroborate the pairs solely for grouping.
    incomplete = {k:v for k,v in forward.items() if '_alternate' not in k}
    assert sibling_pairs(projection, incomplete) == []
    jobs = {n: {'job'} for n in names if '_alternate' in n}
    assert set(sibling_pairs(projection, incomplete, jobs)) == set(pairs)


def test_stage_handoff_credited_only_for_forward_cut_with_distinct_work(tmp_path):
    source = tmp_path / 'materials'
    source.mkdir()
    sql = ''.join(f'CREATE TABLE demo.t{i}(id INT);\nINSERT INTO demo.t{i} SELECT id FROM demo.t{i-1};\n'
                  for i in range(1, 7))
    (source / 'flow.sql').write_text(sql, encoding='utf8')
    (source / 'check.sql').write_text(''.join(f'SELECT id FROM demo.t{i};\n' for i in range(1, 7)), encoding='utf8')
    prepare_asset_processing(source, tmp_path / 'bundle')
    case = prepare_case(tmp_path / 'bundle', tmp_path / 'case')
    facts = build_phase1_enrichment_bundle(tmp_path / 'case')
    nodes = {int(t['table_name'][-1]):t['node_id'] for t in case['tables'] if t['node_id'] in case['target_node_ids']}
    family = next(f['family_id'] for f in case['families'] if 'flow.sql' in f['metadata']['files'])

    def partition(*groups):
        return {'clusters': [{'cluster_id': str(i), 'member_ids': [nodes[n] for n in g],
                              'family_ids': [family], 'rationale': 'Synthetic stage'} for i,g in enumerate(groups)]}

    variants = {'stages':partition([1,2,3],[4,5,6]), 'torn':partition([1,3,5],[2,4,6]),
                'giant':partition([1,2,3,4,5,6])}
    ranks = rank_variants(variants, case=case, phase1_bundle=facts, config={
        'size_and_duplication_soft_metrics': {'per_shard_active_core_tables': {'max_comfort': 3}}})
    dim = lambda v,k: ranks['variant_reports'][v]['dimensions'][k]['sub_metrics']
    assert dim('giant','D2_boundary_interface')['uncut_overloaded_shards'] == ['0']
    assert dim('stages','D1_dataflow_clarity')['credited_stage_handoffs'] > 0
    assert dim('torn','D1_dataflow_clarity')['credited_stage_handoffs'] == 0
    assert dim('stages','D2_boundary_interface')['interface_table_explicitness'] == 1
    duplication = dim('stages','D3_balance_and_duplication')
    assert duplication['script_family_dup_rate'] > duplication['effective_script_family_dup_rate'] == 0


def test_round_handoff_refuses_mixed_inputs_and_preserves_completed_output(tmp_path):
    from plugins.db_kb.clustering_lab import run_experiment
    from plugins.db_kb.clustering_lab.contracts import read_json, write_json
    from scripts.review_phase3_round import review_round

    source = tmp_path / 'materials'
    source.mkdir()
    (source / 'seed.sql').write_text('CREATE TABLE demo.seed(id INT);', encoding='utf8')
    prepare_asset_processing(source, tmp_path / 'bundle')
    case_root = tmp_path / 'case'
    prepare_case(tmp_path / 'bundle', case_root)
    control = tmp_path / 'control'
    run_experiment(case_root, control)
    path = control / 'result.json'
    out = tmp_path / 'round'
    manifest = review_round(case_root, out, 2, {'control': path})
    from plugins.db_kb.clustering_lab import load_phase2_config
    assert manifest['reference_csv_sha256'] is None and manifest['phase2_eval_version'] == load_phase2_config()['evaluation_config_version']
    assert (out / 'round2_cluster_breakdown.md').is_file()
    with pytest.raises(FileExistsError):
        review_round(case_root, out, 2, {'control': path})
    write_json(path, {**read_json(path), 'case_id': 'wrong-case'})
    with pytest.raises(ValueError, match='fingerprint differs'):
        review_round(case_root, tmp_path / 'mismatched', 2, {'control': path})
    assert not (tmp_path / 'mismatched').exists()
