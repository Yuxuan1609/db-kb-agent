from collections import defaultdict
from copy import deepcopy

import pytest

from plugins.db_kb.clustering_lab.sql_writes import static_writes
from plugins.db_kb.physical_lineage import record_writes, trace_paths
from plugins.db_kb.pipeline_graph import (
    build_pipeline_graph, structural_fingerprint, trace_pipeline, validate_subgraph,
)


def make_graph(scripts, external, internal):
    hops, overwrites, units = {}, defaultdict(set), []
    for index, (name, text) in enumerate(scripts.items()):
        record_writes(hops, overwrites, name, text.encode(), text)
        version = next(h['source_version_id'] for h in hops.values() if h['rel_path'] == name)
        for number, step in enumerate(static_writes(text)):
            uid = f'unit_{index}_{number}'
            locator = {'lines': [step['start_line'], step['end_line']], 'statement_index': number + 1, 'write_index': 1}
            units.append({'unit_id': uid, 'source_version_id': version, 'rel_paths': [name],
                          'text_ids': [f'script_{index}'], 'sql_steps': [{**step,
                          'step_id': f'step_{index}_{number}', 'source_offsets': step['offsets'],
                          'evidence_unit_id': uid, 'locator': locator}]})
    _, folded, lineage = trace_paths(hops, external, set(internal), set(external), [], overwrites)
    nodes = {name: {'node_id': name, 'object': {'fully_qualified_name': name, 'type': 'table'},
                    'fields': [{'field_id': 'id', 'name': 'id'}]} for name in external}
    edges = {f'edge_{i}': {'edge_id': f'edge_{i}', 'kind': 'lineage', 'from_node_id': row['from_table'],
                          'to_node_id': row['to_table'], 'summary': 'legacy', 'basis': 'inferred'}
             for i, row in enumerate(folded)}
    corpus = {'physical_lineage': lineage, 'compressed_lineage_edges': folded,
              'internal_step_tables': internal}
    return nodes, edges, corpus, {'units': units}


def branching_graph():
    return make_graph({'run.sql': 'INSERT OVERWRITE db.tmp1 SELECT id FROM db.a;\n'
                                 'INSERT INTO db.early SELECT id FROM db.tmp1;\n'
                                 'INSERT OVERWRITE db.tmp2 SELECT x.id FROM db.tmp1 x JOIN db.b b ON x.id=b.id;\n'
                                 'INSERT INTO db.late SELECT id FROM db.tmp2;'},
                      ['db.a', 'db.b', 'db.early', 'db.late'], ['db.tmp1', 'db.tmp2'])


def test_pipeline_is_first_class_but_late_input_does_not_reach_early_output():
    source = branching_graph()
    original = deepcopy(source)
    result = build_pipeline_graph(*source)
    assert source == original
    assert len(result['subgraphs']) == 1
    pid, graph = next(iter(result['subgraphs'].items()))
    assert 'fully_qualified_name' not in result['nodes'][pid]['object']
    assert {(e['from_node_id'], e['to_node_id']) for e in result['edges'].values()} == {
        ('db.a', pid), ('db.b', pid), (pid, 'db.early'), (pid, 'db.late')}
    assert trace_pipeline(graph, 'db.b', 'db.early')['status'] == 'not_found'
    assert trace_pipeline(graph, 'db.b', 'db.late')['status'] == 'found'
    assert trace_pipeline(graph, 'db.a', 'db.early')['status'] == 'found'
    for record in graph['records'].values():
        if record['kind'] == 'step':
            assert record['write_local_id'] in graph['records']
            assert set(record['read_local_ids']) <= graph['records'].keys()
    assert len(result['migration']['retired_edges']) == 3


def test_overwrite_creates_a_new_state_without_old_source_dependencies():
    source = make_graph({'run.sql': 'INSERT INTO db.tmp SELECT id FROM db.old;\n'
                                   'INSERT OVERWRITE db.tmp SELECT id FROM db.new;\n'
                                   'INSERT INTO db.result SELECT id FROM db.tmp;'},
                        ['db.old', 'db.new', 'db.result'], ['db.tmp'])
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    assert trace_pipeline(graph, 'db.old', 'db.result')['status'] == 'not_found'
    assert trace_pipeline(graph, 'db.new', 'db.result')['status'] == 'found'


