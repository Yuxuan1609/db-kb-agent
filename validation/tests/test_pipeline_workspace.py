"""Normal prepare -> scoped navigation/read -> local draft workflow."""
import json

import pytest

from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import canonical_hash
from plugins.db_kb.shard_drafts import status_local, update_return
from plugins.db_kb.shard_queries import query_task, read_requests, sql_reading_plan
from plugins.db_kb.shard_reads import has_read_range, serve_ranges
from plugins.db_kb.shard_task_pack import FrozenTasks, make_pack


@pytest.fixture
def workspace(tmp_path):
    source, bundle, pack = (tmp_path / name for name in ('source', 'bundle', 'dispatch'))
    source.mkdir()
    (source / 'flow.sql').write_text(
        'CREATE TABLE ops.result (id INT);\n'
        'INSERT INTO ops.tmp_work(id) SELECT s.id FROM ops.src s;\n'
        'INSERT INTO ops.result(id) SELECT id FROM ops.tmp_work;\n', encoding='utf-8')
    (source / 'calendar.sql').write_text('INSERT INTO ops.calendar(day, label) VALUES ' +
        ',\n'.join(f"({i}, '日期{i}')" for i in range(200)) + ';', encoding='utf-8')
    prepare_asset_processing(source, bundle, document_bindings={})
    frozen = FrozenTasks(bundle)
    make_pack(bundle, pack)
    return frozen, pack


def test_normal_prepare_retains_pipeline_fields_ranges_and_no_navigation_receipt(workspace):
    frozen, pack = workspace
    assert frozen.plan['schema_version'] == '2.0'
    pid, = frozen.assets.pipeline_subgraphs
    sid = frozen.plan['ownership']['nodes'][pid]
    topology = query_task(pack, sid, 'topology')
    assert topology['granularity'] == 'macro'
    assert all('field_count' in row and 'fields' not in row and 'evidence' not in row for row in topology['nodes'])
    boundary = [e for e in topology['edges'] if e.get('lineage_level') == 'pipeline_boundary']
    assert boundary and all(not e['writable'] for e in boundary)
    visible = {n['node_id'] for n in topology['nodes']}
    assert all({e['from_node_id'], e['to_node_id']} <= visible for e in boundary)
    detail = query_task(pack, sid, 'pipeline', pid, limit=1)
    assert len(detail['records']) == 1 and detail['total'] > 1
    assert detail['pipeline_node_id'] == pid
    skeleton = query_task(pack, sid, 'skeleton', pid)
    assert skeleton['registered_slots'][pid]['fields'] == []
    assert skeleton['registered_slots'][pid]['pipeline_local_ids']
    assert not list((pack / 'reads').rglob('*.json'))
    names = {n.raw['object'].get('fully_qualified_name'): n for n in frozen.assets.nodes.values()}
    assert names['ops.src'].raw['fields'][0]['field_id'] == 'id'
    assert names['ops.src'].raw['fields'][0]['structural_origin'] == 'sql_observed'
    assert frozen.assets.topology()['granularity'] == 'macro'
    for uid, unit in frozen.units.items():
        if unit.get('sql_structure', {}).get('literal_groups'):
            owner = next(t for t in frozen.tasks.values() if uid in t.get('required_evidence_ranges', {}))
            plan = owner['reading_plan'][uid]
            assert plan['supports'] == 'structure_only' and plan['planned_chars'] < unit['char_count'] / 4
            requests = read_requests(pack, owner['shard_id'], 'required', uid)
            assert len(requests) < 10  # No one-interval-per-comma dispatch explosion.
            lookup = sql_reading_plan(pack, owner['shard_id'], uid, purpose='literal_lookup', literal='日期160')
            assert lookup['supports'] == 'matched_items_only' and lookup['lookup_found']
            break
    else:
        pytest.fail('Expected an initialization literal index')
    for sid, task in frozen.tasks.items():
        material = json.loads((pack / 'tasks' / sid / 'materials.json').read_text(encoding='utf-8'))
        assert material['summary']['primary_chars'] == task['planned_range_chars']
        for row in material['summary']['largest_primary_sources']:
            expected = sum(sum(hi - lo for lo, hi in ranges)
                           for uid, ranges in task['required_evidence_ranges'].items()
                           if frozen.units[uid]['source_version_id'] == row['source_version_id'])
            assert row['primary_chars'] == expected


def test_exact_range_receipts_do_not_fill_gaps_or_grant_other_units(workspace):
    frozen, pack = workspace
    task = next(t for t in frozen.tasks.values() if t['candidate_evidence_unit_ids'])
    sid = task['shard_id']
    uid = next(uid for uid in task['candidate_evidence_unit_ids'] if frozen.units[uid]['char_count'] > 30)
    unit = frozen.units[uid]
    expected = {'plan_id': frozen.plan['plan_id'], 'unit_id': uid, 'text_sha256': unit['text_sha256']}
    requests = [{'unit_id': uid, 'char_range': span} for span in ([0, 10], [20, 30])]
    served = serve_ranges(pack, sid, requests)
    assert sum(len(row['text']) for row in served) == 20
    assert has_read_range(pack, sid, uid, [0, 10], expected, unit['char_count'])
    assert not has_read_range(pack, sid, uid, [5, 25], expected, unit['char_count'])
    assert not has_read_range(pack, sid, uid, None, expected, unit['char_count'])
    serve_ranges(pack, sid, [{'unit_id': uid, 'char_range': [10, 20]}])
    assert has_read_range(pack, sid, uid, [5, 25], expected, unit['char_count'])
    with pytest.raises(ValueError, match='outside shard'):
        serve_ranges(pack, sid, [{'unit_id': uid, 'char_range': [30, 31]},
                                {'unit_id': 'unallocated', 'char_range': [0, 1]}])
    assert not (pack / f'reads/{sid}/ranges/{uid}/30-31.json').exists()


