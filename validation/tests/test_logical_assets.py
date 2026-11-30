"""Logical normalization must preserve scoped facts and every structured link."""
from copy import deepcopy

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import ObjectRelationEdge, TextAsset
from plugins.db_kb.logical_assets import (
    AmbiguousIdentity, apply_logical_migration, candidate_node_groups, merge_edges,
    merge_nodes, merge_texts, resolve_edge, resolve_node, resolve_text,
)
from plugins.db_kb.pipeline_graph import structural_fingerprint, validate_subgraph


def equivalents(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.metadata['meta'] = {'schema_equivalences': [{'schemas': ['a', 'b']}]}
    for nid, schema, fid in [('shipment', 'a', 'id'), ('calendar', 'b', 'native_id')]:
        raw = assets.nodes[nid].raw
        raw['object'].update(schema=schema, name='entity', fully_qualified_name=f'{schema}.entity')
        raw['fields'] = [{'field_id': fid, 'name': 'id', 'data_type': 'text'}]
    return assets


def test_declared_merge_preserves_aliases_and_rewrites_fields_and_domains(asset_root):
    assets = equivalents(asset_root)
    assets.metadata['domains']['dispatch'].update(node_ids=['shipment', 'calendar'], entry_node_ids=['calendar'])
    edge = assets.edges['lineage-calendar'].raw
    edge['field_mappings'] = [{'from_field': 'native_id', 'to_field': 'id'}]
    assets.texts['metric'].raw['links'].append(
        {'target_type': 'field', 'target_id': 'calendar#field.native_id', 'role': 'describes'})
    assets.texts['metric'].raw['claims'] = [{'claim_id': 'literal', 'statement': 'calendar'}]
    report = merge_nodes(assets, 'shipment', ['calendar'])
    assert report['merged_node_ids'] == ['calendar']
    assert resolve_node(assets, 'calendar') == 'shipment'
    assert resolve_node(assets, 'b.entity') == 'shipment'
    assert resolve_node(assets, 'entity') == 'shipment'
    assert assets.edges['lineage-calendar'].raw['from_node_id'] == 'shipment'
    assert assets.edges['lineage-calendar'].raw['field_mappings'][0]['from_field'] == 'id'
    assert assets.metadata['domains']['dispatch']['entry_node_ids'] == ['shipment']
    assert assets.texts['metric'].raw['links'][-1]['target_id'] == 'shipment#field.id'
    assert assets.texts['metric'].raw['claims'][0]['statement'] == 'calendar'
    assert assets.nodes['shipment'].raw['object']['schemas'] == ['a', 'b']
    assert merge_nodes(assets, 'shipment', ['calendar'])['merged_node_ids'] == []


def test_short_name_is_ambiguous_until_reviewed_equivalence_is_applied(asset_root):
    assets = equivalents(asset_root)
    with pytest.raises(AmbiguousIdentity):
        resolve_node(assets, 'entity')
    assert len(candidate_node_groups(assets)) == 1
    assets.metadata.pop('meta')
    assert not candidate_node_groups(assets)
    with pytest.raises(ValueError, match='No declared'):
        merge_nodes(assets, 'shipment', ['calendar'])


def test_field_conflicts_and_source_locks_are_retained(asset_root):
    assets = equivalents(asset_root)
    source = assets.nodes['calendar'].raw
    source['fields'][0].update(data_type='integer', comment='Only batch B',
                               verification={'verified_by': 'user_confirm', 'locked': True})
    merge_nodes(assets, 'shipment', ['calendar'])
    field = assets.nodes['shipment'].raw['fields'][0]
    assert field['verification']['locked']
    assert field['data_type'] == 'text'
    differences = field['extensions']['db_kb']['logical']['variant_assertions']
    assert differences[0]['origin_id'] == 'calendar'
    assert differences[0]['values']['data_type'] == 'integer'


def test_parallel_transformations_and_direct_bindings_do_not_collapse(asset_root):
    assets = equivalents(asset_root)
    a = assets.edges['lineage-shipment'].raw
    assets.edges['same'] = ObjectRelationEdge({**deepcopy(a), 'edge_id': 'same'})
    assets.edges['parallel'] = ObjectRelationEdge({**deepcopy(a), 'edge_id': 'parallel', 'transformation_id': 'other'})
    merge_edges(assets, 'lineage-shipment', ['same'])
    assert resolve_edge(assets, 'same') == 'lineage-shipment'
    with pytest.raises(ValueError, match='Different transformations'):
        merge_edges(assets, 'lineage-shipment', ['parallel'])


def test_text_family_keeps_claim_conflicts_and_independent_bodies(asset_root):
    assets = equivalents(asset_root)
    first = assets.texts['metric']
    second = deepcopy(first)
    second.raw['text_id'] = 'second'
    second.raw['claims'][0]['text'] = 'Different batch rule'
    second.body = 'Different batch body'
    assets.texts['second'] = second
    with pytest.raises(ValueError, match='identity basis'):
        merge_texts(assets, 'metric', ['second'], identity_note='')
    merge_texts(assets, 'metric', ['second'], identity_note='Reviewed two batch variants')
    assert resolve_text(assets, 'second') == 'metric'
    assert 'Different batch body' in first.body
    assert len({c['claim_id'] for c in first.raw['claims']}) == 2


def test_pipeline_migration_only_changes_external_identity(tmp_path):
    from test_pipeline_compiler import pipeline_bundle
    _, catalog, _, _ = pipeline_bundle(tmp_path)
    assets = load_knowledge_assets(catalog)
    graph = assets.pipeline_subgraphs['pipe']
    graph['records']['input']['physical_name'] = 'physical.before'
    graph['records']['output']['physical_name'] = 'physical.after'
    graph['paths'] = [{'path_id': 'historic', 'from_node_id': 'raw', 'to_node_id': 'result',
                      'legacy_conclusion': {'from_node_id': 'raw', 'to_node_id': 'result',
                                            'summary': 'Original physical edge conclusion'}}]
    before = deepcopy(graph)
    merge_nodes(assets, 'result', ['raw'], identity_note='Reviewed logical variants, physical states remain distinct')
    graph = assets.pipeline_subgraphs['pipe']
    assert graph['records']['input']['external_node_id'] == 'result'
    assert graph['records']['input']['physical_name'] == 'physical.before'
    assert graph['records']['output']['physical_name'] == 'physical.after'
    assert graph['relations'] == before['relations']
    assert graph['paths'][0]['from_node_id'] == 'result'
    assert graph['paths'][0]['legacy_conclusion'] == before['paths'][0]['legacy_conclusion']
    assert graph['structure_fingerprint'] == structural_fingerprint(graph)
    validate_subgraph(graph, nodes={k: v.raw for k, v in assets.nodes.items()}, source_versions=assets.source_versions)


def test_explicit_time_convention_and_idempotent_migration(asset_root):
    assets = equivalents(asset_root)
    assets.nodes['shipment'].raw['object'].update(name='entity_20260101', fully_qualified_name='a.entity_20260101')
    assets.nodes['calendar'].raw['object'].update(name='entity_20260201', fully_qualified_name='b.entity_20260201')
    assert candidate_node_groups(assets) == []
    assets.metadata['meta']['time_variant_conventions'] = [{'pattern': r'_\d{8}$', 'replacement': '_{date}'}]
    report = apply_logical_migration(assets)
    assert len(report['nodes']) == 1
    assert apply_logical_migration(assets)['nodes'] == []