def test_append_retains_prior_rows_and_both_input_dependencies():
    source = make_graph({'run.sql': 'INSERT INTO db.tmp SELECT id FROM db.old;\n'
                                   'INSERT INTO db.tmp SELECT id FROM db.new;\n'
                                   'INSERT INTO db.result SELECT id FROM db.tmp;'},
                        ['db.old', 'db.new', 'db.result'], ['db.tmp'])
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    assert trace_pipeline(graph, 'db.old', 'db.result')['status'] == 'found'
    assert trace_pipeline(graph, 'db.new', 'db.result')['status'] == 'found'


def test_cross_file_temporary_name_does_not_prove_execution_order():
    source = make_graph({'first.sql': 'INSERT INTO db.tmp SELECT id FROM db.a;',
                         'second.sql': 'INSERT INTO db.result SELECT id FROM db.tmp;'},
                        ['db.a', 'db.result'], ['db.tmp'])
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    assert trace_pipeline(graph, 'db.a', 'db.result')['status'] == 'unknown'
    assert any(d['code'] == 'missing_local_writer' for d in graph['diagnostics'])


def test_direct_writer_survives_when_same_pair_has_a_compressed_path():
    source = make_graph({'run.sql': 'INSERT INTO db.tmp SELECT id FROM db.a;\n'
                                   'INSERT INTO db.result SELECT id FROM db.tmp;\n'
                                   'INSERT INTO db.result SELECT id FROM db.a;'},
                        ['db.a', 'db.result'], ['db.tmp'])
    result = build_pipeline_graph(*source)
    assert any(e['from_node_id'] == 'db.a' and e['to_node_id'] == 'db.result'
               and e['lineage_level'] == 'direct' for e in result['edges'].values())


def test_semantic_change_keeps_structure_identity_but_mutation_is_detected():
    result = build_pipeline_graph(*branching_graph())
    graph = next(iter(result['subgraphs'].values()))
    validate_subgraph(graph, nodes=result['nodes'])
    key = next(iter(graph['records']))
    graph['records'][key]['semantic'] = {'summary': 'checked'}
    assert structural_fingerprint(graph) == graph['structure_fingerprint']
    validate_subgraph(graph)
    graph['relations'][0]['to_local_id'] = 'made_up'
    with pytest.raises(ValueError, match='fingerprint'):
        validate_subgraph(graph)
    graph['structure_fingerprint'] = structural_fingerprint(graph)
    with pytest.raises(ValueError, match='endpoint'):
        validate_subgraph(graph)


def test_build_does_not_depend_on_input_dictionary_order():
    source = branching_graph()
    expected = build_pipeline_graph(*source)
    nodes, edges, corpus, evidence = deepcopy(source)
    evidence['units'].reverse()
    corpus['physical_lineage']['hops'] = dict(reversed(list(corpus['physical_lineage']['hops'].items())))
    corpus['compressed_lineage_edges'].reverse()
    result = build_pipeline_graph(dict(reversed(list(nodes.items()))), dict(reversed(list(edges.items()))), corpus, evidence)
    assert result['nodes'] == expected['nodes']
    assert result['edges'] == expected['edges']
    assert result['subgraphs'] == expected['subgraphs']


def test_locked_compressed_conclusion_is_preserved_as_a_pending_migration():
    source = branching_graph()
    edge_id = next(iter(source[1]))
    source[1][edge_id]['verification'] = {'verified_by': 'user_confirm'}
    result = build_pipeline_graph(*source)
    assert result['edges'][edge_id]['verification'] == {'verified_by': 'user_confirm'}
    pending = result['migration']['pending']
    assert len(pending) == 1 and pending[0]['reason'] == 'locked_legacy_conclusion'
    assert pending[0]['original_edge'] == source[1][edge_id]


