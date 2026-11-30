from copy import deepcopy
from types import SimpleNamespace

import pytest

from plugins.db_kb.clustering_lab.operational import attach_sources, delivery_metrics
from plugins.db_kb.shard_clustering.macro_anchor import cost_stages, resolve_parameters
from plugins.db_kb.pipeline_graph import build_pipeline_graph
from plugins.db_kb.pipeline_planning import assign_pipelines
from test_pipeline_graph import branching_graph


def assets_from_graph(result):
    return SimpleNamespace(nodes={k:SimpleNamespace(raw=v) for k,v in result['nodes'].items()},
        edges={k:SimpleNamespace(raw=v) for k,v in result['edges'].items()},
        pipeline_subgraphs=result['subgraphs'],texts={})


def test_owner_query_cannot_invent_input_cross_output_edges():
    raw=branching_graph(); assets=assets_from_graph(build_pipeline_graph(*raw))
    clusters=[{'cluster_id':'early','member_ids':['db.early']},{'cluster_id':'late','member_ids':['db.late']}]
    control={'ownership':{'nodes':{'db.a':'early','db.b':'early'}}}
    selected,rows=attach_sources(assets,clusters,raw[3]['units'],control)
    assert selected['db.b']=='late'
    row=next(r for r in rows if r['node_id']=='db.b')
    assert [c['shard_id'] for c in row['candidates']]==['late']
    assert row['candidates'][0]['proofs'][0]['evidence']


def test_macro_input_owner_is_atomic_pipeline_task_and_order_invariant():
    raw=branching_graph(); assets=assets_from_graph(build_pipeline_graph(*raw)); pid=next(iter(assets.pipeline_subgraphs))
    clusters=[{'cluster_id':'early','member_ids':['db.early']},{'cluster_id':'late','member_ids':['db.late']},
              {'cluster_id':'pipe','member_ids':[pid]}]
    control={'ownership':{'nodes':{}}}
    first=attach_sources(assets,clusters,raw[3]['units'],control)
    second=attach_sources(assets,list(reversed(clusters)),list(reversed(raw[3]['units'])),control)
    assert first==second and first[0]['db.b']=='pipe'
    assert all(c['shard_id']=='pipe' for r in first[1] for c in r['candidates'])


def test_unknown_step_does_not_become_proven_owner_vote():
    raw=branching_graph(); assets=assets_from_graph(build_pipeline_graph(*raw));pid=next(iter(assets.pipeline_subgraphs))
    graph=assets.pipeline_subgraphs[pid]
    graph['diagnostics'].extend({'code':'partial_step','local_id':b['step_id']} for b in graph['boundaries'] if b['direction']=='input')
    selected,rows=attach_sources(assets,[{'cluster_id':'pipe','member_ids':[pid]}],raw[3]['units'],{'ownership':{'nodes':{}}})
    assert not selected and any(r['unknown_proofs'] for r in rows)


def test_pipeline_owner_preserved_when_outputs_vote_elsewhere():
    raw=branching_graph();assets=assets_from_graph(build_pipeline_graph(*raw));pid=next(iter(assets.pipeline_subgraphs))
    tasks=[{'shard_id':s,'core_node_ids':members,'owned_node_ids':members.copy()} for s,members in
        [('work',[pid]),('outputs',['db.early','db.late']),('inputs',['db.a','db.b'])]]
    owners={'nodes':{n:t['shard_id'] for t in tasks for n in t['owned_node_ids']}}
    decisions=assign_pipelines(assets,tasks,owners,{u['unit_id']:u for u in raw[3]['units']},{},preserve_partition=True)
    assert owners['nodes'][pid]=='work' and decisions[0]['policy']=='explicit_macro_partition'
    assert tasks[0]['owned_node_ids'].count(pid)==1


def test_cost_cut_preserves_cycles_parallel_outputs_and_atomic_nodes():
    p=resolve_parameters({'macro_char_comfort':100,'max_cut_edge_fraction':.5})
    forward={'a':{'b'},'b':{'c'},'c':{'d'},'d':{'e'}}
    groups,why=cost_stages(list('abcde'),forward,{n:60 for n in 'abcde'},[],p)
    assert len(groups)==2 and why
    assert sorted(n for g in groups for n in g)==list('abcde')
    parallel={'a':set('bcde')}
    assert len(cost_stages(list('abcde'),parallel,{n:100 for n in 'abcde'},[],p)[0])==1
    cyclic={'a':{'b'},'b':{'c'},'c':{'a'}}
    assert len(cost_stages(list('abc'),cyclic,{n:100 for n in 'abc'},[],p)[0])==1
    # A huge pipeline cannot be divided merely to meet a character threshold.
    assert cost_stages(['pipe'],{}, {'pipe':1000000},[],p)==([['pipe']],[])


