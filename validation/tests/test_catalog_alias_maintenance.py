from plugins.db_kb.engine import KBWorkspace


def test_retired_ids_are_accepted_in_domain_edge_and_text_references(asset_root):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    ws.mutate_catalog('upsert_meta', schema_equivalences=[{'schemas': ['ops', 'archive']}])
    row = ws.mutate_node('upsert', node_id='copy', fully_qualified_name='archive.shipment', object_type='table',
                         fields_patch=[{'field_id': 'native_id', 'name': 'id'}])
    retired = row['node_id']
    ws.mutate_node('merge', target_node_id='shipment', source_node_ids=[retired])
    dom = ws.mutate_domain('upsert', domain_id='alias', add_node_ids=[retired], add_entry_node_ids=[retired])
    assert ws.assets.metadata['domains'][dom['domain_id']]['node_ids'] == ['shipment']
    ws.mutate_domain('upsert', domain_id=dom['domain_id'], remove_node_ids=[retired], remove_entry_node_ids=[retired])
    assert ws.assets.metadata['domains'][dom['domain_id']]['node_ids'] == []
    assert dom['domain_id'] not in ws.assets.nodes['shipment'].raw['domain_ids']
    edge = ws.mutate_edge('upsert', relation_kind='lineage', from_node_id=retired,
                          to_node_id='daily_dispatch', transformation_id='new-path',
                          field_mappings_patch=[{'from_field': 'native_id', 'to_field': 'id'}])
    assert ws.assets.edges[edge['edge_id']].raw['from_node_id'] == 'shipment'
    assert ws.assets.edges[edge['edge_id']].raw['field_mappings'][0]['from_field'] == 'id'
    text = ws.mutate_text('upsert', text_id='alias-text', title='Alias mount', kind='knowledge',
                          add_links=[{'target_type': 'field', 'target_id': retired + '#field.native_id', 'role': 'describes'}])
    assert ws.assets.texts[text['text_id']].raw['links'][0]['target_id'] == 'shipment#field.id'


def test_qualified_mapping_patch_updates_existing_semantic_pair(asset_root):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    ws.mutate_edge('upsert', edge_id='lineage-shipment', field_mappings_patch=[{'from_field': 'id', 'to_field': 'id'}])
    ws.mutate_edge('upsert', edge_id='lineage-shipment', field_mappings_patch=[
        {'from_field': 'shipment#field.id', 'to_field': 'daily_dispatch#field.id', 'note': 'Revised'}])
    mappings = ws.assets.edges['lineage-shipment'].raw['field_mappings']
    assert len(mappings) == 1
    assert mappings[0]['note'] == 'Revised'