def test_retired_edge_text_reference_preserves_scope_and_lock_as_pending():
    source = branching_graph()
    edge_id = next(iter(source[1]))
    raw = {'text_id': 'note', 'verification': {'locked': True}, 'claims': [
        {'claim_id': 'path_claim', 'statement': 'This particular dependency is confirmed.',
         'targets': [{'target_type': 'edge', 'target_id': edge_id}]}]}
    result = build_pipeline_graph(*source, text_assets={'note': raw})
    pending = result['migration']['pending']
    assert len(pending) == 1 and pending[0]['reason'] == 'locked_text_reference'
    assert pending[0]['original_text'] == raw
    assert pending[0]['references'][0]['path'] == ['claims', 0, 'targets', 0]
    assert pending[0]['references'][0]['pipeline_node_ids'] == list(result['subgraphs'])


def test_existing_pipeline_semantics_survive_an_identical_rebuild():
    source = branching_graph()
    result = build_pipeline_graph(*source)
    pid, graph = next(iter(result['subgraphs'].items()))
    local_id = next(iter(graph['records']))
    graph['records'][local_id]['semantic'] = {'summary': 'Reviewed local result', 'basis': 'verified'}
    result['nodes'][pid]['business_definition'] = 'Reviewed pipeline'
    result['nodes']['db.a']['fields'][0]['description'] = 'A new semantic description, same field identity'
    eid = next(iter(result['edges']))
    result['edges'][eid].update(summary='Human reviewed boundary meaning', basis='verified',
                                verification={'locked': True, 'verified_by': 'user_confirm'})
    repeated = build_pipeline_graph(result['nodes'], result['edges'], source[2], source[3],
                                    previous_subgraphs=result['subgraphs'])
    assert repeated['migration']['pending'] == []
    assert repeated['subgraphs'][pid]['records'][local_id]['semantic'] == graph['records'][local_id]['semantic']
    assert repeated['nodes'][pid]['business_definition'] == 'Reviewed pipeline'
    assert repeated['edges'][eid] == result['edges'][eid]
    with pytest.raises(ValueError, match='previous_subgraphs'):
        build_pipeline_graph(result['nodes'], result['edges'], source[2], source[3])


def test_retired_transformation_and_domain_references_are_explicit_pending():
    source = branching_graph()
    eid = next(iter(source[1]))
    source[1][eid]['transformation_id'] = 'legacy_conversion'
    raw = {'text_id': 'note', 'links': [{'target_type': 'transformation', 'target_id': 'legacy_conversion', 'role': 'describes'}]}
    result = build_pipeline_graph(*source, text_assets={'note': raw},
                                  metadata={'domains': {'topic': {'title': 'Old path', 'edge_ids': [eid]}}})
    assert {row['reason'] for row in result['migration']['pending']} == {
        'retired_edge_text_reference', 'retired_edge_domain_reference'}


def test_pipeline_local_fields_bind_to_the_step_instance_only():
    source = branching_graph()
    first = source[3]['units'][0]['sql_steps'][0]
    first['sql_structure'] = {'field_candidates': [
        {'table': 'db.tmp1', 'column': 'known', 'char_range': [1, 3], 'origin': 'write_target'},
        {'table': 'db.tmp2', 'column': 'unrelated', 'char_range': [4, 6], 'origin': 'sql_observed'}]}
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    record = graph['records'][graph['records'][first['step_id']]['write_local_id']]
    assert {f['field_id'] for f in record['fields']} == {'known'}
    other = [r for r in graph['records'].values() if r.get('physical_name') == 'db.tmp2']
    assert all(r['fields'] == [] for r in other)


