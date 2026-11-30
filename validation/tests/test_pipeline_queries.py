from copy import deepcopy
from types import SimpleNamespace

from plugins.db_kb.pipeline_graph import build_pipeline_graph, structural_fingerprint
from plugins.db_kb.pipeline_queries import trace_assets
from test_pipeline_graph import make_graph, branching_graph


def assets_for(source):
    built = build_pipeline_graph(*source)
    for graph in built['subgraphs'].values():
        for record in graph['records'].values():
            if record['kind'] == 'table_instance':
                record['fields'] = [{'field_id': 'id', 'name': 'id'}]
        for record in graph['records'].values():
            if record['kind'] == 'step':
                record['semantic'] = {'basis': 'direct', 'field_mappings': [
                    {'from_local_id': lid, 'from_field': 'id', 'to_local_id': record['write_local_id'],
                     'to_field': 'id', 'basis': 'direct'} for lid in record['read_local_ids']]}
        graph['structure_fingerprint'] = structural_fingerprint(graph)
    return SimpleNamespace(nodes={nid: SimpleNamespace(raw=raw) for nid, raw in built['nodes'].items()},
                           edges={eid: SimpleNamespace(raw=raw) for eid, raw in built['edges'].items()},
                           pipeline_subgraphs=built['subgraphs'])


def two_pipelines(scripts=None):
    if scripts is None:
        scripts = {'run.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                             'INSERT INTO db.mid SELECT id FROM db.tmp1;\n'
                             'INSERT INTO db.tmp2 SELECT id FROM db.mid;\n'
                             'INSERT INTO db.z SELECT id FROM db.tmp2;'}
    return assets_for(make_graph(scripts, ['db.a', 'db.mid', 'db.z'], ['db.tmp1', 'db.tmp2']))


def test_exact_trace_crosses_two_pipelines_with_explicit_step_mappings():
    assets = two_pipelines()
    assert len(assets.pipeline_subgraphs) == 2
    result = trace_assets(assets, 'db.a', 'db.z')
    assert result['status'] == 'found' and len(result['segments']) == 2
    result = trace_assets(assets, 'db.a', 'db.z', source_field='id', target_field='id')
    assert result['status'] == 'found' and len(result['segments']) == 2
    assert all(len(part['field_path']) == 2 for part in result['segments'])
    assert result['evidence']


def test_field_trace_does_not_replace_missing_mapping_with_macro_reachability():
    assets = two_pipelines()
    graph = next(iter(assets.pipeline_subgraphs.values()))
    step = next(r for r in graph['records'].values() if r['kind'] == 'step')
    step['semantic'] = {}
    assert trace_assets(assets, 'db.a', 'db.z')['status'] == 'found'
    result = trace_assets(assets, 'db.a', 'db.z', source_field='id', target_field='id')
    assert result['status'] == 'unknown'
    assert any(d['code'] == 'missing_internal_field_mapping' for d in result['diagnostics'])
    assert len(result['segments']) == 2


def test_cross_version_execution_is_a_candidate_without_schedule_binding():
    assets = two_pipelines({'first.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a; INSERT INTO db.mid SELECT id FROM db.tmp1;',
                            'second.sql': 'INSERT INTO db.tmp2 SELECT id FROM db.mid; INSERT INTO db.z SELECT id FROM db.tmp2;'})
    result = trace_assets(assets, 'db.a', 'db.z')
    assert result['status'] == 'unknown' and len(result['segments']) == 2
    assert any(d['code'] == 'unbound_cross_version_execution' for d in result['diagnostics'])
    version = result['segments'][0]['source_version_id']
    assert trace_assets(assets, 'db.a', 'db.z', source_version_id=version)['status'] == 'not_found'


def test_late_input_cannot_reach_early_output_even_in_field_mode():
    assets = assets_for(branching_graph())
    assert trace_assets(assets, 'db.b', 'db.early')['status'] == 'not_found'
    assert trace_assets(assets, 'db.b', 'db.early', source_field='id', target_field='id')['status'] == 'not_found'


def test_single_pipeline_constraint_is_not_ignored():
    assets = two_pipelines()
    pid = next(iter(assets.pipeline_subgraphs))
    assert trace_assets(assets, 'db.a', 'db.z', pipeline_node_id=pid)['status'] == 'not_found'


