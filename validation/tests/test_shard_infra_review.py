"""Regression cases found while reviewing the preprocessing and worker tools."""
from copy import deepcopy
import json

import pytest

from plugins.db_kb.shard_drafts import status_local, update_return
from plugins.db_kb.shard_task_pack import FrozenTasks, make_pack, refresh_master_brief, serve_units
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import compute_plan_id
from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.shard_queries import query_task, read_requests
from plugins.db_kb.shard_reads import serve_ranges
from plugins.db_kb.shard_assembly import Assembly
from test_shard_assembly import handoff
from test_pipeline_workspace import workspace


@pytest.mark.parametrize('sid', ['A', 'B'])
def test_empty_semantic_hint_only_covers_owned_receipts(handoff, sid):
    from test_shard_assembly import _replies
    pack, units, _ = handoff
    run = Assembly(pack)
    reply = next(r for r in _replies(pack, units) if r['shard_id'] == sid)
    for kind in ('nodes', 'edges', 'texts'):
        for row in reply[kind]:
            row['detail'] = 'Observed this asset in the source'
    serve_units(pack, sid, list(units))
    write_json(pack / f'tasks/{sid}/work/return.json', reply)
    hints = status_local(pack / f'tasks/{sid}/work')['quality_hints']['observed_without_increment']
    expected = {f'{kind}/{target}' for kind, owners in run.plan['ownership'].items()
                for target, owner in owners.items() if owner == sid}
    assert set(hints) == expected


def test_check_pending_preserves_boundary_step_and_version_without_changing_issue(handoff):
    from plugins.db_kb.shard_assembly import _check_reply
    from test_shard_assembly import _replies
    pack, units, names = handoff
    run = Assembly(pack)
    reply = _replies(pack, units)[1]
    serve_units(pack, 'B', list(units))
    step_id, step = next(iter(run.sql_steps.items()))
    reply['boundaries'] = [{'kind': 'uncertain', 'node_id': names['ops.b'],
                            'step_id': step_id, 'source_version_id': step['source_version_id'],
                            'detail': 'Check this specific SQL step', 'evidence': [next(iter(units))]}]
    full = next(i for i in run.assemble([reply], partial=True)['exceptions'] if i['code'] == 'uncertain_boundary')
    projected = next(i for i in _check_reply(run, reply)['pending'] if i['code'] == 'uncertain_boundary')
    assert projected['issue_id'] == full['issue_id']
    assert projected['step_id'] == step_id
    assert projected['source_version_id'] == step['source_version_id']


def test_semantic_contract_errors_locate_the_receipt_and_keep_precise_nested_evidence(handoff):
    pack, units, names = handoff
    work = pack / 'tasks/A/work'
    uid = next(iter(units))
    serve_units(pack, 'A', [uid])
    base = {'node_id': names['ops.a'], 'status': 'observed', 'evidence': [uid]}
    before = (work / 'return.json').read_bytes()
    with pytest.raises(ValueError, match=names['ops.a'] + r'/semantic.evidence'):
        update_return(work, {'nodes': [{**base, 'semantic': {'business_definition': 'Input', 'evidence': [uid]}}]})
    assert (work / 'return.json').read_bytes() == before
    with pytest.raises(ValueError, match='allowed fields:.*business_definition'):
        update_return(work, {'nodes': [{**base, 'semantic': {'summary': 'Wrong node key'}}]})
    update_return(work, {'nodes': [{**base, 'semantic': {'business_definition': 'Input', 'basis': 'direct',
        'key_fields_semantic': [{'field_id': 'id', 'comment': 'Input identifier', 'basis': 'direct', 'evidence': [uid]}]}}]})
    stored = read_json(work / 'return.json')
    node = next(row for row in stored['nodes'] if row['node_id'] == names['ops.a'])
    assert node['semantic']['key_fields_semantic'][0]['evidence'] == [uid]