def test_pipeline_ownership_preserves_physical_control_and_routes_step_work(tmp_path):
    from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge
    from plugins.db_kb.processing_planner import build_processing_tasks
    from plugins.db_kb.shard_clustering.integration import build_input

    source = branching_graph()
    nodes, edges, corpus, evidence = source
    corpus.update(table_lifecycle={'core_produced': ['db.early', 'db.late']},
                  tables={}, table_clusters=[], script_families={}, document_routing=[])
    clusters = {'clusters': [{'cluster_id': 'early_owner', 'member_ids': ['db.early']},
                             {'cluster_id': 'late_owner', 'member_ids': ['db.late']}]}
    units = evidence['units']
    for unit in units:
        unit.update(text='synthetic SQL', kind='sql_statement', locator=unit['sql_steps'][0]['locator'],
                    char_count=13, text_sha256='fixed', rel_path='run.sql')
    def assets(raw_nodes, raw_edges, subgraphs=None):
        return KnowledgeAssets(tmp_path, {'kb_id': 'test', 'domains': {}},
            {nid: DataObjectNode(raw) for nid, raw in raw_nodes.items()},
            {eid: ObjectRelationEdge(raw) for eid, raw in raw_edges.items()}, {}, {}, {}, {}, {}, {},
            pipeline_subgraphs=subgraphs or {})
    old = build_processing_tasks(assets(nodes, edges), corpus, units, clustering_result=clusters)
    result = build_pipeline_graph(*source)
    current = assets(result['nodes'], result['edges'], result['subgraphs'])
    new = build_processing_tasks(current, corpus, units, clustering_result=clusters,
                                 inherited_plan=old, step_worklists=True)
    for nid in nodes:
        assert new['ownership']['nodes'][nid] == old['ownership']['nodes'][nid]
    pid = next(iter(result['subgraphs']))
    owner = new['ownership']['nodes'][pid]
    task = next(t for t in new['tasks'] if t['shard_id'] == owner)
    assert set(task['primary_evidence_unit_ids']) == {u['unit_id'] for u in units}
    assert task['owned_pipeline_ids'] == [pid]
    assert pid not in task['owned_tables']
    assert task['pipeline_work'][pid]['cost']['step_count'] == 4
    assert all(new['ownership']['edges'][eid] == owner for eid in result['edges'])
    other = next(t for t in new['tasks'] if t['shard_id'] != owner)
    assert pid in other['readonly_node_ids'] and owner in other['upstream_task_ids']
    assert not any(d['code'] == 'missing_edge_witness' for d in new['diagnostics'])
    context = build_input(current, corpus, units)
    assert context['pipeline_nodes'][0]['node_id'] == pid
    assert pid in context['macro_graph']['node_ids']
    assert all(t['node_id'] != pid for t in context['tables'])


def test_pipeline_owner_prefers_active_outputs_and_counts_distinct_write_steps(tmp_path):
    from types import SimpleNamespace
    from plugins.db_kb.pipeline_planning import assign_pipelines, pipeline_cost
    graph = next(iter(build_pipeline_graph(*branching_graph())['subgraphs'].values()))
    pid = graph['pipeline_node_id']
    tasks = [{'shard_id': 'active', 'core_node_ids': ['db.early'], 'owned_node_ids': ['db.early']},
             {'shard_id': 'deferred', 'core_node_ids': [], 'owned_node_ids': ['db.late']}]
    assets = SimpleNamespace(pipeline_subgraphs={pid: graph}, nodes={
        n: SimpleNamespace(raw={}) for n in ['db.early', 'db.late']})
    ownership = {'nodes': {'db.early': 'active', 'db.late': 'deferred', 'db.a': 'active', 'db.b': 'deferred'}}
    decisions = assign_pipelines(assets, tasks, ownership, {}, {})
    assert ownership['nodes'][pid] == 'active'
    assert decisions[0]['scope'] == 'core'
    assert decisions[0]['candidates'][0]['output_write_steps'] == 1
    cost = pipeline_cost(graph)
    assert cost['physical_table_count'] == 0 and cost['step_count'] == 4


@pytest.mark.parametrize('operation,status', [('TRUNCATE TABLE', 'not_found'), ('DROP TABLE', 'unknown')])
def test_explicit_lifecycle_barrier_prevents_reusing_old_table_state(operation, status):
    from plugins.db_kb.sql_structure import analyze_sql
    text = ('INSERT INTO db.tmp SELECT id FROM db.a;\n' + operation + ' db.tmp;\n'
            'INSERT INTO db.result SELECT id FROM db.tmp;')
    source = make_graph({'run.sql': text}, ['db.a', 'db.result'], ['db.tmp'])
    version = source[3]['units'][0]['source_version_id']
    source[3]['sql_lifecycle'] = [{**event, 'source_version_id': version,
        'source_offsets': event['char_range'], 'evidence': [], 'rel_paths': ['run.sql'], 'text_ids': []}
        for event in analyze_sql(text)['lifecycle']]
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    assert trace_pipeline(graph, 'db.a', 'db.result')['status'] == status


