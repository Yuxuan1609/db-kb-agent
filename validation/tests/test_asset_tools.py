import json

import pytest

from plugins.db_kb.asset_tools import (NEW_DB_KB_TOOLS, READ_METHODS, READ_TOOL_SPECS,
                                      handle, invoke_read)
from plugins.db_kb.engine import KBWorkspace


@pytest.fixture
def asset_ws(asset_root, monkeypatch):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    monkeypatch.setattr('plugins.db_kb.asset_tools.get_kb_workspace', lambda: ws)
    return ws


def test_new_tools_are_thirteen_independent_contracts():
    assert len(NEW_DB_KB_TOOLS) == 13
    assert len(READ_TOOL_SPECS) == 8
    assert set(READ_METHODS) == set(READ_TOOL_SPECS)
    for name, schema, handler in NEW_DB_KB_TOOLS:
        assert name == schema['function']['name']
        assert schema['function']['parameters']['additionalProperties'] is False
        assert callable(handler)


@pytest.mark.parametrize('name,args', [
    ('db_kb_get_catalog', {}), ('db_kb_get_domain', {'domain_id': 'dispatch'}),
    ('db_kb_get_node', {'target': 'shipment'}), ('db_kb_get_edge', {'edge_id': 'lineage-shipment'}),
    ('db_kb_get_text', {'text_id': 'metric'}),
])
def test_five_reads_use_one_semantic_projection(asset_ws, name, args):
    result = json.loads(handle(name, args))
    assert result.get('status') != 'error', result
    assert 'catalog_fingerprint' in result
    assert 'blocks' not in result
    assert 'raw' not in result
    assert len(json.dumps(result, ensure_ascii=False)) < 50000


def test_runtime_argument_validation_rejects_coercions_and_paths(asset_ws):
    assert json.loads(handle('db_kb_get_node', {'target': 'shipment', 'limit': True}))['error_code'] == 'invalid_argument'
    assert json.loads(handle('db_kb_inspect_script', {'path': '../sources/raw.sql'}))['error_code'] == 'invalid_arguments'
    assert json.loads(handle('db_kb_mutate_catalog', {'action': 'force_unlock'}))['error_code'] == 'invalid_argument'
    with pytest.raises(PermissionError):
        invoke_read('db_kb_mutate_node', asset_ws.assets, {'action': 'delete', 'node_id': 'shipment'})


def test_mutation_handler_calls_transaction_and_returns_compact_receipt(asset_ws):
    response = handle('db_kb_mutate_node', {'action': 'upsert', 'node_id': 'shipment',
                                          'business_definition': 'A useful documented definition'})
    result = json.loads(response)
    assert result['status'] == 'applied'
    assert len(response) < 5000
    assert asset_ws.assets.nodes['shipment'].raw['business_definition'] == 'A useful documented definition'
    assert 'A useful documented definition' in handle('db_kb_get_node', {'target': 'shipment'})
