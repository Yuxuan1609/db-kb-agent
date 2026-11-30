"""Acceptance through the two mounted tool schemas, with real M3 submissions."""
from pathlib import Path
import shutil

import pytest
from core.tools.registry import ToolRegistry
from plugins.catalog_builder import mount_tools
from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import asset_content_fingerprint
from plugins.db_kb.shard_assembly import submit_work
from plugins.db_kb.shard_reads import serve_ranges


def tool(reg, name, **args):
    import json
    receipt = read_json(Path(json.loads(reg.dispatch(name, args))['receipt_path']))
    if receipt['execution_status'] == 'error':
        raise ValueError(receipt['message'])
    return read_json(Path(receipt['result_path']))


def submit_local(workspace, *, text_body=None, describe=None):
    pack = workspace / 'dispatch'
    manifest = read_json(pack / 'manifest.json')
    for sid in manifest['tasks']:
        task = pack / 'tasks' / sid
        context = read_json(task / 'context.json')
        units = context['evidence']
        spans = [{'unit_id': uid, 'char_range': [0, u['char_count']]} for uid, u in units.items() if u['char_count']]
        serve_ranges(pack, sid, spans)
        reply = read_json(task / 'work/return.json')
        for row in reply['nodes'] + reply['edges'] + reply['texts']:
            row.update(status='observed', detail='Checked the supplied material', evidence=list(units))
        if text_body:
            for row in reply['texts']:
                row['semantic'] = {'body': text_body, 'basis': 'direct'}
        if describe:
            unit = next(uid for uid, u in units.items() if u['kind'] == 'document')
            reply['documents'] = [{'source_name': units[unit]['rel_paths'][0], 'unit_id': unit,
                                   'scope': '', 'claim_key': 'scope', 'statement': text_body, 'basis': 'direct',
                                   'links': [{'target_id': describe, 'target_type': 'node', 'role': 'describes'}]}]
        for records in reply.get('pipeline_details', {}).values():
            for row in records.values():
                if row['status'] == 'TODO':
                    row.update(status='observed', detail='Checked the local statement', evidence=list(units),
                               semantic={'summary': 'Copies identifiers from the input', 'basis': 'direct'})
        write_json(task / 'work/return.json', reply)
        submit_work(task / 'work')


@pytest.fixture
def reg():
    reg = ToolRegistry('append-test')
    mount_tools(reg, None)
    return reg


def start(reg, root, source, work, **extra):
    return tool(reg, 'catalog_builder', mode='append', catalog_root=str(root), source_dir=str(source),
                workspace_dir=str(work), load_guidance=False, **extra)


def phase(reg, work, action, **args):
    return tool(reg, 'catalog_finalize', action=action, workspace_dir=str(work), **args)['result']