def test_cardinality_error_explains_the_accepted_enum_without_rewriting_it(handoff):
    pack, units, _ = handoff
    work = pack / 'tasks/B/work'
    uid = next(iter(units))
    serve_units(pack, 'B', [uid])
    edge = read_json(work / 'return.json')['edges'][0]
    before = (work / 'return.json').read_bytes()
    with pytest.raises(ValueError, match='many_to_one.*allowed values:.*N:1'):
        update_return(work, {'edges': [{'edge_id': edge['edge_id'], 'status': 'observed', 'evidence': [uid],
                                      'semantic': {'cardinality': 'many_to_one', 'basis': 'direct'}}]})
    assert (work / 'return.json').read_bytes() == before


def test_document_draft_merge_preserves_distinct_subjects_and_typed_conditions(handoff):
    pack, units, names = handoff
    work = pack / 'tasks/A/work'
    uid = next(uid for uid, unit in units.items() if unit['rel_path'] == 'before.md')
    base = {'source_name': 'before.md', 'unit_id': uid, 'claim_key': 'cutoff', 'scope': '',
            'statement': '17:00 截止', 'basis': 'direct'}
    documents = []
    for node_id in names.values():
        documents.append({**base, 'subject': {'target_type': 'node', 'target_id': node_id},
                          'links': [{'target_type': 'node', 'target_id': node_id, 'role': 'describes'}]})
    for condition in ('day', 'night'):
        documents.append({**documents[0], 'assertion': {'question_id': 'cutoff', 'condition_id': condition,
                                                       'value_type': 'time_of_day', 'value': '17:00'}})
    assert update_return(work, {'documents': documents})['status'] == 'saved'
    stored = json.loads((work / 'return.json').read_text(encoding='utf-8'))
    assert len(stored['documents']) == 4
    assert update_return(work, {'documents': documents})['status'] == 'unchanged'
    revised = deepcopy(documents[-1])
    revised['statement'] = '18:00 截止'
    revised['assertion']['value'] = '18:00'
    update_return(work, {'documents': [revised]})
    stored = json.loads((work / 'return.json').read_text(encoding='utf-8'))
    assert len(stored['documents']) == 4
    assert sum(row['statement'] == '18:00 截止' for row in stored['documents']) == 1


@pytest.mark.parametrize('delta', [{'documents': 'bad'}, {'nodes': [None]}, {'boundaries': None},
                                 {'pipeline_details': []}, {'documents': [{'subject': 'bad'}]}])
def test_malformed_draft_delta_is_rejected_without_replacing_original(handoff, delta):
    pack, _, _ = handoff
    work = pack / 'tasks/A/work'
    original = (work / 'return.json').read_bytes()
    with pytest.raises(ValueError):
        update_return(work, delta)
    assert (work / 'return.json').read_bytes() == original


def test_remaining_todos_do_not_hide_a_completed_readonly_write(handoff):
    pack, units, names = handoff
    uid = next(iter(units))
    serve_units(pack, 'A', [uid])
    work = pack / 'tasks/A/work'
    before = (work / 'return.json').read_bytes()
    with pytest.raises(ValueError, match='readonly'):
        update_return(work, {'nodes': [{'node_id': names['ops.b'], 'status': 'observed', 'evidence': [uid],
                                        'semantic': {'title': 'Cannot write another shard asset'}}]})
    assert (work / 'return.json').read_bytes() == before
    draft = read_json(work / 'return.json')
    for row in draft['nodes']:
        if row['node_id'] == names['ops.b']:
            row.update(status='observed', evidence=[uid], semantic={'title': 'Cannot write another shard asset'})
    write_json(work / 'return.json', draft)
    status = status_local(work)
    assert status['missing_items'] and not status['ready_to_submit']
    assert any('readonly' in error for error in status['validation_errors'])


def _prepared_sql(tmp_path, sql):
    source, bundle = tmp_path / 'source', tmp_path / 'bundle'
    source.mkdir()
    (source / 'flow.sql').write_text(sql, encoding='utf-8')
    prepare_asset_processing(source, bundle, document_bindings={})
    return FrozenTasks(bundle)


