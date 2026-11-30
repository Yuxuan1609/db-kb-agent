from copy import deepcopy
import hashlib
import json

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge, TextAsset
from plugins.db_kb.lineage_context import run
from plugins.db_kb.logical_assets import AmbiguousIdentity, resolve_node, resolve_node_info
from plugins.db_kb.query_contracts import QueryError, dumps


def pipe_assets(tmp_path, scripts=None, external=None, internal=None):
    from test_pipeline_graph import make_graph
    from test_pipeline_queries import assets_for
    built = assets_for(make_graph(scripts or {'run.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a;\nINSERT INTO db.z SELECT id FROM db.tmp1;'},
                                 external or ['db.a', 'db.z'], internal or ['db.tmp1', 'db.tmp2']))
    return KnowledgeAssets(root=tmp_path, metadata={'catalog_id': 'pipeline', 'kb_id': 'pipeline', 'format_version': '0.2', 'domains': {}},
        nodes={nid: DataObjectNode(node.raw) for nid, node in built.nodes.items()},
        edges={eid: ObjectRelationEdge(edge.raw) for eid, edge in built.edges.items()}, texts={},
        source_versions={}, occurrences={}, domain_index={}, text_target_index={}, evidence_index={},
        pipeline_subgraphs=built.pipeline_subgraphs)