def test_rename_moves_state_to_new_name_without_reusing_old_name():
    from plugins.db_kb.sql_structure import analyze_sql
    text = ('INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
            'ALTER TABLE db.tmp1 RENAME TO db.tmp2;\n'
            'INSERT INTO db.result SELECT id FROM db.tmp2;')
    source = make_graph({'run.sql': text}, ['db.a', 'db.result'], ['db.tmp1', 'db.tmp2'])
    version = source[3]['units'][0]['source_version_id']
    source[3]['sql_lifecycle'] = [{**event, 'source_version_id': version,
        'source_offsets': event['char_range'], 'evidence': [], 'rel_paths': ['run.sql'], 'text_ids': []}
        for event in analyze_sql(text)['lifecycle']]
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    assert trace_pipeline(graph, 'db.a', 'db.result')['status'] == 'found'
    rename = next(r for r in graph['records'].values() if r.get('op_type') == 'RENAME')
    assert len(rename['read_local_ids']) == 1


def test_forged_cross_version_relation_fails_even_with_recomputed_fingerprint():
    source = make_graph({'one.sql': 'INSERT INTO db.tmp SELECT id FROM db.a;',
                         'two.sql': 'INSERT INTO db.result SELECT id FROM db.tmp;'},
                        ['db.a', 'db.result'], ['db.tmp'])
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    relation = graph['relations'][0]
    old = graph['records'][relation['from_local_id']]['source_version_id']
    graph['records'][relation['from_local_id']]['source_version_id'] = 'forged_version'
    assert old != 'forged_version'
    graph['structure_fingerprint'] = structural_fingerprint(graph)
    with pytest.raises(ValueError, match='cross source versions'):
        validate_subgraph(graph)


def test_pure_declaration_is_structure_while_ctas_and_insert_require_explanation():
    from plugins.db_kb.pipeline_planning import pipeline_cost
    source = make_graph({'run.sql': 'CREATE TABLE db.tmp1 (id INT);\n'
                                   'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                                   'CREATE TABLE db.tmp2 AS SELECT id FROM db.tmp1;\n'
                                   'INSERT INTO db.result SELECT id FROM db.tmp2;'},
                        ['db.a', 'db.result'], ['db.tmp1', 'db.tmp2'])
    graph = next(iter(build_pipeline_graph(*source)['subgraphs'].values()))
    steps = sorted((r for r in graph['records'].values() if r['kind'] == 'step'), key=lambda r:r['source_offsets'])
    assert [r['semantic_requirement'] for r in steps] == ['structural', 'explanation', 'explanation', 'explanation']
    assert all(r['semantic_requirement'] == 'structural' for r in graph['records'].values() if r['kind'] == 'table_instance')
    cost = pipeline_cost(graph)
    assert cost['structural_step_count'] == 1 and cost['explanation_step_count'] == 3
    assert cost['semantic_work_items'] == 4