def test_implicit_target_columns_use_only_preceding_live_ddl(tmp_path):
    frozen = _prepared_sql(tmp_path,
        'INSERT INTO ops.dst SELECT s.id FROM ops.src s;\n'
        'CREATE TABLE ops.dst (id INT);\n'
        'INSERT INTO ops.dst SELECT s.id FROM ops.src s;\n'
        'DROP TABLE ops.dst;\n'
        'INSERT INTO ops.dst SELECT s.id FROM ops.src s;\n'
        'CREATE TABLE ops.dst (label VARCHAR(20));\n'
        'INSERT INTO ops.dst SELECT s.id FROM ops.src s;\n')
    by_line = {unit['locator']['lines'][0]: unit for unit in frozen.units.values()
               if unit.get('sql_structure', {}).get('writes')}
    assert by_line[1]['sql_structure']['field_mappings'] == []
    assert [row['target_column'] for row in by_line[3]['sql_structure']['field_mappings']] == ['id']
    assert by_line[5]['sql_structure']['field_mappings'] == []
    assert [row['target_column'] for row in by_line[7]['sql_structure']['field_mappings']] == ['label']
    mapping = next(row for row in frozen.index['field_mapping_candidates'] if row['unit_id'] == by_line[3]['unit_id'])
    assert {ref['unit_id'] for ref in mapping['evidence']} == {by_line[2]['unit_id'], by_line[3]['unit_id']}


def test_field_binding_gaps_do_not_erase_proven_table_dependencies(tmp_path):
    frozen = _prepared_sql(tmp_path,
        'INSERT INTO ops.tmp_work SELECT s.id FROM ops.src s;\n'
        'INSERT INTO ops.result SELECT id FROM ops.tmp_work;\n')
    units = [unit for unit in frozen.units.values() if unit.get('sql_structure')]
    assert all(unit['sql_structure']['field_binding_status'] == 'partial' for unit in units)
    assert all(unit['sql_structure']['table_dependency_status'] == 'complete' for unit in units)
    for unit in units:
        for step in unit.get('sql_steps', []):
            assert step['sql_structure_unit_id'] == step['evidence_unit_id']
            assert 'sql_structure' not in step and not step['partial']
    names = {node.raw.get('object', {}).get('fully_qualified_name'): nid for nid, node in frozen.assets.nodes.items()}
    traced = frozen.assets.trace_lineage(names['ops.src'], names['ops.result'])
    assert traced['status'] == 'found' and traced['granularity'] == 'internal'
    assert all(not step.get('semantic', {}).get('field_mappings') for graph in frozen.assets.pipeline_subgraphs.values()
               for step in graph['records'].values())


def test_conflicting_ddl_types_retain_both_located_sources(tmp_path):
    frozen = _prepared_sql(tmp_path,
        'CREATE TABLE ops.dst (id INT);\nDROP TABLE ops.dst;\nCREATE TABLE ops.dst (id VARCHAR(20));\n')
    conflicts = [row for row in frozen.index['diagnostics'] if row['code'] == 'ddl_field_type_conflict']
    assert conflicts and all(row['table'] == 'ops.dst' and row['field_id'] == 'id' for row in conflicts)
    assert any(row['evidence'] and row['source_version_id'] and row['rel_paths'] == ['flow.sql'] for row in conflicts)


def test_skeleton_filters_and_pages_candidates_without_granting_reads(workspace):
    frozen, pack = workspace
    names = {node.raw.get('object', {}).get('fully_qualified_name'): nid for nid, node in frozen.assets.nodes.items()}
    nid = names['ops.src']
    sid = frozen.plan['ownership']['nodes'][nid]
    result = query_task(pack, sid, 'skeleton', nid, limit=1)
    assert result['candidate_total'] and len(result['candidates']) == 1
    assert all(row['table'] == 'ops.src' for row in result['candidates'])
    assert not list((pack / 'reads').rglob('*.json'))
    pid, = frozen.assets.pipeline_subgraphs
    owner = frozen.plan['ownership']['nodes'][pid]
    lid = next(iter(frozen.assets.pipeline_subgraphs[pid]['records']))
    one = query_task(pack, owner, 'pipeline', pid, local_id=lid)
    assert list(one['records']) == [lid]
    with pytest.raises(ValueError, match='outside this pipeline'):
        query_task(pack, owner, 'pipeline', pid, local_id='unknown')
    with pytest.raises(ValueError, match='pagination'):
        query_task(pack, sid, 'skeleton', nid, limit=0)