def test_same_version_cannot_read_a_physical_output_before_its_write():
    assets = two_pipelines({'run.sql': 'INSERT INTO db.tmp2 SELECT id FROM db.mid;\n'
                                      'INSERT INTO db.z SELECT id FROM db.tmp2;\n'
                                      'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                                      'INSERT INTO db.mid SELECT id FROM db.tmp1;'})
    assert trace_assets(assets, 'db.a', 'db.z')['status'] == 'not_found'
    assert trace_assets(assets, 'db.a', 'db.z', source_field='id', target_field='id')['status'] == 'not_found'


def test_direct_overwrite_between_pipelines_invalidates_the_old_physical_state():
    source = make_graph({'run.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                                   'INSERT INTO db.mid SELECT id FROM db.tmp1;\n'
                                   'INSERT OVERWRITE db.mid SELECT id FROM db.other;\n'
                                   'INSERT INTO db.tmp2 SELECT id FROM db.mid;\n'
                                   'INSERT INTO db.z SELECT id FROM db.tmp2;'},
                        ['db.a', 'db.mid', 'db.other', 'db.z'], ['db.tmp1', 'db.tmp2'])
    assets = assets_for(source)
    assert trace_assets(assets, 'db.a', 'db.z')['status'] == 'not_found'
    assert trace_assets(assets, 'db.other', 'db.z')['status'] == 'found'


def test_constant_overwrite_is_a_barrier_even_without_a_direct_edge():
    assets = two_pipelines({'run.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                                      'INSERT INTO db.mid SELECT id FROM db.tmp1;\n'
                                      'INSERT OVERWRITE db.mid VALUES (7);\n'
                                      'INSERT INTO db.tmp2 SELECT id FROM db.mid;\n'
                                      'INSERT INTO db.z SELECT id FROM db.tmp2;'})
    assert trace_assets(assets, 'db.a', 'db.z')['status'] == 'not_found'


def test_date_normalized_asset_does_not_join_distinct_physical_instances():
    source = make_graph({'run.sql': 'INSERT INTO db.tmp1 SELECT id FROM db.a;\n'
                                   'INSERT INTO db.mid20260101 SELECT id FROM db.tmp1;\n'
                                   'INSERT INTO db.tmp2 SELECT id FROM db.mid20260201;\n'
                                   'INSERT INTO db.z SELECT id FROM db.tmp2;'},
                        ['db.a', 'db.mid{YYYYMMDD}', 'db.z'], ['db.tmp1', 'db.tmp2'])
    assets = assets_for(source)
    assert len(assets.pipeline_subgraphs) == 2
    assert trace_assets(assets, 'db.a', 'db.z')['status'] == 'not_found'
    assert trace_assets(assets, 'db.a', 'db.z', source_field='id', target_field='id')['status'] == 'not_found'


def test_source_impact_separates_whole_pipeline_gaps_from_source_local_hits(tmp_path):
    from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge, SourceVersion
    source = make_graph({'first.sql': 'INSERT INTO db.tmp SELECT id FROM db.a; INSERT INTO db.early SELECT id FROM db.tmp;',
                         'second.sql': 'INSERT INTO db.late SELECT id FROM db.tmp;'},
                        ['db.a', 'db.early', 'db.late'], ['db.tmp'])
    prepared = assets_for(source)
    pid, graph = next(iter(prepared.pipeline_subgraphs.items()))
    versions = sorted({r['source_version_id'] for r in graph['records'].values()})
    source_a = next(r['source_version_id'] for r in graph['records'].values() if r.get('physical_name')=='db.a')
    marked = set()
    for record in graph['records'].values():
        if record['kind']=='step' and record['source_version_id'] not in marked:
            record['semantic'] = {}
            marked.add(record['source_version_id'])
    assets = KnowledgeAssets(tmp_path, {'kb_id':'test','domains':{}},
        {nid:DataObjectNode(n.raw) for nid,n in prepared.nodes.items()},
        {eid:ObjectRelationEdge(e.raw) for eid,e in prepared.edges.items()}, {},
        {version:SourceVersion({'source_version_id':version}) for version in versions}, {}, {}, {},
        {version:{('node',pid)} for version in versions}, pipeline_subgraphs=prepared.pipeline_subgraphs)
    impact = assets.source_impacts(source_a)['pipeline_impacts'][0]
    uncertainty = assets.uncertainty_index[pid]
    assert impact['gap_scope']=='entire_pipeline'
    assert impact['semantic_gap_count']==len(uncertainty['local_ids'])==2
    assert impact['structural_diagnostic_count']==1
    assert impact['internal_gap_count']==uncertainty['internal_gap_count']==3
    assert impact['source_matched_gap_counts']=={'semantic':1,'structural':0}
    assert all(graph['records'][lid]['source_version_id']==source_a for lid in impact['local_ids'])

