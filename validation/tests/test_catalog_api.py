from copy import deepcopy

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import StaleCatalogError, asset_content_fingerprint
from plugins.db_kb.engine import KBWorkspace


def workspace(asset_root):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    return ws


def test_failed_initial_upsert_does_not_create_empty_catalog(tmp_path):
    root = tmp_path / 'new'
    ws = KBWorkspace(kb_root=root)
    with pytest.raises(ValueError):
        ws.mutate_node('upsert', node_id='bad', fields_patch=[{'bad': 'missing field identity'}])
    assert ws.assets is None
    assert not root.exists()


def test_meta_domain_increment_reset_delete_and_reload(asset_root):
    ws = workspace(asset_root)
    ws.mutate_catalog('upsert_meta', global_notes=['fixture'])
    assert load_knowledge_assets(asset_root).metadata['meta']['global_notes'] == ['fixture']
    ws.mutate_catalog('remove_meta', meta_keys=['global_notes'])
    with pytest.raises(ValueError, match='meta_keys'):
        ws.mutate_catalog('remove_meta')
    result = ws.mutate_domain('upsert', domain_id='new', name='New', add_node_ids=['shipment'],
                              add_entry_node_ids=['shipment'], add_text_ids=['metric'])
    did = result['domain_id']
    assert did in ws.assets.nodes['shipment'].raw['domain_ids']
    with pytest.raises(ValueError, match='cannot be combined'):
        ws.mutate_domain('upsert', domain_id=did, set_node_ids=[], add_node_ids=['calendar'])
    ws.mutate_domain('upsert', domain_id=did, set_entry_node_ids=[], set_node_ids=[])
    assert did not in ws.assets.nodes['shipment'].raw['domain_ids']
    ws.mutate_domain('delete', domain_id=did)
    assert did not in load_knowledge_assets(asset_root).metadata['domains']
    assert set(ws.assets.nodes) == {'shipment', 'calendar', 'daily_dispatch'}


def test_stable_field_names_open_text_kind_links_and_delete(asset_root):
    ws = workspace(asset_root)
    ws.mutate_node('upsert', node_id='shipment', fields_patch=[{'name': 'id', 'comment': 'Stable name patch'}])
    assert ws.assets.nodes['shipment'].raw['fields'][0]['field_id'] == 'id'
    ws.mutate_text('upsert', text_id='runbook', kind='runbook', title='Runbook', body='Standalone knowledge',
                   claims_patch=[{'claim_id': 'x', 'statement': 'Known rule'}],
                   add_links=[{'target_type': 'node', 'target_id': 'shipment', 'role': 'describes'}])
    tid = next(tid for tid, t in ws.assets.texts.items() if t.raw['kind'] == 'runbook')
    ws.mutate_text('upsert', text_id=tid, remove_claim_ids=['x'], remove_link_targets=['shipment'])
    assert not ws.assets.texts[tid].raw['claims']
    assert not ws.assets.texts[tid].raw['links']
    ws.mutate_text('delete', text_id=tid)
    assert tid not in load_knowledge_assets(asset_root).texts
    assert not (asset_root / 'texts' / (tid + '.md')).exists()


def test_whole_candidate_locks_and_stale_proposal(asset_root):
    ws = workspace(asset_root)
    ws.mutate_text('upsert', text_id='metric', verification={'verified_by': 'user_confirm', 'note': 'Reviewed'})
    before = asset_content_fingerprint(ws.assets)
    result = ws.mutate_node('delete', node_id='daily_dispatch')
    assert result['status'] == 'pending_user_confirmation'
    assert asset_content_fingerprint(ws.assets) == before
    assert 'daily_dispatch' in load_knowledge_assets(asset_root).nodes
    ws.mutate_node('upsert', node_id='calendar', title='Concurrent revision')
    with pytest.raises(StaleCatalogError):
        ws.confirm_lock_proposal(result['proposal_id'])
    assert 'daily_dispatch' in ws.assets.nodes


def test_node_delete_cleans_edges_and_domain_references(asset_root):
    ws = workspace(asset_root)
    with pytest.raises(ValueError, match='dependent references'):
        ws.mutate_node('delete', node_id='calendar', clean_dangling_refs=False)
    ws.mutate_node('delete', node_id='calendar')
    cold = load_knowledge_assets(asset_root)
    assert 'calendar' not in cold.nodes
    assert 'lineage-calendar' not in cold.edges
    assert 'metric' in cold.texts


def test_merge_is_transactional_and_aliases_survive_reload(asset_root):
    ws = workspace(asset_root)
    ws.mutate_catalog('upsert_meta', schema_equivalences=[{'schemas': ['ops', 'archive']}])
    ws.mutate_node('upsert', node_id='copy', object_type='table', fully_qualified_name='archive.shipment',
                   fields_patch=[{'name': 'id'}])
    copy_id = next(nid for nid, n in ws.assets.nodes.items() if n.raw['object'].get('fully_qualified_name') == 'archive.shipment')
    result = ws.mutate_node('merge', target_node_id='shipment', source_node_ids=[copy_id])
    assert result['status'] == 'applied'
    from plugins.db_kb.logical_assets import resolve_node
    assert resolve_node(load_knowledge_assets(asset_root), 'archive.shipment') == 'shipment'


def test_legacy_public_upsert_failure_preserves_memory_and_disk(asset_root, monkeypatch):
    ws = workspace(asset_root)
    before = asset_content_fingerprint(ws.assets)
    def fail(*args, **kwargs):
        raise OSError('Injected publication failure')
    monkeypatch.setattr('plugins.db_kb.catalog_api.commit_candidate', fail)
    with pytest.raises(OSError):
        ws.upsert_node(node_id='shipment', title='Should not leak')
    assert asset_content_fingerprint(ws.assets) == before
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == before


def test_pure_domain_upsert_is_unlocked_and_preserves_business_verification(asset_root):
    ws = workspace(asset_root)
    ws.mutate_node('upsert', node_id='shipment', verification={'verified_by': 'user_confirm', 'note': 'Reviewed business'})
    ws.mutate_text('upsert', text_id='metric', verification={'verified_by': 'user_confirm', 'note': 'Reviewed rule'})
    node_before, text_before = deepcopy(ws.assets.nodes['shipment'].raw), deepcopy(ws.assets.texts['metric'].raw)
    response = ws.mutate_domain('upsert', domain_id='index-only', add_node_ids=['shipment'], add_text_ids=['metric'])
    assert response['status'] == 'applied'
    did = response['domain_id']
    ws.mutate_domain('upsert', domain_id=did, summary='Only the navigation summary changes')
    assert ws.assets.nodes['shipment'].raw['domain_ids'][-1] == did
    assert ws.mutate_domain('upsert', domain_id=did, remove_node_ids=['shipment'], remove_text_ids=['metric'])['status'] == 'applied'
    assert ws.assets.nodes['shipment'].raw == node_before
    assert ws.assets.texts['metric'].raw == text_before
    assert not ws.pending_lock_proposals
    assert ws.mutate_text('upsert', text_id='metric', body='A real business change')['status'] == 'pending_user_confirmation'


def test_index_update_cannot_be_used_to_bypass_a_business_lock(asset_root):
    from plugins.db_kb.asset_mutations import clone_assets, collect_catalog_lock_diffs
    ws = workspace(asset_root)
    candidate = clone_assets(ws.assets)
    candidate.nodes['shipment'].raw['business_definition'] = 'An unrelated content change'
    with pytest.raises(ValueError, match='cannot bypass locks'):
        collect_catalog_lock_diffs(ws.assets, candidate, domain_index_update=True)