@pytest.mark.parametrize('requests', [None, {}, [None], [{'unit_id': [], 'char_range': [0, 1]}]])
def test_malformed_range_request_writes_no_receipts(workspace, requests):
    frozen, pack = workspace
    sid = next(iter(frozen.tasks))
    with pytest.raises(ValueError):
        serve_ranges(pack, sid, requests)
    assert not list((pack / 'reads').rglob('*.json'))


def test_navigation_rejects_a_mutated_plan_even_when_header_id_is_unchanged(workspace):
    frozen, pack = workspace
    plan = deepcopy(frozen.plan)
    plan['tasks'][0]['owned_tables'].append('forged.identity')
    write_json(frozen.bundle / 'processing_plan.json', plan)
    with pytest.raises(ValueError, match='identity'):
        query_task(pack, plan['tasks'][0]['shard_id'], 'topology')


def test_deferred_dispatch_activates_only_non_core_owners(handoff, tmp_path):
    _, units, names = handoff
    bundle = tmp_path / 'bundle'
    plan = read_json(bundle / 'processing_plan.json')
    original_owners = deepcopy(plan['ownership'])
    for task in plan['tasks']:
        task['core_node_ids'] = [names['ops.b']] if task['shard_id'] == 'B' else []
    plan['plan_id'] = compute_plan_id(plan)
    write_json(bundle / 'processing_plan.json', plan)
    pack = tmp_path / 'deferred_dispatch'
    make_pack(bundle, pack, scope='deferred')
    manifest = read_json(pack / 'manifest.json')
    assert set(manifest['tasks']) == {'A'} and manifest['deferred_shard_ids'] == ['B']
    run = Assembly(pack)
    reply = run.frozen.template('A')
    uid = next(iter(units))
    serve_units(pack, 'A', [uid])
    for row in reply['nodes'] + reply['edges'] + reply['texts']:
        row.update(status='observed', evidence=[uid])
    report = run.assemble([reply])
    assert not report['missing_shards'] and report['deferred_shards'] == ['B']
    assert run.plan['ownership'] == original_owners


def test_lifecycle_step_is_optional_semantics_but_still_readable(tmp_path):
    frozen = _prepared_sql(tmp_path,
        'CREATE TABLE ops.tmp_work (id INT);\n'
        'INSERT INTO ops.tmp_work SELECT s.id FROM ops.src s;\n'
        'TRUNCATE TABLE ops.tmp_work;\n'
        'INSERT INTO ops.tmp_work SELECT s.id FROM ops.src s;\n'
        'INSERT INTO ops.result(id) SELECT id FROM ops.tmp_work;\n')
    pack = tmp_path / 'dispatch'
    make_pack(frozen.bundle, pack)
    pid, = frozen.assets.pipeline_subgraphs
    sid = frozen.plan['ownership']['nodes'][pid]
    graph = frozen.assets.pipeline_subgraphs[pid]
    lid, record = next((lid, record) for lid, record in graph['records'].items() if record.get('op_type') == 'TRUNCATE')
    receipt = frozen.template(sid)['pipeline_details'][pid][lid]
    assert record['semantic_requirement'] == 'structural' and receipt['status'] == 'observed' and not receipt['evidence']
    requests = read_requests(pack, sid, 'step', lid)
    assert requests and {row['unit_id'] for row in requests} <= set(frozen.tasks[sid]['candidate_evidence_unit_ids'])
    served = serve_ranges(pack, sid, requests)
    assert any('TRUNCATE' in row['text'] for row in served)
    dag = query_task(pack, sid, 'script-dag', record['text_ids'][0])
    assert lid in {step['step_id'] for step in dag['steps']}