def test_parent_child_ranges_and_source_versions_are_not_double_counted():
    assets=SimpleNamespace(nodes={},edges={},texts={},pipeline_subgraphs={})
    units=[{'unit_id':'whole','source_version_id':'v','text':'x'*100,'sql_steps':[{'source_offsets':[10,110],'offsets':[0,100]}]},
           {'unit_id':'child','source_version_id':'v','text':'x'*30,'kind':'sql_step','sql_step':{'source_offsets':[20,50]}},
           {'unit_id':'other_version','source_version_id':'v2','text':'x'*30,'kind':'sql_step','sql_step':{'source_offsets':[20,50]}}]
    task={'shard_id':'a','owned_node_ids':[],'core_node_ids':[],'owned_text_ids':[],
          'planned_range_chars':90,'required_evidence_ranges':{'whole':[[10,40]],'child':[[0,30]],'other_version':[[0,30]]}}
    result=delivery_metrics({'tasks':[task],'ownership':{'nodes':{},'edges':{},'texts':{}}},assets,units)
    assert result['summed_source_range_chars']==60
    assert result['cross_task_duplicate_chars']==0


def test_macro_strategy_rejects_legacy_and_fixed_partition_inputs():
    from plugins.db_kb.shard_clustering.macro_anchor import macro_anchor_strategy
    with pytest.raises(ValueError,match='macro graph'):
        macro_anchor_strategy({'rows':[]})
    projection={'rows':[{'channel':'S','object_id':'pipe','value':{'node_kind':'temp_pipeline','work_cost':{}}}]}
    with pytest.raises(ValueError,match='recluster'):
        macro_anchor_strategy(projection,features={'fixed_core_groups':[['pipe']]})


def _metric_view(count=6):
    names=[f't{i}' for i in range(count)]
    profiles={a:{'written_by_family_ids':['family'],'external_reader_family_ids':[],
        'core_downstream_node_ids':[],'core_upstream_node_ids':[],
        'represented_upstream_node_ids':[f'input{i}'],'role_tier':'primary_outcome_anchor',
        'transformation_logical_unit_ids':[f'op{i}'],'is_outcome_anchor_candidate':True,
        'is_core_target':True,'field_count':1,'doc_mention_count':1,'canonical_name':a} for i,a in enumerate(names)}
    operations={f'op{i}':{'family_ids':['family'],'source_version_id':'file','op_types':['INSERT'],
        'canonical_read_tables':[f'input{i}'],'unit_type':'table_transformation','write_node_ids':[a]} for i,a in enumerate(names)}
    return {'profiles_by_lid':profiles,'all_core_lids':names,'owners_by_lid':{a:['one'] for a in names},
        'lu_by_id':operations,'directed_lineage_edges':[],'intra_file_step_edges':[],
        'shards':[{'shard_id':'one','active_core_member_ids':names,'routed_logical_unit_ids':list(operations)}]}


def test_one_file_does_not_make_independent_outputs_graph_connected():
    from plugins.db_kb.clustering_lab.evaluators.d1_dataflow import D1DataflowClarityEvaluator
    report=D1DataflowClarityEvaluator().evaluate(_metric_view(),{}, {})
    row=report['per_shard_diagnostics'][0]
    assert row['non_hub_component_count']==6
    assert row['non_hub_connectedness']==pytest.approx(1/6,abs=.0001)
    assert row['parallel_batch_work_convenience'] and report['score']<1


def test_three_task_cycle_is_detected_with_closed_witness():
    from plugins.db_kb.clustering_lab.evaluators.d2_boundary import D2BoundaryInterfaceEvaluator
    v=_metric_view(3);v['shards']=[{'shard_id':a,'active_core_member_ids':[a],'routed_logical_unit_ids':[f'op{i}']}
        for i,a in enumerate(v['all_core_lids'])];v['owners_by_lid']={a:[a] for a in v['all_core_lids']}
    for a,b in [('t0','t1'),('t1','t2'),('t2','t0')]:
        v['profiles_by_lid'][a]['core_downstream_node_ids']=[b]
        v['profiles_by_lid'][b]['core_upstream_node_ids']=[a]
        v['directed_lineage_edges'].append({'from_logical_node_id':a,'to_logical_node_id':b,'is_core_to_core':True})
    r=D2BoundaryInterfaceEvaluator().evaluate(v,{}, {})
    assert r['sub_metrics']['quotient_dag_acyclicity']==0
    assert r['sub_metrics']['quotient_cycle_edges']==3
    assert r['quotient_cycle_witnesses']==[['t0','t1','t2','t0']]
