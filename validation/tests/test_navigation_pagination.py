"""Navigation pages remain bounded and reconstruct the authorized frozen scope."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from plugins.db_kb.asset_model import KnowledgeAssets, pipeline_detail_page
from plugins.db_kb.processing_contracts import canonical_hash
from plugins.db_kb.shard_queries import query_task


@pytest.fixture
def navigation(monkeypatch):
    fields = [{'field_id': f'f{i:03}', 'name': f'f{i:03}'} for i in range(47)]
    nodes = [{'node_id': f'n{i:03}', 'object': {'type': 'table', 'fully_qualified_name': f'db.t{i:03}'},
              'fields': deepcopy(fields)} for i in range(53)]
    nodes.append({'node_id': 'pipe', 'object': {'type': 'temp_pipeline', 'name': 'Pipeline'}, 'fields': []})
    records = {f'local{i:03}': {'kind': 'table_instance', 'local_id': f'local{i:03}',
                              'physical_name': 'db.tmp', 'source_version_id': 'src',
                              'fields': deepcopy(fields), 'semantic': {}, 'field_diagnostics': []}
               for i in range(23)}
    records['local000']['semantic'] = {'summary': 'Existing meaning', 'field_mappings': [{'note': str(i)} for i in range(31)]}
    graph = {'pipeline_node_id': 'pipe', 'schema_version': 'pipeline_subgraph/1', 'structure_fingerprint': 'frozen',
             'records': records,
             'relations': [{'from_local_id': f'local{i:03}', 'to_local_id': f'local{i+1:03}'} for i in range(22)],
             'boundaries': [{'boundary_id': f'b{i}', 'local_id': f'local{i:03}', 'external_node_id': 'n000'} for i in range(23)],
             'diagnostics': [{'code': 'partial', 'local_id': f'local{i:03}'} for i in range(23)] +
                            [{'code': 'global', 'note': str(i)} for i in range(19)]}
    edges = [{'edge_id': f'e{i:03}', 'kind': 'lineage', 'from_node_id': f'n{i:03}',
              'to_node_id': 'pipe', 'lineage_level': 'pipeline_boundary', 'writable': False} for i in range(53)]
    context = {'owned': {'nodes': [nodes[0], nodes[-1]], 'edges': [], 'texts': []}, 'readonly': nodes[1:-1],
               'graph_edges': edges, 'topology_hints': {'ignored': {'large': 'x' * 50000}},
               'pipeline_subgraphs': {'pipe': graph}, 'evidence': {'u': {'source_version_id': 'src',
                   'sql_structure': {'field_candidates': [{'table': 'db.t000', 'column': f'c{i:03}',
                                                         'char_range': [i, i+1]} for i in range(37)]}}}}
    monkeypatch.setattr('plugins.db_kb.shard_queries.task_context', lambda *args: (None, None, None, context))
    return context, graph


def test_topology_pages_reconstruct_all_edges_with_authorized_endpoint_identities(navigation):
    context, _ = navigation
    observed_nodes, observed_edges = {}, {}
    offset = 0
    while True:
        page = query_task('.', 's', 'topology', offset=offset, limit=7)
        assert len(page['nodes']) <= 7 and len(page['edges']) <= 7
        assert 'topology_hints' not in page and page['topology_hint_count'] == 1
        visible = {n['node_id'] for n in page['nodes'] + page['endpoint_nodes']}
        assert all({e['from_node_id'], e['to_node_id']} <= visible for e in page['edges'])
        assert all('fields' not in n and 'evidence' not in n for n in page['nodes'])
        assert visible <= {n['node_id'] for n in context['owned']['nodes'] + context['readonly']}
        observed_nodes.update({n['node_id']: n for n in page['nodes']})
        observed_edges.update({e['edge_id']: e for e in page['edges']})
        if page['next_offset'] is None:
            break
        offset = page['next_offset']
    assert len(observed_nodes) == 54 and len(observed_edges) == 53
    assert query_task('.', 's', 'topology', offset=1000, limit=7)['nodes'] == []


def test_skeleton_overview_does_not_expand_fields_and_target_pages_are_lossless(navigation):
    context, _ = navigation
    overview = query_task('.', 's', 'skeleton', limit=10)
    assert len(overview['registered_slots']) == 10 and overview['total'] == 54
    assert all('fields' not in row and row['field_count'] == 47 for row in overview['registered_slots'].values())
    assert 'candidates' not in overview and overview['next_offset'] == 10
    fields, candidates = [], []
    offset = 0
    while True:
        page = query_task('.', 's', 'skeleton', 'n000', offset=offset, limit=10)
        fields += page['registered_slots']['n000']['fields']
        candidates += page['candidates']
        assert len(page['registered_slots']['n000']['fields']) <= 10 and len(page['candidates']) <= 10
        if page['next_offset'] is None:
            break
        offset = page['next_offset']
    assert fields == context['owned']['nodes'][0]['fields']
    assert len(candidates) == 37 and len({c['column'] for c in candidates}) == 37
    locals_seen = []
    for offset in range(0, 23, 5):
        page = query_task('.', 's', 'skeleton', 'pipe', offset=offset, limit=5)
        locals_seen += page['registered_slots']['pipe']['pipeline_local_ids']
    assert len(locals_seen) == len(set(locals_seen)) == 23
    with pytest.raises(ValueError, match='outside'):
        query_task('.', 's', 'skeleton', 'unallocated')


def test_pipeline_projection_bounds_related_metadata_and_pages_explicit_fields(navigation):
    _, graph = navigation
    before = canonical_hash(graph)
    page = query_task('.', 's', 'pipeline', 'pipe', limit=1)
    assert len(page['records']) == len(page['boundaries']) == len(page['diagnostics']) == 1
    assert len(page['unbound_diagnostics']) == 1 and page['unbound_diagnostics_page']['total'] == 19
    record = page['records']['local000']
    assert 'fields' not in record and record['field_count'] == 47
    assert page['graph_counts']['boundaries'] == 23
    fields, mappings = [], []
    for offset in range(0, 47, 7):
        local = query_task('.', 's', 'pipeline', 'pipe', local_id='local000', offset=offset, limit=7)
        row = local['records']['local000']
        assert len(row['fields']) <= 7 and len(row['semantic']['field_mappings']) <= 7
        fields += row['fields']; mappings += row['semantic']['field_mappings']
        runtime = KnowledgeAssets.pipeline_detail(SimpleNamespace(pipeline_subgraphs={'pipe': graph}),
                                                   'pipe', offset=offset, limit=7, local_id='local000')
        assert {k: v for k, v in local.items() if k != 'scope'} == runtime
    assert fields == graph['records']['local000']['fields']
    assert mappings == graph['records']['local000']['semantic']['field_mappings']
    assert canonical_hash(graph) == before
    with pytest.raises(ValueError, match='outside'):
        query_task('.', 's', 'pipeline', 'pipe', local_id='unallocated')


def test_unresolved_diagnostic_references_remain_visible_in_unbound_pages(navigation):
    _, graph = navigation
    unresolved = {'code': 'unresolved_refs', 'local_ids': ['missing']}
    mixed = {'code': 'partly_bound', 'local_ids': ['missing', 'local000']}
    graph['diagnostics'] = [unresolved, mixed]
    page = pipeline_detail_page(graph, limit=1)
    assert page['diagnostics'] == [mixed]
    assert page['unbound_diagnostics'] == [unresolved]
    assert page['graph_counts']['diagnostics'] == 2
    assert page['unbound_diagnostics_page']['total'] == 1


@pytest.mark.parametrize('mode', ['topology', 'pipeline', 'skeleton'])
@pytest.mark.parametrize('offset,limit', [(-1, 10), (0, 0), (0, 1001), (False, 10)])
def test_navigation_rejects_invalid_pages(navigation, mode, offset, limit):
    with pytest.raises(ValueError, match='pagination'):
        query_task('.', 's', mode, 'pipe' if mode == 'pipeline' else None, offset=offset, limit=limit)

def test_step_skeleton_pages_existing_diagnostics(navigation):
    _, graph = navigation
    diag = [{'code': 'unbound_target_columns', 'ordinal': i} for i in range(5)]
    graph['records']['local001'].update(kind='step', fields=[], field_diagnostics=diag)
    seen = []
    for offset in (0, 2, 4):
        page = query_task('.', 's', 'skeleton', 'local001', offset=offset, limit=2)
        assert page['pages']['field_diagnostics']['total'] == page['total'] == 5
        seen.extend(page['registered_slots']['local001']['field_diagnostics'])
    assert seen == diag
    assert page['next_offset'] is None

@pytest.mark.parametrize(('physical', 'node', 'match'), [
    ('catalog.ops.src_20260101', 'ops.src_{YYYYMMDD}', True),
    ('one.ops.src', 'two.ops.src', False),
    ('other.src', 'ops.src', False),
    ('ops.src_20260101', 'ops.src_20260102', False),
])
def test_edge_endpoint_respects_namespace_and_concrete_versions(physical, node, match):
    from plugins.db_kb.shard_queries import _matches_endpoint

    assert _matches_endpoint(physical, node) is match