def test_variant_read_includes_frozen_baseline_before_its_differences(handoff, tmp_path):
    _, units, _ = handoff
    bundle = tmp_path / 'bundle'
    plan = read_json(bundle / 'processing_plan.json')
    baseline = next(unit for unit in units.values() if unit['rel_path'] == 'before.md')
    variant = next(unit for unit in units.values() if unit['rel_path'] == 'after.md')
    task = next(task for task in plan['tasks'] if task['shard_id'] == 'A')
    task['required_evidence_ranges'] = {baseline['unit_id']: [[0, baseline['char_count']]], variant['unit_id']: [[0, 5]]}
    task['reading_plan'] = {baseline['unit_id']: {'supports': 'transformation'},
        variant['unit_id']: {'supports': 'version_bindings_and_differences', 'version_diff': {
        'baseline_unit_id': baseline['unit_id'], 'baseline_source_version_id': baseline['source_version_id'],
        'variant_source_version_id': variant['source_version_id'], 'baseline_text_sha256': baseline['text_sha256'],
        'variant_text_sha256': variant['text_sha256']}}}
    plan['plan_id'] = compute_plan_id(plan)
    write_json(bundle / 'processing_plan.json', plan)
    pack = tmp_path / 'version_dispatch'
    make_pack(bundle, pack)
    requests = read_requests(pack, 'A', 'required', variant['unit_id'])
    assert [row['unit_id'] for row in requests] == [baseline['unit_id'], variant['unit_id']]
    assert not list((pack / 'reads').rglob('*.json'))
    serve_ranges(pack, 'A', requests)
    # Once baseline is read in shard A, subsequent variant read_requests skip the baseline
    second_requests = read_requests(pack, 'A', 'required', variant['unit_id'])
    assert [row['unit_id'] for row in second_requests] == [variant['unit_id']]


def test_edge_skeleton_early_fail_draft_and_boundary_extensions(tmp_path):
    frozen = _prepared_sql(
        tmp_path,
        "CREATE TABLE ops.src(id INT, amt NUMERIC);\n"
        "CREATE TABLE ops.dst(id INT, total NUMERIC);\n"
        "LOAD DATA LOCAL INFILE 'manual_seed.csv' INTO TABLE ops.dst;\n"
        "INSERT INTO ops.dst(id,total) SELECT s.id, s.amt FROM ops.src s WHERE s.dt = v_date;\n"
        "LOAD DATA LOCAL INFILE 'tmp.csv' INTO TABLE ops.tmp_unregistered;\n",
    )
    pack = tmp_path / 'dispatch'
    make_pack(frozen.bundle, pack)
    edge_id = next(iter(frozen.assets.edges))
    owner = frozen.plan['ownership']['edges'][edge_id]
    # I3: skeleton supports edge_id and returns endpoint fields + deterministic mapping candidates
    edge_skel = query_task(pack, owner, 'skeleton', edge_id)
    assert edge_id in edge_skel['registered_slots']
    assert edge_skel['candidate_total'] >= 2
    assert {c['target_column'] for c in edge_skel['candidates']} == {'id', 'total'}
    assert all(c['edge_sources'] == [] for c in edge_skel['candidates'])  # structural pipeline boundary

    for sid, task in frozen.tasks.items():
        for uid in task['candidate_evidence_unit_ids']:
            serve_ranges(pack, sid, [{'unit_id': uid, 'char_range': [0, frozen.units[uid]['char_count']]}])

    dst_id = next(nid for nid, n in frozen.assets.nodes.items() if n.raw['object'].get('fully_qualified_name') == 'ops.dst')
    dst_owner = frozen.plan['ownership']['nodes'][dst_id]
    work = pack / 'tasks' / dst_owner / 'work'
    uid = frozen.tasks[dst_owner]['candidate_evidence_unit_ids'][0]

    # I4: update_return rejects unregistered field_id and malformed field entry immediately
    with pytest.raises(ValueError, match='Unknown or duplicate field'):
        update_return(work, {'nodes': [{'node_id': dst_id, 'status': 'observed', 'evidence': [uid],
            'semantic': {'business_definition': 'dst', 'key_fields_semantic': [{'field_id': 'no_such_col', 'comment': 'bad'}]}}]})
    with pytest.raises(ValueError, match='must be a mapping'):
        update_return(work, {'nodes': [{'node_id': dst_id, 'status': 'observed', 'evidence': [uid],
            'semantic': {'business_definition': 'dst', 'key_fields_semantic': ['bad_string']}}]})

    # I5, I6, I7: transport + SQL coexistence, original_name/step_id/affected_node_id/scope, direct SQL runtime param
    step_unit = next(u for u in frozen.units.values() if any(
        s.get('physical_target') == 'ops.dst' for s in [*u.get('sql_steps', []), *([u['sql_step']] if 'sql_step' in u else [])]))
    step_id = (step_unit.get('sql_step') or step_unit['sql_steps'][0])['step_id']
    run = Assembly(pack)
    replies = []
    for sid in frozen.tasks:
        reply = run.frozen.template(sid)
        ev = [frozen.tasks[sid]['candidate_evidence_unit_ids'][0]]
        for section in ('nodes', 'edges', 'texts'):
            for row in reply[section]:
                row.update(status='observed', evidence=ev)
        for rows in reply.get('pipeline_details', {}).values():
            for row in rows.values():
                if row['status'] == 'TODO':
                    row.update(status='observed', evidence=ev)
        if sid == dst_owner:
            reply['boundaries'] = [
                {'kind': 'external_source', 'node_id': dst_id, 'action': 'manual_data_transport',
                 'producer_name': 'manual_seed.csv', 'affected_node_id': dst_id, 'scope': 'seed',
                 'detail': 'Loaded by LOAD DATA statement', 'evidence': [step_unit['unit_id']]},
                {'kind': 'external_source', 'original_name': 'ops.tmp_unregistered', 'action': 'manual_data_transport',
                 'producer_name': 'tmp.csv', 'detail': 'Unregistered temp table load', 'evidence': [step_unit['unit_id']]},
                {'kind': 'external_source', 'node_id': dst_id, 'action': 'manual_runtime_param',
                 'producer_name': 'v_date', 'source_version_id': step_unit['source_version_id'],
                 'step_id': step_id, 'detail': 'Runtime date parameter', 'evidence': [step_unit['unit_id']]},
            ]
        replies.append(reply)
    report = run.assemble(replies)
    assert not [e for e in report['exceptions'] if e.get('code') == 'producer_evidence_conflict']
    assert len(report['boundaries']) == 3


