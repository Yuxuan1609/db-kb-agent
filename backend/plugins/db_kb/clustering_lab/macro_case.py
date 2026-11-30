"""Freeze the macro graph as the algorithm input, keeping a physical control view.

Pipeline internals are deliberately absent from the algorithm projection. They
remain available to the separate evidence/ownership audit, never as extra targets.
"""
from copy import deepcopy
from collections import defaultdict

from ..pipeline_planning import pipeline_features
from .contracts import seal_case


def with_macro_graph(case, assets, plan):
    result = deepcopy(case)
    result.pop('case_id', None)
    result['physical_case_id'] = case['case_id']
    result['graph_interface_version'] = 'macro-pipeline/2'
    result['pipeline_nodes'] = pipeline_features(assets)
    internal_steps={sid for graph in assets.pipeline_subgraphs.values() for sid,r in graph['records'].items() if r['kind']=='step'}
    direct_ranges=defaultdict(set)
    for unit in case['evidence_units']:
        for step in unit.get('sql_steps',[]):
            if step['step_id'] not in internal_steps and step.get('mutation'):
                # Static write ranges are an upper bound, never an assertion that
                # literal initialization bodies must be fully read.
                direct_ranges[step['target']].add((unit['source_version_id'],*step['source_offsets']))
    for table in result['tables']:
        spans=sorted(direct_ranges[table['table_name']])
        table['macro_cost']={'physical_table_count':1,'range_tokens':[list(r) for r in spans],
            'range_basis':'non_pipeline_static_write_upper_bound'}
    names = {t['node_id']: t['table_name'] for t in result['tables']}
    for pipe in result['pipeline_nodes']:
        nid = pipe['node_id']
        names[nid] = '__pipeline__.' + nid
        refs = sorted({e['unit_id'] for r in assets.pipeline_subgraphs[nid]['records'].values()
                       for e in r.get('evidence', [])})
        result['tables'].append({'node_id': nid, 'table_name': names[nid],
            'metadata': {'object_kind': 'temp_pipeline', 'fields': []},
            'sql_facts': {'table_lifecycle': 'core_produced'}, 'evidence_unit_ids': refs})
        pipe['cost']['range_tokens']=sorted([r['source_version_id'],*r['source_offsets']]
            for r in assets.pipeline_subgraphs[nid]['records'].values()
            if r['kind']=='step' and r.get('semantic_requirement')!='structural')
        result['target_node_ids'].append(nid)
    result['target_node_ids'].sort()
    result['macro_graph'] = {'node_ids': sorted(assets.nodes),
        'edges': [deepcopy(e.raw) for _, e in sorted(assets.edges.items())],
        'partition_policy': 'recluster_physical_and_atomic_pipeline_targets'}
    # No compressed endpoint edge can leak back through schema alignment.
    result['sql_view']['compressed_lineage_edges'] = [
        {'from_table': names[e.raw['from_node_id']], 'to_table': names[e.raw['to_node_id']],
         'via_compressed_tables': [], 'lineage_level': e.raw.get('lineage_level', 'direct')}
        for e in assets.edges.values() if e.raw['kind'] == 'lineage']
    by_id = {c['cluster_id']: c for c in result['baseline']['clusters']}
    for pipe in result['pipeline_nodes']:
        owner = plan['ownership']['nodes'][pipe['node_id']]
        by_id.setdefault(owner, {'cluster_id': owner, 'member_ids': [], 'family_ids': [],
                                'document_ids': [], 'rationale': 'Frozen pipeline owner control.'})
        by_id[owner]['member_ids'].append(pipe['node_id'])
    result['baseline']['clusters'] = sorted(by_id.values(), key=lambda c: c['cluster_id'])
    for cluster in result['baseline']['clusters']:
        cluster['member_ids'].sort()
    return seal_case(result)


def physical_result(result, physical_case):
    """Explicit legacy metric view; never call this the macro D1-D4 score."""
    physical = set(physical_case['target_node_ids'])
    cleaned = deepcopy(result)
    cleaned['clusters'] = [{**c, 'member_ids': sorted(set(c['member_ids']) & physical)}
                           for c in result['clusters'] if set(c['member_ids']) & physical]
    cleaned['unassigned_node_ids'] = sorted(physical - {n for c in cleaned['clusters'] for n in c['member_ids']})
    cleaned['decisions'], cleaned['domain_candidates'] = [], []
    return cleaned
