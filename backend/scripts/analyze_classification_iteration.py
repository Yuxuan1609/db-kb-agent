"""Measure frozen classification results and render an independently reviewable pack."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.clustering_lab import build_phase1_enrichment_bundle, load_case, load_phase2_config, rank_variants, render_ranking_markdown
from plugins.db_kb.clustering_lab.contracts import read_json, write_json, fingerprint, file_hash
from plugins.db_kb.clustering_lab.macro_case import physical_result
from plugins.db_kb.clustering_lab.operational import attach_sources, evidence_document_routes, evidence_priority_routes, reading_ranges, delivery_metrics, legacy_nearest_ties
from plugins.db_kb.processing_planner import build_processing_tasks
from plugins.db_kb.shard_clustering.integration import apply_to_corpus
from plugins.db_kb.processing_contracts import compute_plan_id, validate_processing_plan


def analyze(bundle, case_root, trials, output, alignment, reference):
    if output.exists(): raise FileExistsError(output)
    output.mkdir(parents=True)
    plan=read_json(bundle/'processing_plan.json'); corpus=read_json(bundle/'corpus_plan.json')
    assets=load_knowledge_assets(bundle/plan['candidate_catalog'])
    index=read_json(bundle/plan['evidence_manifest'])
    units=[{**u,'text':(bundle/plan['candidate_catalog']/u['text_path']).read_text('utf-8')} for u in index['units']]
    macro=read_json(trials/'macro_case.json'); physical=load_case(case_root)
    feature_set=read_json(trials/'features.json'); projection=read_json(trials/'projection.json')
    manifest=read_json(trials/'manifest.json')
    names={nid:n.raw['object'].get('fully_qualified_name',nid) for nid,n in assets.nodes.items()}
    context=deepcopy(macro)
    for t in context['tables']: t['table_name']=names[t['node_id']]
    docs={d['document_id']:d for d in context['documents']}
    reports={}; results={}; owner_reports={}; plans={}
    ties=legacy_nearest_ties(assets,corpus,plan)
    write_json(output/'legacy_nearest_ties.json',ties)
    configurations=[('control_19','control_19',False,False),('control_sources','control_19',True,False),
        ('control_routes','control_19',False,True),('macro_unweighted','macro_unweighted',True,True),
        ('macro_cost','macro_cost',True,True),('macro_basin','macro_basin',True,True),
        ('control_priority','control_19',True,'priority'),('macro_unweighted_priority','macro_unweighted',True,'priority'),
        ('macro_cost_priority','macro_cost',True,'priority'),('macro_workload_priority','macro_workload',True,'priority')]
    for name, parent, source_policy, routing in configurations:
        raw=read_json(trials/f'{parent}_result.json')['result']; result=deepcopy(raw)
        text_hints=None; routing_decisions=[]
        if routing=='priority':
            result,text_hints,routing_decisions=evidence_priority_routes(result,macro,units)
        elif routing: result=evidence_document_routes(result,projection,feature_set)
        results[name]=deepcopy(result)
        write_json(output/f'{name}_result.json',{'case_id':macro['case_id'],'result':result})
        for c in result['clusters']:
            c['routing_evidence_unit_ids']=sorted({u for d in c.get('document_ids',[]) for u in docs[d]['evidence_unit_ids']})
        adapted=apply_to_corpus(corpus,context,result,manifest)
        core={n for c in result['clusters'] for n in c['member_ids']}; task_ids={c['cluster_id'] for c in result['clusters']}
        if parent=='control_19':
            overrides={nid:sid for nid,sid in plan['ownership']['nodes'].items() if nid not in core and sid in task_ids}
        else: overrides={}
        selected, decisions=attach_sources(assets,result['clusters'],units,plan)
        if source_policy: overrides.update(selected)
        owner_reports[name]=decisions
        planned=build_processing_tasks(assets,adapted,units,clustering_result=result,step_worklists=True,
            macro_partition=True,noncore_owner_overrides=overrides,
            text_owner_overrides=plan['ownership']['texts'] if parent=='control_19' and not routing else text_hints,
            max_execution_shards=500)
        reading_ranges(planned,units)
        planned['node_owner_basis']={}
        for row in decisions:
            actual=planned['ownership']['nodes'][row['node_id']]
            candidates={c['shard_id'] for c in row['candidates']}
            planned['node_owner_basis'][row['node_id']]={'owner_shard_id':actual,
                'basis':'proven_consumer_attachment' if actual in candidates else 'unproven_maintenance_fallback',
                'business_consumption_verified':actual in candidates,
                'proven_candidate_shards':sorted(candidates),'unknown_proofs':row['unknown_proofs'],
                'table':row['table']}
        planned={**planned,'schema_version':'2.0','baseline_fingerprint':plan['baseline_fingerprint'],
                 'source_fingerprint':plan['source_fingerprint'],'candidate_catalog':str(bundle/plan['candidate_catalog']),
                 'evidence_manifest':str(bundle/plan['evidence_manifest'])}
        planned['plan_id']=compute_plan_id(planned);validate_processing_plan(planned,assets)
        write_json(output/f'{name}_plan.json',planned)
        metrics=delivery_metrics(planned,assets,units)
        metrics['hard_gate_core_shards_at_most_50']=metrics['core_tasks']<=50
        metrics['hard_gate_total_tasks_at_most_50']=metrics['total_tasks']<=50
        metrics['owner_policy']='evidence_read' if source_policy else 'frozen_control'
        metrics['routing_policy']='explicit_consumers_before_soft_routes' if routing=='priority' else 'content_without_P' if routing else 'frozen_control'
        metrics['routing_decisions']=routing_decisions
        metrics['noncore_owner_basis_counts']=dict(Counter(r['basis'] for r in planned['node_owner_basis'].values()))
        metrics['text_owner_changes']=[{'text_id':tid,'old_owner':sid,'new_owner':planned['ownership']['texts'][tid]}
            for tid,sid in plan['ownership']['texts'].items() if sid!=planned['ownership']['texts'][tid]]
        metrics['pipeline_owner_changes']=[{'pipeline_node_id':pid,'old_owner':plan['ownership']['nodes'][pid],
            'new_owner':planned['ownership']['nodes'][pid]} for pid in assets.pipeline_subgraphs
            if plan['ownership']['nodes'][pid]!=planned['ownership']['nodes'][pid]]
        for row in decisions:
            row['new_owner']=planned['ownership']['nodes'][row['node_id']]
            row['readonly_shards']=sorted(t['shard_id'] for t in planned['tasks'] if row['node_id'] in t['readonly_node_ids'])
        write_json(output/f'{name}_owner_decisions.json',decisions)
        reports[name]=metrics;plans[name]=planned
        print(name,'core/tasks',metrics['core_tasks'],metrics['total_tasks'],'max/total/duplicate',
              metrics['max_source_range_union_chars'],metrics['summed_source_range_chars'],metrics['cross_task_duplicate_chars'],flush=True)
    # Manual labels are first read here, after every candidate and owner/routing
    # decision is sealed. Evaluate both Macro-Pipeline D1-D4 (145 logical core targets
    # including 22 temp_pipeline nodes + measured reading range union chars) and
    # Physical legacy D1-D4 (123 physical logical core targets).
    facts=build_phase1_enrichment_bundle(case_root,schema_alignment=alignment,reference_csv_path=reference,output_dir=output/'facts')
    macro_facts=build_phase1_enrichment_bundle(case_root,case_data=macro,schema_alignment=alignment,reference_csv_path=reference,output_dir=output/'macro_facts')
    config=load_phase2_config()
    macro_scores=rank_variants(results,case=macro,phase1_bundle=macro_facts,config=config,operational_reports=reports)
    physical_results={name:physical_result(result,physical) for name,result in results.items()}
    scores=rank_variants(physical_results,case=physical,phase1_bundle=facts,config=config,source_partitions=results)
    write_json(output/'round3_macro_ranking_and_diagnostics.json',macro_scores)
    write_json(output/'round3_ranking_and_diagnostics.json',scores)
    write_json(output/'operational_metrics.json',reports)
    (output/'round3_macro_ranking_summary.md').write_text('# Macro-Pipeline D1-D4 (145 logical core targets: 123 physical + 22 temp_pipeline)\n\n'+render_ranking_markdown(macro_scores),encoding='utf-8')
    (output/'round3_ranking_summary.md').write_text('# Macro-Pipeline D1-D4 Ranking\n\n'+render_ranking_markdown(macro_scores)+'\n\n---\n\n# Physical Legacy D1-D4 (physical targets only)\n\n'+render_ranking_markdown(scores),encoding='utf-8')
    root=Path(__file__).resolve().parents[1]
    analysis_code={p.relative_to(root).as_posix():file_hash(p)
        for folder in ('plugins/db_kb','scripts','config/materials') for p in (root/folder).rglob('*')
        if p.is_file() and p.suffix in {'.py','.yaml','.json'}}
    artifacts={p.relative_to(output).as_posix():file_hash(p) for p in output.rglob('*.json')}
    manifest.update(analysis_version='macro-operational/3',phase2_eval_version=config['evaluation_config_version'],physical_fact_fingerprint=fingerprint(facts),
        macro_fact_fingerprint=fingerprint(macro_facts),
        evaluation_config_fingerprint=fingerprint(config),reference_sha256=facts.get('external_reference',{}).get('reference_csv_sha256'),
        analysis_implementation_fingerprints=analysis_code,artifact_sha256=artifacts,
        input_evidence_index_sha256=file_hash(bundle/plan['evidence_manifest']),
        input_plan_sha256=file_hash(bundle/'processing_plan.json'),
        operational_variants={n:{'result_fingerprint':fingerprint(read_json(output/f'{n}_result.json')['result']),
            'metrics_fingerprint':fingerprint(reports[n]),'plan_fingerprint':fingerprint(read_json(output/f'{n}_plan.json')),
            'owner_decisions_fingerprint':fingerprint(read_json(output/f'{n}_owner_decisions.json'))} for n,r in results.items()})
    write_json(output/'manifest.json',manifest)
    lines=['# Round 3 cluster breakdown','','Macro targets: 151 physical cores + 22 atomic pipelines (145 aligned logical macro core targets). 19 groups are historical control only.',
        'Both Macro-Pipeline D1–D4 (integrating 22 temp_pipeline nodes and source_range_union_chars) and Physical legacy D1–D4 are reported below. D4 was read only after sealing variants.',
        'All task costs include unresolved standalone documents; they are not removed from totals. No worker run or summary accuracy claim.','']
    for name, result in results.items():
        m=reports[name];lines.extend([f'## {name}','',f"Core/tasks: {m['core_tasks']}/{m['total_tasks']}; max/total/duplicate chars: {m['max_source_range_union_chars']}/{m['summed_source_range_chars']}/{m['cross_task_duplicate_chars']}; macro cuts: {m['macro_cross_owner_edges']}; core<=50: {m['hard_gate_core_shards_at_most_50']}",''])
        for dim,r in macro_scores['variant_reports'][name]['dimensions'].items():
            lines.append(f"- Macro {dim}: {r['score']}; {json.dumps(r.get('sub_metrics',{}),ensure_ascii=False)}")
        for dim,r in scores['variant_reports'][name]['dimensions'].items():
            lines.append(f"- Physical {dim}: {r['score']}; {json.dumps(r.get('sub_metrics',{}),ensure_ascii=False)}")
        lines.extend(['','| Cluster | Physical core names / pipeline IDs | Family count | Range union chars | Texts |','| --- | --- | ---: | ---: | ---: |'])
        for c in result['clusters']:
            cost=m['tasks'][c['cluster_id']]
            labels=[names[n] if n not in assets.pipeline_subgraphs else 'PIPE:'+n for n in c['member_ids']]
            lines.append(f"| {c['cluster_id']} | {', '.join(labels)} | {len(c.get('family_ids',[]))} | {cost['source_range_union_chars']} | {cost['texts']} |")
        lines.extend(['','### Macro cut pairs','','| From | To | Count |','| --- | --- | ---: |'])
        for (a,b),count in Counter((r['from_owner'],r['to_owner']) for r in m['cuts']).most_common():
            lines.append(f'| {a} | {b} | {count} |')
        lines.extend(['','### Source owner changes','','| Table | Old owner | New owner | Proven candidates |','| --- | --- | --- | --- |'])
        for r in owner_reports[name]:
            if r['old_owner']!=r['new_owner']:
                lines.append(f"| {r['table']} | {r['old_owner']} | {r['new_owner']} | {', '.join(c['shard_id']+':'+str(c['read_occurrences']) for c in r['candidates']) or 'unknown/fallback'} |")
        lines.extend(['','Unassigned macro targets: '+str(result.get('unassigned_node_ids',[])),''])
    (output/'round3_cluster_breakdown.md').write_text('\n'.join(lines),encoding='utf-8')
    return reports


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ['bundle','case','trials','output','schema-alignment','reference-csv']:p.add_argument('--'+flag,required=True,type=Path)
    a=p.parse_args();analyze(a.bundle.resolve(),a.case.resolve(),a.trials.resolve(),a.output.resolve(),read_json(a.schema_alignment),a.reference_csv.resolve())