def add_script(assets, code, nodes, version='v1'):
    path = assets.root / 'scripts' / f'{version}.sql'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode('utf-8'))
    assets.texts['script'] = TextAsset({'text_id': 'script', 'kind': 'script', 'title': '已知写入',
        'links': [{'target_type': 'node', 'target_id': nid, 'role': 'describes'} for nid in nodes],
        'script_versions': [{'version_id': version, 'source_version_id': 'src-v1',
                             'code_path': path.relative_to(assets.root).as_posix(),
                             'content_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}]}, 'Known SQL')
    return path


def pair(result, source, target):
    names = {seed['input']: seed['seed_ref'] for seed in result['seeds']}
    return next(row for row in result['pair_results']
                if row['from_seed_ref'] == names[source] and row['to_seed_ref'] == names[target])


def test_readonly_calendar_resolution_is_scoped_and_preserves_strict_mutation(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes['daily_dispatch'].raw['object']['fully_qualified_name'] = 'ops.daily_{YYYYMMDD}'
    found = resolve_node_info(assets, 'ops.daily_20261110')
    assert found['node_id'] == 'daily_dispatch' and found['match_kind'] == 'time_variant'
    assert found['physical_name'] == 'ops.daily_20261110'
    assert found['date_bindings'][0]['value'] == '20261110'
    with pytest.raises(KeyError):
        resolve_node(assets, 'ops.daily_20261110')
    for name in ('other.daily_20261110', 'ops.daily_20261399'):
        with pytest.raises(KeyError):
            resolve_node_info(assets, name)
    assets.nodes['calendar'].raw['object']['fully_qualified_name'] = 'other.daily_{YYYYMMDD}'
    with pytest.raises(AmbiguousIdentity):
        resolve_node_info(assets, 'daily_20261110')


def test_physical_variants_support_months_but_arbitrary_numeric_names_do_not(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes['shipment'].raw['object']['physical_variants'] = [{'fully_qualified_name': 'ops.month_202609'}]
    assert resolve_node_info(assets, 'ops.month_202611')['node_id'] == 'shipment'
    with pytest.raises(KeyError):
        resolve_node_info(assets, 'ops.month_202613')
    assets.nodes['calendar'].raw['object']['fully_qualified_name'] = 'ops.product_202601'
    with pytest.raises(KeyError):
        resolve_node_info(assets, 'ops.product_202602')


def test_both_is_two_directed_walks_not_zigzag_through_shared_result(asset_root):
    assets = load_knowledge_assets(asset_root)
    result = run(assets, targets=['shipment'])
    assert set(result['nodes']) == {'shipment', 'daily_dispatch'}
    assert 'calendar' not in result['nodes']
    assert result['trace_summary'] == 'not_requested'
    assert all(relation['from'] == 'shipment' for relation in result['relations'].values())


def test_association_remains_one_hyperedge_and_does_not_expand(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    assets.nodes['fourth'] = DataObjectNode({'node_id': 'fourth', 'object': {'name': 'fourth', 'type': 'table'}, 'fields': []})
    assets.edges['assoc'] = ObjectRelationEdge({'edge_id': 'assoc', 'kind': 'association',
                                               'node_ids': ['shipment', 'calendar', 'daily_dispatch']})
    assets.edges['assoc2'] = ObjectRelationEdge({'edge_id': 'assoc2', 'kind': 'association', 'node_ids': ['calendar', 'fourth']})
    result = run(assets, targets=['shipment'])
    assert len(result['relations']) == 1
    association = next(iter(result['relations'].values()))
    assert not association['directed'] and len(association['members']) == 3
    assert 'fourth' not in result['nodes'] and result['paths'] == []


def test_boundary_only_graph_has_recoverable_synthetic_ids_and_real_proof(tmp_path):
    assets = pipe_assets(tmp_path)
    assets.edges = {}
    result = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace')
    assert pair(result, 'db.a', 'db.z')['exact_trace_status'] == 'found'
    assert result['paths'] and result['paths'][0]['exact_trace_status'] == 'found'
    assert all('edge_id' not in row and row['read_queries'][0]['tool'] == 'db_kb_get_node'
               for row in result['relations'].values())
    assert set(result['paths'][0]['relation_ids']) <= result['relations'].keys()


def test_late_pipeline_input_does_not_reach_earlier_output(tmp_path):
    assets = pipe_assets(tmp_path, {'run.sql':
        'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
        'INSERT INTO db.early SELECT id FROM db.tmp1;\n'
        'INSERT INTO db.tmp2 SELECT x.id FROM db.tmp1 x JOIN db.b b ON x.id=b.id;\n'
        'INSERT INTO db.late SELECT id FROM db.tmp2;'}, ['db.a', 'db.b', 'db.early', 'db.late'])
    early = run(assets, targets=['db.b'], to_target='db.early')
    late = run(assets, targets=['db.b'], to_target='db.late')
    assert pair(early, 'db.b', 'db.early')['logical_connectivity'] == 'connected'
    assert pair(early, 'db.b', 'db.early')['exact_trace_status'] == 'not_found'
    assert early['paths'][0]['exact_trace_status'] == 'not_found'
    assert pair(late, 'db.b', 'db.late')['exact_trace_status'] == 'found'


def test_parallel_edges_are_not_blanket_verified(asset_root):
    assets = load_knowledge_assets(asset_root)
    twin = deepcopy(assets.edges['lineage-shipment'].raw)
    twin.update(edge_id='other-transform', transformation_id='other')
    assets.edges['other-transform'] = ObjectRelationEdge(twin)
    result = run(assets, targets=['shipment'], to_target='daily_dispatch')
    paths = [p for p in result['paths'] if p['node_keys'][0] == 'shipment']
    assert len(paths) == 2
    assert sorted(p['exact_trace_status'] for p in paths) == ['found', 'not_checked']
    assert pair(result, 'shipment', 'daily_dispatch')['exact_trace_status'] == 'found'


def test_distinct_dates_keep_two_seeds_and_cannot_be_a_zero_hop_proof(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes['shipment'].raw['object']['fully_qualified_name'] = 'ops.daily_{YYYYMMDD}'
    result = run(assets, targets=['ops.daily_20261109', 'ops.daily_20261110'], mode='exact_trace')
    assert len(result['seeds']) == 2 and len({s['node_id'] for s in result['seeds']}) == 1
    assert all(p['exact_trace_status'] == 'unknown' for p in result['pair_results'])
    assert result['paths'] == []
    assert all('physical_endpoint_unbound' in p['diagnostic_codes'] for p in result['pair_results'])


def test_reverse_path_keeps_arrow_and_marks_swapped_endpoint_fields(tmp_path):
    assets = pipe_assets(tmp_path)
    result = run(assets, targets=['db.z'], to_target='db.a', mode='exact_trace', source_field='id', target_field='id')
    reverse = pair(result, 'db.a', 'db.z')
    assert reverse['direction_note'] == 'reverse_path_found' and reverse['field_bindings_swapped']
    assert reverse['exact_trace_status'] == 'found'
    assert result['paths'][0]['node_keys'][0] == 'db.a'


@pytest.mark.parametrize('overwrite', ['INSERT OVERWRITE db.mid SELECT id FROM db.other;', 'INSERT OVERWRITE db.mid VALUES (7);'])
def test_hidden_overwrite_barriers_remain_effective(tmp_path, overwrite):
    assets = pipe_assets(tmp_path, {'run.sql':
        'INSERT INTO db.tmp1 SELECT id FROM db.a; INSERT INTO db.mid SELECT id FROM db.tmp1;\n' + overwrite +
        '\nINSERT INTO db.tmp2 SELECT id FROM db.mid; INSERT INTO db.z SELECT id FROM db.tmp2;'},
        ['db.a', 'db.mid', 'db.other', 'db.z'])
    before = deepcopy(assets.pipeline_subgraphs)
    result = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace', max_hops=5,
                 source_field='id', target_field='id')
    assert pair(result, 'db.a', 'db.z')['exact_trace_status'] == 'not_found'
    assert assets.pipeline_subgraphs == before


def test_cross_version_path_retains_unknown_diagnostics(tmp_path):
    assets = pipe_assets(tmp_path, {
        'first.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a; INSERT INTO db.mid SELECT id FROM db.tmp1;',
        'second.sql': 'INSERT INTO db.tmp2 SELECT id FROM db.mid; INSERT INTO db.z SELECT id FROM db.tmp2;'}, ['db.a', 'db.mid', 'db.z'])
    result = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace', max_hops=5)
    assert pair(result, 'db.a', 'db.z')['exact_trace_status'] == 'unknown'
    detail = run(assets, **result['trace_queries']['diagnostics']['arguments'])
    assert any(row['code'] == 'unbound_cross_version_execution' for row in detail['trace_details'])


def test_co_script_statement_candidates_do_not_invent_cross_statement_reads(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    add_script(assets, 'INSERT INTO ops.daily_dispatch SELECT id FROM ops.shipment;\nSELECT id FROM ops.calendar;',
               ['shipment', 'calendar', 'daily_dispatch'])
    result = run(assets, targets=['shipment'], to_target='daily_dispatch')
    candidate = next(iter(result['relations'].values()))
    assert candidate['relation_kind'] == 'co_script' and candidate['from'] == 'shipment'
    assert candidate['to'] == 'daily_dispatch' and 'edge_id' not in candidate
    assert candidate['origin'][0]['statement_lines'] == [1, 1]
    assert candidate['read_queries'][0]['tool'] == 'read_file'
    assert all(row.get('from') != 'calendar' for row in result['relations'].values())
    assert pair(result, 'shipment', 'daily_dispatch')['exact_trace_status'] == 'unknown'


def test_bare_script_mounts_do_not_become_directed_paths(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    add_script(assets, '-- INSERT INTO ops.daily_dispatch SELECT * FROM ops.shipment;\nSELECT 1;', ['shipment', 'daily_dispatch'])
    result = run(assets, targets=['shipment'], to_target='daily_dispatch')
    assert result['paths'] == []
    assert next(iter(result['relations'].values()))['basis'] == 'cooccurrence'


def test_graph_pagination_has_endpoint_closure_no_loss_and_small_utf8_payloads(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    for i in range(18):
        nid = f'result_{i:02}'
        assets.nodes[nid] = DataObjectNode({'node_id': nid, 'object': {'type': 'table', 'name': f'结果_{i}'}, 'fields': []})
        eid = f'edge_{i:02}'
        assets.edges[eid] = ObjectRelationEdge({'edge_id': eid, 'kind': 'lineage', 'from_node_id': 'shipment', 'to_node_id': nid})
    query = {'targets': ['shipment'], 'max_hops': 1, 'max_output_chars': 4000}
    seen = []
    for _ in range(30):
        result = run(assets, **query)
        assert len(dumps(result)) <= 4000 and len(dumps(result).encode('utf-8')) < 50000
        assert result['metrics']['output_bytes'] == len(dumps(result).encode('utf-8'))
        for row in result['relations'].values():
            assert row['from'] in result['nodes'] and row['to'] in result['nodes']
        seen.extend(ref['id'] for ref in result['entry_refs'])
        if not result['page']['next_query']:
            assert not result['page']['has_more']
            break
        query = result['page']['next_query']['arguments']
    assert len(seen) == len(set(seen)) == 18


def test_step_details_keep_dependency_keys_and_proof_evidence_is_pageable(tmp_path):
    assets = pipe_assets(tmp_path)
    pid = next(iter(assets.pipeline_subgraphs))
    result = run(assets, targets=['db.a'], pipeline_id=pid, section='steps', limit=1)
    assert result['page']['next_query']
    step = result['pipeline_steps'][0]
    assert step['entry_ref'].startswith('local:') and 'node_id' not in step
    assert set(step['dependency_refs']) <= step['dependency_nodes'].keys()
    traced = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace', section='evidence', limit=1)
    assert traced['trace_details'] and traced['trace_details'][0]['pair_ref']
    assert traced['page']['total'] >= traced['page']['returned']


def test_zero_hops_and_state_budgets_do_not_claim_absence(tmp_path):
    assets = pipe_assets(tmp_path)
    zero = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace', max_hops=0)
    assert pair(zero, 'db.a', 'db.z')['exact_trace_status'] == 'unknown'
    assert zero['paths'] == [] and zero['partial']
    small = run(assets, targets=['db.a'], to_target='db.z', mode='exact_trace', max_states=1)
    assert pair(small, 'db.a', 'db.z')['exact_trace_status'] == 'unknown'


def test_source_changes_and_stale_fingerprints_are_rejected(asset_root):
    assets = load_knowledge_assets(asset_root)
    first = run(assets, targets=['shipment'])
    assets.nodes['shipment'].raw['title'] = 'changed'
    with pytest.raises(QueryError, match='Catalog changed'):
        run(assets, targets=['shipment'], expected_catalog_fingerprint=first['catalog_fingerprint'])
    assets.edges = {}
    path = add_script(assets, 'INSERT INTO ops.daily_dispatch SELECT id FROM ops.shipment;', ['shipment'])
    path.write_bytes(b'SELECT changed;')
    with pytest.raises(QueryError, match='hash changed'):
        run(assets, targets=['shipment'])


def test_field_filter_is_highlight_only_and_invalid_pattern_is_reported(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges['lineage-shipment'].raw['field_mappings'] = [{'from_field': 'id', 'to_field': 'id'}]
    matched = run(assets, targets=['shipment'], field_filter='ID')
    assert next(iter(matched['relations'].values()))['field_filter_match']
    unmatched = run(assets, targets=['shipment'], field_filter='unrelated')
    assert set(matched['relations']) == set(unmatched['relations'])
    invalid = run(assets, targets=['shipment'], field_filter='[')
    assert invalid['diagnostics'][0]['code'] == 'field_filter_literal_fallback'


def test_cycles_keep_signed_placements_and_seed_cycle_marker(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges['back'] = ObjectRelationEdge({'edge_id': 'back', 'kind': 'lineage',
                                              'from_node_id': 'daily_dispatch', 'to_node_id': 'shipment'})
    result = run(assets, targets=['shipment'])
    assert result['nodes']['shipment']['cycle']
    assert result['nodes']['daily_dispatch']['cycle']
    assert {row['hop'] for row in result['nodes']['daily_dispatch']['placements']} == {-1, 1}


def test_pipeline_steps_are_dependency_ordered_with_internal_edge_closure(tmp_path):
    assets = pipe_assets(tmp_path)
    pid = next(iter(assets.pipeline_subgraphs))
    result = run(assets, targets=['db.a'], pipeline_id=pid, section='steps', max_output_chars=48000)
    rows = result['pipeline_steps']
    positions = {row['entry_ref']: index for index, row in enumerate(rows)}
    for row in rows:
        assert row['dependency_order'] == 'topological'
        for edge in row['local_relations']:
            assert positions[edge['from']] < positions[edge['to']]
            assert {edge['from'], edge['to']} <= {row['entry_ref'], *row['dependency_nodes']}
    preview = run(assets, targets=['db.a'], include_pipeline_steps=True)
    assert preview['steps_queries'] and preview['pipeline_steps']


def test_short_and_qualified_date_aliases_collapse_to_one_physical_seed(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes['shipment'].raw['object']['fully_qualified_name'] = 'ops.daily_20261110'
    short = resolve_node_info(assets, 'daily_20261110')
    full = resolve_node_info(assets, 'ops.daily_20261110')
    assert short['physical_name'] == full['physical_name'] == 'ops.daily_20261110'
    result = run(assets, targets=['daily_20261110', 'ops.daily_20261110'])
    assert len(result['seeds']) == 1


def test_five_seeds_have_twenty_recoverable_direction_results_with_default_budget(asset_root):
    assets = load_knowledge_assets(asset_root)
    for i in range(2):
        nid = f'extra{i}'
        assets.nodes[nid] = DataObjectNode({'node_id': nid, 'object': {'name': nid, 'type': 'table'}, 'fields': []})
    args = {'targets': sorted(assets.nodes)}
    result = run(assets, **args)
    assert result['trace_counts']['pair_directions'] == 20
    assert result['page']['returned'] > 0
    collected = [row['pair_ref'] for row in result['pair_results']]
    continuation = result['pair_page']['next_query']
    while continuation:
        result = run(assets, **continuation['arguments'])
        assert len(dumps(result)) <= 12000
        assert len(dumps(result).encode('utf-8')) < 50000
        collected.extend(row['pair_ref'] for row in result['pair_results'])
        continuation = result['page']['next_query']
    assert len(collected) == len(set(collected)) == 20


def test_destination_alias_already_in_targets_stays_the_destination(asset_root):
    assets = load_knowledge_assets(asset_root)
    result = run(assets, targets=['shipment', 'calendar', 'daily_dispatch'], to_target='ops.shipment', max_output_chars=48000)
    seeds = {seed['input']: seed['seed_ref'] for seed in result['seeds']}
    assert result['trace_counts']['pair_directions'] == 4
    assert all(seeds['shipment'] in {row['from_seed_ref'], row['to_seed_ref']} for row in result['pair_results'])


def test_asset_mount_cooccurrence_never_claims_a_specific_source_version(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    add_script(assets, 'SELECT 1;', ['shipment', 'daily_dispatch'])
    result = run(assets, targets=['shipment'])
    association = next(iter(result['relations'].values()))
    assert association['version_binding'] == 'unbound' and association['source_version_ids'] == []
    assert 'version_id' not in association['origin'][0]
    scoped = run(assets, targets=['shipment'], source_version_id='src-v1')
    assert not scoped['relations']


def test_returned_continuations_pass_registered_schema(asset_root):
    from core.tools.contracts import validate_arguments
    from plugins.db_kb.asset_tools import READ_TOOL_SPECS
    assets = load_knowledge_assets(asset_root)
    output = run(assets, targets=['shipment', 'calendar', 'daily_dispatch'], limit=1)
    found = []
    def visit(value):
        if isinstance(value, dict):
            if value.get('tool') == 'db_kb_get_lineage_context' and 'arguments' in value:
                validate_arguments(READ_TOOL_SPECS[value['tool']], value['arguments'])
                found.append(value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(output)
    assert found


@pytest.mark.parametrize('field_mode', [False, True])
def test_same_version_parallel_boundary_occurrences_are_verified_individually(tmp_path, field_mode):
    code = ('INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
            'INSERT INTO db.z SELECT id FROM db.tmp1;\n'
            'INSERT INTO db.tmp2 SELECT id FROM db.a;\n'
            'INSERT INTO db.tmp3 SELECT x.id FROM db.tmp1 x JOIN db.tmp2 y ON x.id=y.id;\n'
            'INSERT INTO db.late SELECT id FROM db.tmp3;')
    assets = pipe_assets(tmp_path, {'run.sql': code}, ['db.a', 'db.z', 'db.late'], ['db.tmp1', 'db.tmp2', 'db.tmp3'])
    assets.edges = {}
    args = {'targets': ['db.a'], 'to_target': 'db.z', 'max_output_chars': 48000}
    if field_mode:
        args.update(mode='exact_trace', source_field='id', target_field='id')
    result = run(assets, **args)
    paths = [path for path in result['paths'] if path['node_keys'][0] == 'db.a']
    assert len(paths) == 2
    assert sorted(path['exact_trace_status'] for path in paths) == ['found', 'not_checked']
    found_path = next(path for path in paths if path['exact_trace_status'] == 'found')
    found_input = result['relations'][found_path['relation_ids'][0]]['origin'][0]
    assert found_input['source_offsets'][0] == 0
    unproved = next(path for path in paths if path['exact_trace_status'] != 'found')
    late_input = result['relations'][unproved['relation_ids'][0]]['origin'][0]
    assert late_input['source_offsets'][0] == code.index('INSERT INTO db.tmp2')
    assert found_input['local_id'] != late_input['local_id']
    assert pair(result, 'db.a', 'db.z')['exact_trace_status'] == 'found'


def test_zero_hops_with_only_co_script_evidence_is_unexpanded_not_absent(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges = {}
    add_script(assets, 'INSERT INTO ops.daily_dispatch SELECT id FROM ops.shipment;', ['shipment', 'daily_dispatch'])
    result = run(assets, targets=['shipment'], to_target='daily_dispatch', max_hops=0)
    assert result['status'] == 'partial' and not result['coverage']['complete']
    assert 'max_hops' in result['coverage']['reasons']
    assert all(p['logical_connectivity'] == p['exact_trace_status'] == 'unknown' for p in result['pair_results'])
    assert result['paths'] == [] and result['relations'] == {}
    isolated = run(assets, targets=['calendar'], max_hops=0)
    assert isolated['status'] == 'partial' and not isolated['coverage']['complete']