def test_master_brief_and_setup_script_refresh(handoff, tmp_path):
    from scripts.setup_shard_dispatch import main as setup_main

    handoff_pack, units, _ = handoff
    sub = tmp_path / 'sub'
    sub.mkdir()
    frozen = _prepared_sql(
        sub,
        "CREATE TABLE ops.src(id INT, amt NUMERIC);\n"
        "CREATE TABLE ops.dst(id INT, total NUMERIC);\n"
        "INSERT INTO ops.dst(id,total) SELECT s.id, s.amt FROM ops.src s;\n",
    )
    pack = sub / 'dispatch'
    info = make_pack(frozen.bundle, pack)
    assert (pack / 'MASTER_TASK.md').is_file()
    assert (pack / 'dispatch_prompts.json').is_file()
    prompts = read_json(pack / 'dispatch_prompts.json')
    assert prompts['plan_id'] == info['plan_id']
    assert set(prompts['shards']) == set(frozen.tasks)
    for sid, entry in prompts['shards'].items():
        assert sid in entry['subagent_prompt']
        assert 'enter.ps1' in entry['subagent_prompt']
        assert entry['paths']['published_return_json'].endswith(f'{sid}.json')

    # Refreshing an existing pack with a custom batch size and shard subset is non-destructive
    first_sid = sorted(frozen.tasks)[0]
    rc = setup_main(['--refresh-pack', str(pack), '--batch-size', '1', '--shards', first_sid])
    assert rc == 0
    refreshed = read_json(pack / 'dispatch_prompts.json')
    assert refreshed['batch_size'] == 1
    assert list(refreshed['shards']) == [first_sid]
    master_md = (pack / 'MASTER_TASK.md').read_text(encoding='utf-8')
    assert first_sid in master_md
    enter_ps1 = (pack / 'tasks' / first_sid / 'enter.ps1').read_text(encoding='utf-8-sig')
    assert "$env:PYTHONUTF8 = '1'" in enter_ps1
    assert "$PSDefaultParameterValues['*:Encoding'] = 'utf8'" in enter_ps1

    # Category A-3: skeleton supports text_id and join_keys accepts single-endpoint field name
    text_id, text_owner = next(iter(frozen.plan['ownership']['texts'].items()))
    text_skel = query_task(pack, text_owner, 'skeleton', text_id)
    assert text_skel['registered_slots'][text_id]['allowed_semantic_keys'] == ['title', 'body', 'basis']

    run = Assembly(handoff_pack)
    edge_id, edge_owner = next(iter(run.plan['ownership']['edges'].items()))
    ev_uid = next(iter(units))
    serve_units(handoff_pack, edge_owner, [ev_uid])
    src_nid = run.assets.edges[edge_id].raw['from_node_id']
    src_only_field = run.assets.nodes[src_nid].raw['fields'][0]['field_id']
    res = update_return(
        handoff_pack / 'tasks' / edge_owner / 'work',
        {'edges': [{'edge_id': edge_id, 'status': 'observed', 'evidence': [ev_uid],
                    'semantic': {'summary': 'Join by source field', 'join_keys': [src_only_field]}}]},
    )
    assert res['status'] == 'saved'