def test_versions_duplicate_and_occurrence_only(asset_root, tmp_path, reg):
    source = tmp_path / 'job.sql'
    data = 'CREATE TABLE ops.new_table(id INT);\nINSERT INTO ops.new_table(id) SELECT s.id FROM ops.shipment s;'
    source.write_text(data, encoding='utf-8')
    work = tmp_path / 'first'
    before = load_knowledge_assets(asset_root)
    prepared = start(reg, asset_root, source, work)
    assert prepared['evidence_units'] > 0 and prepared['evidence_chars'] > 0
    sid, = prepared['prompt_files']
    assert prepared['task_prompt'] == prepared['prompt_files'][sid]
    with pytest.raises(ValueError):
        phase(reg, work, 'assemble')
    submit_local(work)
    staged = phase(reg, work, 'assemble', domain_id='dispatch')
    assert staged['affected']['nodes']['updated'] == ['shipment']
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == asset_content_fingerprint(before)
    assert phase(reg, work, 'publish')['status'] == 'applied'
    assert phase(reg, work, 'publish')['status'] == 'already_applied'

    assert read_json(asset_root / 'checks/publication.json')['scope']['last_append']['submitted_shards'] == [sid]
    assert sid in (asset_root / 'checks/report.md').read_text(encoding='utf-8')
    first = load_knowledge_assets(asset_root)
    out, = staged['affected']['nodes']['added']
    assert set(first.metadata['domains']['dispatch']['node_ids']) == set(first.nodes)
    assert first.nodes['shipment'].raw['domain_ids'] == before.nodes['shipment'].raw['domain_ids']
    edge, = [e.raw for e in first.edges.values() if e.raw.get('to_node_id') == out]
    assert edge['from_node_id'] == 'shipment' and edge['direct_step_refs'][0]['evidence'][0]['locator']['lines']
    stable = asset_content_fingerprint(first)
    repeat = tmp_path / 'repeat'
    assert start(reg, asset_root, source, repeat)['status'] == 'unchanged'
    assert not (repeat / 'prepare').exists()
    assert phase(reg, repeat, 'publish')['status'] == 'unchanged'
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == stable
    copy = tmp_path / 'copy.sql'
    shutil.copyfile(source, copy)
    alias = tmp_path / 'alias'
    start(reg, asset_root, copy, alias)
    assert not (alias / 'dispatch').exists()
    phase(reg, alias, 'assemble')
    phase(reg, alias, 'publish')
    assert read_json(asset_root / 'checks/publication.json')['scope']['last_append']['submitted_shards'] == []
    source.write_text(data.replace('SELECT s.id','SELECT s.alt_id'), encoding='utf-8')
    work2 = tmp_path / 'newversion'
    start(reg, asset_root, source, work2)
    submit_local(work2)
    phase(reg, work2, 'assemble')
    phase(reg, work2, 'publish')
    current = load_knowledge_assets(asset_root)
    script, = [t for t in current.texts.values() if t.raw.get('title') == 'job']
    versions = script.raw['script_versions']
    assert len(versions) == 2
    assert [(asset_root / v['code_path']).read_text(encoding='utf-8') for v in versions] == [data, source.read_text(encoding='utf-8')]
    assert len(current.edges) == len(first.edges) and len(current.nodes) == len(first.nodes)
    from plugins.db_kb.asset_tools import invoke_read
    node_view = invoke_read('db_kb_get_node', current, {'target': 'ops.new_table'})
    assert out in str(node_view)
    edge_view = invoke_read('db_kb_get_edge', current, {'from_node': 'ops.shipment', 'to_node': 'ops.new_table',
                                                        'include_evidence_locators': True})
    assert edge['edge_id'] in str(edge_view)
    old_sid = versions[0]['source_version_id']
    assert old_sid in read_json(work2 / 'prior_evidence.json')['assets_to_review']
    assert {v['source_version_id'] for v in versions} == {r['source_version_id'] for r in current.edges[edge['edge_id']].raw['direct_step_refs']}
    mappings = current.edges[edge['edge_id']].raw['field_mappings']
    assert {m['from_field'].split('.')[-1] for m in mappings} == {'id', 'alt_id'}
    assert all(len({r['source_version_id'] for r in m['evidence']}) == 1 for m in mappings)


def test_document_scope_and_stale_batch(asset_root, tmp_path, reg):
    doc = tmp_path / 'note.md'
    doc.write_text('Shipment identifiers refer to orders accepted at the depot.', encoding='utf-8')
    work = tmp_path / 'doc-work'
    start(reg, asset_root, doc, work, related_node_ids=['shipment'])
    submit_local(work, text_body='Shipment identifiers refer to orders accepted at the depot.')
    phase(reg, work, 'assemble')
    import yaml
    manifest = asset_root / 'kb.yaml'
    data = yaml.safe_load(manifest.read_text(encoding='utf-8'))
    data['title'] = 'Another edit'
    manifest.write_text(yaml.safe_dump(data), encoding='utf-8')
    with pytest.raises(ValueError, match='Target changed'):
        phase(reg, work, 'publish')
    assert len(load_knowledge_assets(asset_root).source_versions) == 2
    fresh = tmp_path / 'retry'
    start(reg, asset_root, doc, fresh, related_node_ids=['shipment'])
    submit_local(fresh, text_body='Depot acceptance is the identifier scope.', describe='shipment')
    phase(reg, fresh, 'assemble')
    phase(reg, fresh, 'publish')
    a = load_knowledge_assets(asset_root)
    assert any(t.raw.get('title') == 'note' and any(link['target_id'] == 'shipment' for link in t.raw['links'])
               for t in a.texts.values())


