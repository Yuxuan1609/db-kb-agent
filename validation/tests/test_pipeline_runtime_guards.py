"""Live updates must not bypass the structure contract enforced by M3/load."""
from copy import deepcopy

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.engine import KBWorkspace
from plugins.db_kb.processing_contracts import catalog_fingerprint
from test_pipeline_compiler import pipeline_bundle


def test_runtime_rejects_pipeline_structure_before_mutating_memory_or_disk(tmp_path):
    _, catalog, _, ref = pipeline_bundle(tmp_path)
    runtime = KBWorkspace(kb_root=catalog)
    runtime.sync_from_disk()
    assets = runtime._ensure_or_init_assets()
    before = catalog_fingerprint(catalog)
    node, edge = deepcopy(assets.nodes['pipe'].raw), deepcopy(assets.edges['pin'].raw)
    attempts = [
        lambda: runtime.upsert_node(node_id='pipe', fields_patch=[{'field_id': 'fake', 'name': 'fake'}]),
        lambda: runtime.upsert_node(node_id='pipe', object_meta={'type': 'table'}),
        lambda: runtime.upsert_node(node_id='pipe', object_meta={'subgraph_ref': 'graph/pipelines/other.json'}),
        lambda: runtime.upsert_node(node_id='pipe', object_meta={'fully_qualified_name': 'ops.fake'}),
        lambda: runtime.upsert_node(node_id='new', object_meta={'type': 'temp_pipeline'}),
        lambda: runtime.upsert_node(node_id='pipe', evidence=[{**ref, 'source_version_id': 'unknown'}]),
        lambda: runtime.upsert_edge(edge_id='pin', join_keys=[{'left': 'fake', 'right': 'fake'}]),
        lambda: runtime.upsert_edge(edge_id='pin', field_mappings=[{'from_field': 'id', 'to_field': 'id'}]),
        lambda: runtime.upsert_edge(edge_id='pin', from_node_id='result'),
        lambda: runtime.upsert_edge(from_node_id='result', to_node_id='pipe'),
        lambda: runtime.upsert_edge(edge_id='pin', kind='association', node_ids=['raw', 'pipe']),
    ]
    for mutate in attempts:
        with pytest.raises(ValueError):
            mutate()
        assert catalog_fingerprint(catalog) == before
        assert assets.nodes['pipe'].raw == node and assets.edges['pin'].raw == edge
        assert not runtime.pending_lock_proposals
        assert load_knowledge_assets(catalog).pipeline_subgraphs
    assert runtime.upsert_node(node_id='pipe', business_definition='Staged transformation', evidence=[ref])['status'] == 'applied'
    assert runtime.upsert_edge(edge_id='pin', summary='Upstream boundary', evidence=[ref])['status'] == 'applied'
    cold = load_knowledge_assets(catalog)
    assert cold.nodes['pipe'].raw['business_definition'] == 'Staged transformation'
    assert cold.edges['pin'].raw['summary'] == 'Upstream boundary'


def test_confirmed_lock_proposal_cannot_publish_invalid_pipeline_structure(tmp_path):
    _, catalog, _, _ = pipeline_bundle(tmp_path)
    runtime = KBWorkspace(kb_root=catalog)
    runtime.sync_from_disk()
    assets = runtime._ensure_or_init_assets()
    before = catalog_fingerprint(catalog)
    invalid = {**deepcopy(assets.nodes['pipe'].raw), 'fields': [{'field_id': 'fake', 'name': 'fake'}]}
    with pytest.raises(ValueError, match='frozen'):
        runtime._commit_asset_mutation(asset_kind='node', asset_id='pipe', raw=invalid)
    assert catalog_fingerprint(catalog) == before and not assets.nodes['pipe'].raw['fields']