def test_normal_compile_then_prepare_preserves_semantics_without_structure_drift(tmp_path):
    import json
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.processing import prepare_asset_processing
    from plugins.db_kb.processing_compiler import compile_semantic_patches
    from plugins.db_kb.processing_contracts import finalize_patch, make_patch_template

    source = tmp_path / 'source'
    source.mkdir()
    (source / 'job.sql').write_text('CREATE TABLE ops.tmp_x AS SELECT a.id FROM ops.raw a;\n'
                                   'INSERT INTO ops.result(id) SELECT t.id FROM ops.tmp_x t;', encoding='utf-8')
    bundle = tmp_path / 'first'
    prepare_asset_processing(source, bundle)
    plan = json.loads((bundle / 'processing_plan.json').read_text(encoding='utf-8'))
    assets = load_knowledge_assets(bundle / 'candidate_catalog')
    pid, graph = next(iter(assets.pipeline_subgraphs.items()))
    raw_id = next(nid for nid, node in assets.nodes.items() if node.raw['object'].get('fully_qualified_name') == 'ops.raw')
    sid, step = next((lid, record) for lid, record in graph['records'].items() if record['kind'] == 'step')
    ref = step['evidence'][0]
    patches = {owner: make_patch_template(plan, owner) for owner in
               {plan['ownership']['nodes'][raw_id], plan['ownership']['nodes'][pid]}}
    patches[plan['ownership']['nodes'][raw_id]]['nodes_semantic'][raw_id] = {
        'evidence': assets.nodes[raw_id].raw['fields'][0]['evidence'],
        'key_fields_semantic': [{'field_id': 'id', 'comment': 'Reviewed physical identifier'}]}
    patches[plan['ownership']['nodes'][pid]]['pipeline_details'][pid] = {
        sid: {'summary': 'Reviewed local explanation', 'basis': 'direct', 'evidence': [ref]}}
    compiled = tmp_path / 'compiled'
    compile_semantic_patches(bundle, [finalize_patch(p) for p in patches.values()], compiled)
    rebuilt = tmp_path / 'rebuilt'
    prepare_asset_processing(source, rebuilt, candidate_catalog=compiled, ownership_plan=plan)
    after = load_knowledge_assets(rebuilt / 'candidate_catalog')
    assert after.nodes[raw_id].raw['fields'][0]['comment'] == 'Reviewed physical identifier'
    assert after.pipeline_subgraphs[pid]['structure_fingerprint'] == graph['structure_fingerprint']
    assert after.pipeline_subgraphs[pid]['records'][sid]['semantic']['summary'] == 'Reviewed local explanation'


@pytest.mark.parametrize('conditional,status', [(False, 'found'), (True, 'unknown')])
def test_routine_control_is_propagated_only_when_execution_is_conditional(tmp_path, conditional, status):
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.processing import prepare_asset_processing
    from plugins.db_kb.pipeline_queries import trace_assets
    source = tmp_path / 'source'
    source.mkdir()
    first = 'INSERT INTO ops.tmp_x(id) SELECT a.id FROM ops.raw a;'
    second = 'INSERT INTO ops.result(id) SELECT t.id FROM ops.tmp_x t;'
    body = f'IF flag=1 THEN {first} ELSE {second} END IF;' if conditional else first + second
    sql = f'CREATE TABLE ops.result(id INT);\nCREATE OR REPLACE FUNCTION ops.run() RETURNS void AS $$ BEGIN {body} END; $$ LANGUAGE plpgsql;'
    (source / 'job.sql').write_text(sql, encoding='utf-8')
    bundle = tmp_path / 'bundle'
    prepare_asset_processing(source, bundle)
    assets = load_knowledge_assets(bundle / 'candidate_catalog')
    names = {n.raw['object'].get('fully_qualified_name'): nid for nid,n in assets.nodes.items()}
    assert assets.pipeline_subgraphs
    assert trace_assets(assets, names['ops.raw'], names['ops.result'])['status'] == status
    steps = [r for g in assets.pipeline_subgraphs.values() for r in g['records'].values() if r['kind']=='step']
    assert any(r.get('control_flow') for r in steps) == conditional


def test_unconditional_delete_resets_internal_instance_in_normal_prepare(tmp_path):
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.processing import prepare_asset_processing
    from plugins.db_kb.pipeline_queries import trace_assets
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'job.sql').write_text('CREATE TABLE ops.tmp_x AS SELECT a.id FROM ops.old a;\n'
        'DELETE FROM ops.tmp_x;\nINSERT INTO ops.tmp_x(id) SELECT n.id FROM ops.new n;\n'
        'INSERT INTO ops.result(id) SELECT t.id FROM ops.tmp_x t;', encoding='utf-8')
    bundle = tmp_path / 'bundle'
    prepare_asset_processing(source, bundle)
    assets = load_knowledge_assets(bundle / 'candidate_catalog')
    names = {n.raw['object'].get('fully_qualified_name'): nid for nid,n in assets.nodes.items()}
    assert trace_assets(assets, names['ops.old'], names['ops.result'])['status']=='not_found'
    assert trace_assets(assets, names['ops.new'], names['ops.result'])['status']=='found'