def test_local_updates_are_idempotent_and_failed_updates_preserve_draft(workspace):
    frozen, pack = workspace
    task = next(t for t in frozen.tasks.values() if t['owned_node_ids'])
    sid, nid = task['shard_id'], task['owned_node_ids'][0]
    work = pack / f'tasks/{sid}/work'
    delta = {'nodes': [{'node_id': nid, 'status': 'insufficient', 'detail': 'Producer definition missing from source.'}]}
    assert update_return(work, delta)['status'] == 'saved'
    assert update_return(work, delta)['status'] == 'unchanged'
    before = (work / 'return.json').read_bytes()
    with pytest.raises(ValueError, match='identity'):
        update_return(work, {'nodes': [{'node_id': 'another-node', 'status': 'observed'}]})
    assert (work / 'return.json').read_bytes() == before
    with pytest.raises(ValueError, match='identity'):
        update_return(work, {'plan_id': 'wrong-plan'})
    assert (work / 'return.json').read_bytes() == before
    report = status_local(work)
    assert report['missing_items'] and not report['structure_errors'] and not report['ready_to_submit']
    assert report['draft_fingerprint'] == canonical_hash(json.loads(before))


def test_runtime_http_and_tool_queries_share_frozen_pipeline_identities(workspace, monkeypatch):
    from fastapi.testclient import TestClient
    from core.web_api import create_app
    from plugins.db_kb.engine import KBWorkspace

    frozen, _ = workspace
    runtime = KBWorkspace(kb_root=frozen.catalog)
    runtime.sync_from_disk()
    monkeypatch.setattr('plugins.db_kb.get_kb_workspace', lambda: runtime)
    client = TestClient(create_app())
    pid, = frozen.assets.pipeline_subgraphs
    names = {node.raw['object'].get('fully_qualified_name'): nid for nid, node in frozen.assets.nodes.items()}
    params = {'source_node_id': names['ops.src'], 'target_node_id': names['ops.result']}
    response = client.get(f'/api/plugins/db_kb/assets/pipelines/{pid}', params={'limit': 1})
    assert response.status_code == 200 and response.json()['pipeline_node_id'] == pid
    trace = client.get('/api/plugins/db_kb/assets/trace', params=params)
    tool = runtime.trace_asset_lineage(**params)
    assert trace.status_code == 200 and trace.json() == tool
    assert tool['status'] == 'found' and tool['granularity'] == 'internal'
    assert tool['segments'][0]['pipeline_node_id'] == pid
    expanded = runtime.get_asset_pipeline(pid, limit=1)
    assert expanded == response.json()
    source = next(iter(frozen.assets.source_versions))
    assert runtime.get_asset_source_impacts(source)['granularity'] == 'macro'


def test_preparation_audit_checks_real_catalog_and_required_range_cost(workspace):
    from plugins.db_kb.processing_audit import audit_preparation

    frozen, _ = workspace
    report = audit_preparation(frozen.bundle, baseline_plan=frozen.plan)
    assert report['counts']['physical_owner_changes'] == 0
    assert report['counts']['pipelines'] == 1
    assert report['primary_chars'] == sum(t['planned_range_chars'] for t in frozen.plan['tasks'] if t['core_node_ids'])
    path = frozen.catalog / 'graph/nodes.yaml'
    path.write_bytes(path.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='differs from frozen'):
        audit_preparation(frozen.bundle)


def test_failed_migration_keeps_review_report_and_never_publishes_partial_bundle(tmp_path, monkeypatch):
    from plugins.db_kb import pipeline_graph

    source, output = tmp_path / 'source', tmp_path / 'unpublished'
    source.mkdir()
    (source / 'flow.sql').write_text('INSERT INTO ops.dst(id) SELECT id FROM ops.src;', encoding='utf-8')
    original = pipeline_graph.build_pipeline_graph
    def pending(*args, **kwargs):
        assert kwargs['metadata'] and kwargs['text_assets']
        result = original(*args, **kwargs)
        result['migration']['pending'].append({'reason': 'test_ambiguous_legacy_scope', 'edge_id': 'old'})
        return result
    monkeypatch.setattr(pipeline_graph, 'build_pipeline_graph', pending)
    with pytest.raises(ValueError, match='review saved to'):
        prepare_asset_processing(source, output)
    reports = list(tmp_path.glob('unpublished.migration_pending.*.json'))
    assert len(reports) == 1 and not output.exists()
    saved = json.loads(reports[0].read_text(encoding='utf-8'))
    assert saved['status'] == 'pending' and saved['migration']['pending'][0]['edge_id'] == 'old'
    assert not list(tmp_path.glob('.processing-*'))