def test_edge_candidates_keep_join_expression_but_only_the_matching_source(tmp_path):
    frozen = _prepared_sql(tmp_path,
        "INSERT INTO ops.dst(total) SELECT a.lhs + b.rhs FROM ops.a a JOIN ops.b b ON a.id=b.id;")
    pack = tmp_path / 'dispatch'
    make_pack(frozen.bundle, pack)
    checked = set()
    for eid, edge in frozen.assets.edges.items():
        if edge.raw['kind'] != 'lineage':
            continue
        owner = frozen.plan['ownership']['edges'][eid]
        src = frozen.assets.nodes[edge.raw['from_node_id']].raw['object']['fully_qualified_name']
        page = query_task(pack, owner, 'skeleton', eid)
        rows = [row for row in page['candidates'] if row['target_column'] == 'total']
        assert rows
        for row in rows:
            assert row['source_table'] == src
            assert row['edge_sources'] == [{'table': src, 'column': row['source_column']}]
            assert 'a.lhs' in row['expression'] and 'b.rhs' in row['expression']
        checked.add(src)
    assert checked == {'ops.a', 'ops.b'}

def test_document_link_contract_matches_task_and_submit_diagnostics(handoff):
    from test_shard_assembly import _replies
    from plugins.db_kb.shard_delivery import LINK

    pack, units, _ = handoff
    run = Assembly(pack)
    a, _ = _replies(pack, units)
    sid = a['shard_id']
    serve_units(pack, sid, list(units))
    work = pack / 'tasks' / sid / 'work'
    uid = next(uid for uid, item in units.items() if 'after.md' in item['rel_paths'])
    doc = {'unit_id': uid, 'source_name': 'after.md', 'statement': 'daily', 'basis': 'direct',
           'claim_key': 'timing', 'scope': ''}
    nid = run.frozen.tasks[sid]['owned_node_ids'][0]
    doc['links'] = [{'target_type': 'field', 'target_id': nid + '#field.unregistered', 'role': 'defines'}]
    a['documents'] = [doc]
    for role in LINK['properties']['role']['enum']:
        assert role in (work.parent / 'TASK.md').read_text(encoding='utf-8')
        assert role in (pack / 'HANDOFF.md').read_text(encoding='utf-8')
    for validate in (lambda: run.validate(a), lambda: update_return(work, {'documents': [doc]})):
        with pytest.raises(ValueError, match=r'documents\[0\].links\[0\].role.*describes.*supersedes'):
            validate()
        doc['links'][0]['role'] = 'describes'
        with pytest.raises(ValueError, match=r'documents\[0\].links\[0\].target_id.*field_id'):
            validate()
        doc['links'][0]['role'] = 'defines'