def test_locked_append_uses_host_confirmation(asset_root, tmp_path, reg, monkeypatch):
    import yaml
    from plugins.db_kb.engine import KBWorkspace
    f = asset_root / 'graph/nodes.yaml'
    data = yaml.safe_load(f.read_text(encoding='utf-8'))
    data['nodes'][0]['verification'] = {'locked': True, 'note': 'Reviewed'}
    f.write_text(yaml.safe_dump(data), encoding='utf-8')
    ws = KBWorkspace(asset_root)
    ws.sync_from_disk()
    assert ws.assets.nodes['shipment'].raw['verification']['verified_at'] == ''
    monkeypatch.setattr('plugins.db_kb.engine.get_kb_workspace', lambda: ws)
    monkeypatch.setattr('plugins.db_kb.catalog_api.try_interactive_web_qa_confirmation', lambda *a: None)
    doc = tmp_path / 'locked.sql'
    doc.write_text('INSERT INTO ops.archive(id) SELECT s.id FROM ops.shipment s;', encoding='utf-8')
    work = tmp_path / 'locked-work'
    start(reg, asset_root, doc, work)
    submit_local(work)
    phase(reg, work, 'assemble')
    before = asset_content_fingerprint(ws.assets)
    result = phase(reg, work, 'publish')
    assert result['status'] == 'pending_user_confirmation'
    assert phase(reg, work, 'publish')['proposal_id'] == result['proposal_id']
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == before
    assert ws.confirm_lock_proposal(result['proposal_id'])['status'] == 'applied'
    assert phase(reg, work, 'publish')['status'] == 'already_applied'

def test_payload_corruption_and_reviewed_revision(asset_root, tmp_path, reg):
    source = tmp_path / 'note.md'
    source.write_text('A new operational definition.', encoding='utf-8')
    work = tmp_path / 'prepared'
    start(reg, asset_root, source, work)
    submit_local(work, text_body='First reading.')
    change = phase(reg, work, 'assemble')
    sources = load_knowledge_assets(Path(change['m3_report']).parent / 'catalog').source_versions
    v = next(iter(sources.values())).raw
    file = Path(change['m3_report']).parent / 'catalog' / v['snapshot_path']
    file.write_bytes(b'wrong')
    before = asset_content_fingerprint(load_knowledge_assets(asset_root))
    with pytest.raises(ValueError, match='hash mismatch'):
        phase(reg, work, 'publish')
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == before
    file.write_bytes(source.read_bytes())
    sid, = read_json(work/'dispatch/manifest.json')['tasks']
    local = work/'dispatch/tasks'/sid/'work'
    reply = read_json(local/'return.json')
    from plugins.db_kb.processing_contracts import canonical_hash
    revision = canonical_hash(reply)
    reply['texts'][0]['semantic']['body'] = 'Revised reading.'
    write_json(local/'return.json', reply)
    submit_work(local, replaces=revision)
    with pytest.raises(ValueError, match='assemble the revised'):
        phase(reg, work, 'publish')
    phase(reg, work, 'assemble')
    assert phase(reg, work, 'publish')['status'] == 'applied'
    assert any(t.body == 'Revised reading.' for t in load_knowledge_assets(asset_root).texts.values())


def test_pipeline_append_versions_keep_local_steps_and_real_endpoint(asset_root, tmp_path, reg):
    source = tmp_path / 'pipeline.sql'
    for i, field in enumerate(('id', 'other_id')):
        source.write_text('CREATE TABLE ops.new_result (id INT);\n'
                          f'INSERT INTO ops.tmp_work(id) SELECT s.{field} FROM ops.shipment s;\n'
                          'INSERT INTO ops.new_result(id) SELECT id FROM ops.tmp_work;\n', encoding='utf-8')
        work = tmp_path / f'pipeline-{i}'
        start(reg, asset_root, source, work)
        submit_local(work)
        phase(reg, work, 'assemble')
        phase(reg, work, 'publish')
        current = load_knowledge_assets(asset_root)
        graph, = current.pipeline_subgraphs.values()
        assert any(b['external_node_id'] == 'shipment' for b in graph['boundaries'])
        assert len({r['source_version_id'] for r in graph['records'].values()}) == i + 1
