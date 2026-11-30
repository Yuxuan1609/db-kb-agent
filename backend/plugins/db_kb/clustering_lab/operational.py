"""Evidence-led attachment and measured delivery diagnostics for macro trials.

These functions do not read manual D4 labels or prescribe business names. Exact
pipeline expansion is an ownership evidence query, not the clustering graph.
"""
from collections import defaultdict, deque
from copy import deepcopy

from ..pipeline_queries import _pipeline_paths
from ..shard_reads import merge_ranges
from ..sql_materials import plan_sql_read, plan_sql_versions
from ..processing_contracts import canonical_hash


def legacy_nearest_ties(assets, corpus, control):
    """Reproduce the old physical/family undirected distance, without choosing ID ties."""
    names={n.raw['object']['fully_qualified_name']:nid for nid,n in assets.nodes.items()
           if 'fully_qualified_name' in n.raw['object']}
    adjacency=defaultdict(set)
    for edge in corpus.get('compressed_lineage_edges',[]):
        a,b=names.get(edge['from_table']),names.get(edge['to_table'])
        if a and b: adjacency[a].add(b);adjacency[b].add(a)
    for f in corpus['script_families'].values():
        members={names[t] for t in f.get('read_tables',[])+f.get('written_tables',[]) if t in names}
        for n in members:adjacency[n].update(members-{n})
    distances=defaultdict(dict); core=set()
    for task in control['tasks']:
        seeds=set(task['core_node_ids'])-assets.pipeline_subgraphs.keys();core.update(seeds)
        if not seeds:continue
        seen={n:0 for n in seeds};queue=deque(sorted(seeds))
        while queue:
            n=queue.popleft()
            for child in sorted(adjacency[n]):
                if child not in seen:seen[child]=seen[n]+1;queue.append(child)
        for n,distance in seen.items():distances[n][task['shard_id']]=distance
    rows=[]
    for nid in sorted(set(names.values())-core):
        choices=distances[nid];minimum=min(choices.values()) if choices else None
        nearest=sorted(sid for sid,d in choices.items() if d==minimum)
        rows.append({'node_id':nid,'table':assets.nodes[nid].raw['object']['fully_qualified_name'],
            'minimum_distance':minimum,'equidistant_shards':nearest,'tie':len(nearest)>1,
            'old_owner':control['ownership']['nodes'][nid]})
    return rows


def attach_sources(assets, clusters, units, control):
    owners = {n: c['cluster_id'] for c in clusters for n in c['member_ids']}
    by_name = {n.raw['object']['fully_qualified_name']: nid for nid,n in assets.nodes.items()
               if 'fully_qualified_name' in n.raw['object']}
    by_unit = {u['unit_id']: u for u in units}
    votes = defaultdict(lambda: defaultdict(dict))
    unknown = defaultdict(list)

    def observe(source, target, version, steps, refs, status, kind):
        if source in owners or target not in owners or source == target:
            return
        row = {'target_node_id': target, 'source_version_id': version, 'step_ids': sorted(set(steps)),
               'evidence': refs, 'kind': kind, 'status': status}
        if status != 'found':
            unknown[source].append(row); return
        # One read occurrence cannot multiply its vote by the number of endpoints.
        key = (version, steps[0] if steps else canonical_hash(refs))
        votes[source][owners[target]][key] = row

    for eid, edge in sorted(assets.edges.items()):
        r = edge.raw
        if r['kind'] != 'lineage' or r.get('lineage_level','direct') != 'direct':
            continue
        for step in r.get('direct_step_refs', []):
            observe(r['from_node_id'], r['to_node_id'], step['source_version_id'],
                    [step['step_id']], step.get('evidence', []),
                    'unknown' if step.get('partial') else 'found', 'direct_step')
    for pid, graph in sorted(assets.pipeline_subgraphs.items()):
        # The pipeline itself is the consumer in fresh macro partitions. For
        # physical controls, use only output boundaries reached by actual paths.
        for boundary in graph['boundaries']:
            if boundary['direction'] != 'input':
                continue
            source, version = boundary['external_node_id'], boundary['source_version_id']
            if pid in owners:
                step = graph['records'][boundary['step_id']]
                gaps = {d.get('local_id') for d in graph['diagnostics'] if d['code'] in {'partial_step','read_after_drop'}}
                observe(source, pid, version, [step['local_id']], step.get('evidence', []),
                        'unknown' if step['local_id'] in gaps else 'found', 'pipeline_input_step')
        if not any(pid in c['member_ids'] for c in clusters):
            for source, version in sorted({(b['external_node_id'],b['source_version_id']) for b in graph['boundaries']
                                           if b['direction']=='input'}):
                for target, proof in _pipeline_paths(graph, source, version):
                    steps = [part['to_local_id'] for part in proof['path']
                             if graph['records'][part['to_local_id']]['kind']=='step']
                    observe(source,target,version,steps,proof['evidence'],proof['status'],'exact_pipeline_path')

    known = defaultdict(set)
    for cluster in clusters:
        for nid in cluster['member_ids']:
            known[cluster['cluster_id']].update(ref.get('unit_id') for ref in assets.nodes[nid].raw.get('evidence',[]))
    changes, rows = {}, []
    physical = {n for n in assets.nodes if n not in assets.pipeline_subgraphs}
    for nid in sorted(physical - owners.keys()):
        ranks, candidates = {}, []
        for sid, reads in sorted(votes[nid].items()):
            refs = [ref for proof in reads.values() for ref in proof['evidence']]
            by_version = defaultdict(list); columns = set()
            for ref in refs:
                unit = by_unit.get(ref.get('unit_id'), {})
                if unit.get('unit_id') not in known[sid]:
                    by_version[unit.get('source_version_id'),unit.get('unit_id')].append(ref.get('char_range',[0,unit.get('char_count',0)]))
                for field in unit.get('sql_structure',{}).get('observed_fields',[]):
                    if by_name.get(field['table']) == nid:
                        columns.add(field['column'])
            extra = sum(hi-lo for spans in by_version.values() for lo,hi in merge_ranges(spans))
            ranks[sid] = (-len(reads), -len(columns), extra, sid)
            candidates.append({'shard_id':sid,'read_occurrences':len(reads),'referenced_fields':len(columns),
                'additional_evidence_chars_estimate':extra,'proofs':list(reads.values())})
        owner = min(ranks, key=ranks.get) if ranks else None
        if owner:
            changes[nid] = owner
        rows.append({'node_id':nid,'table':assets.nodes[nid].raw['object']['fully_qualified_name'],
            'old_owner':control['ownership']['nodes'].get(nid),'proposed_owner':owner,
            'reason':'actual_read_occurrences_fields_cost_id' if owner else 'no_proven_consumer_keep_explicit_fallback',
            'candidates':candidates,'unknown_proofs':unknown[nid]})
    return changes, rows


def evidence_document_routes(result, projection, feature_set):
    """Remove P-only routing, keep exact content bridges and content similarity.

Missing consumption evidence stays unresolved; it is not renamed a correct
route merely because the previous consumer script had a shard owner.
"""
    from ..shard_clustering.signals import build_signals
    from ..shard_clustering.deterministic import route_documents
    from ..shard_clustering.anchor_relation_profile import resolve_parameters
    proj = deepcopy(projection)
    proj['rows'] = [r for r in proj['rows'] if r['channel'] != 'P']
    proj['business_profiles'] = [p for p in proj['business_profiles'] if p['channel'] != 'P']
    native = {n:o['object_id'] for o in feature_set['objects'] if o['kind']=='table'
              for n in o.get('native_ids',[o['native_id']])}
    docs = {o['object_id']:o['native_id'] for o in feature_set['objects'] if o['kind']=='document'}
    groups = [sorted({native[n] for n in c['member_ids']}) for c in result['clusters']]
    signals = build_signals(proj,resolve_parameters())
    routes = route_documents(signals,groups,resolve_parameters())
    updated = deepcopy(result)
    for cluster, selected in zip(updated['clusters'],routes,strict=True):
        cluster['document_ids'] = sorted(docs[d] for d in selected)
        cluster.pop('document_scores',None)
    return updated


def evidence_priority_routes(result, case, units):
    """Explicit file-consumer components override soft routes, not every document.

An unanchored file-processing component gets one deferred maintenance task.
Its work remains in total workload. Existing soft routes elsewhere are retained
as hypotheses, not promoted to verified consumption edges.
    """
    updated=deepcopy(result)
    core_owner={n:c['cluster_id'] for c in result['clusters'] for n in c['member_ids']}
    table_ids={t['table_name']:t['node_id'] for t in case['tables']}
    text_units=defaultdict(list); adjacent=defaultdict(set)
    for u in units:
        for tid in u.get('text_ids',[]): text_units[tid].append(u)
        consumers=set(u.get('required_consumer_text_ids',[]))
        providers=set(u.get('text_ids',[]))-set(u.get('unrestricted_text_ids',[]))
        for a in providers if consumers else []:
            for b in consumers:
                adjacent[a].add(b);adjacent[b].add(a)
    text_documents=defaultdict(set)
    doc_by_unit=defaultdict(set)
    for d in case['documents']:
        for uid in d['evidence_unit_ids']: doc_by_unit[uid].add(d['document_id'])
    for tid,rows in text_units.items():
        for u in rows: text_documents[tid].update(doc_by_unit[u['unit_id']])
    pending=set(adjacent); overrides={}; decisions=[]
    while pending:
        seed=min(pending); component=set(); stack=[seed]
        while stack:
            n=stack.pop()
            if n in component:continue
            component.add(n); stack.extend(sorted(adjacent[n]-component))
        pending-=component
        members=sorted(component)
        documents=set().union(*(text_documents[t] for t in members))
        anchors={core_owner[table_ids[name]] for tid in members for u in text_units[tid]
                 for name in u.get('target_tables',[]) if table_ids.get(name) in core_owner}
        paths=sorted({p for tid in members for u in text_units[tid] for p in u.get('rel_paths',[u['rel_path']])})
        if not anchors:
            from ..processing_contracts import stable_id
            sid=stable_id('shard',{'unanchored_file_consumer_component':members})
            overrides.update((t,sid) for t in members)
        for cluster in updated['clusters']:
            cluster['document_ids']=sorted((set(cluster.get('document_ids',[]))-documents)
                | (documents if cluster['cluster_id'] in anchors else set()))
            cluster.pop('document_scores',None)
        decisions.append({'text_ids':members,'document_ids':sorted(documents),'paths':paths,
            'proven_core_consumers':sorted(anchors),'status':'anchored' if anchors else 'unanchored_deferred',
            'owner_task':None if anchors else sid,'basis':'frozen_required_consumer_bindings',
            'notes':'Other soft routes remain hypotheses; no production lineage is asserted.'})
    return updated,overrides,decisions


def reading_ranges(planned, units):
    """Use the production SQL range and version planners unchanged."""
    by_unit={u['unit_id']:u for u in units}
    for task in planned['tasks']:
        reading={}
        for uid in task.get('primary_evidence_unit_ids',[]):
            u=by_unit[uid]; facts=u.get('sql_structure')
            if facts:
                init=bool(facts['writes']) and all(w.get('write_role')=='initialization' or
                    (w['op_type']=='CREATE_TABLE' and not w['query_block_ids']) for w in facts['writes'])
                read=plan_sql_read(u['text'],facts,purpose='structure' if init else 'transformation')
            else:
                read={'required_ranges':[[0,len(u['text'])]] if u['text'] else [],
                      'supports':'inspection_only','planned_chars':len(u['text'])}
            reading[uid]=read
        reading=plan_sql_versions(by_unit,reading,group_mode='write_target')
        task['required_evidence_ranges']={u:r['required_ranges'] for u,r in reading.items()}
        task['reading_plan']=reading
        task['planned_range_chars']=sum(hi-lo for r in reading.values() for lo,hi in r['required_ranges'])
        workload=task.setdefault('workload',{})
        workload['primary_whole_unit_chars']=workload.get('primary_chars',sum(by_unit[u]['char_count'] for u in reading))
        workload['primary_chars']=task['planned_range_chars']
        workload['whole_unit_fallback_count']=sum(bool(r.get('fallback')) for r in reading.values())
        if 'evidence_chars' in workload:
            workload['on_demand_chars']=workload['evidence_chars']-task['planned_range_chars']
    return planned


def delivery_metrics(planned, assets, units):
    """Separate macro cuts, physical cuts, work costs and per-version unions."""
    by_unit={u['unit_id']:u for u in units}; owners=planned['ownership']['nodes']
    per_task={}; all_ranges=defaultdict(list); full_ranges=defaultdict(list)
    for task in planned['tasks']:
        ranges=defaultdict(list)
        for uid, spans in task.get('required_evidence_ranges',{}).items():
            u=by_unit[uid]
            # Unit-local coordinates cannot be unioned with a different unit.
            # Exact duplicate units share an ID; parent/child ranges need offsets.
            offset=0
            if u.get('kind')=='sql_step':
                offset=u['sql_step']['source_offsets'][0]
            elif u.get('sql_steps') and u['sql_steps'][0].get('source_offsets'):
                step=u['sql_steps'][0]
                offset=step['source_offsets'][0]-step['offsets'][0]
            else:
                # Keep source/unit identity for documents without a source offset.
                # This prevents false union of different pages/sheets.
                offset=None
            key=(u['source_version_id'], None if offset is not None else uid)
            actual=[[lo+(offset or 0),hi+(offset or 0)] for lo,hi in spans]
            ranges[key].extend(actual);all_ranges[key].extend(actual)
            full_ranges[key].append([offset or 0,(offset or 0)+len(u['text'])])
        union=sum(hi-lo for rs in ranges.values() for lo,hi in merge_ranges(rs))
        per_task[task['shard_id']]={'physical_nodes':len(set(task['owned_node_ids'])-assets.pipeline_subgraphs.keys()),
            'pipeline_nodes':len(set(task['owned_node_ids']) & assets.pipeline_subgraphs.keys()),
            'physical_core_nodes':len(set(task['core_node_ids'])-assets.pipeline_subgraphs.keys()),
            'core_macro_nodes':len(task['core_node_ids']),'texts':len(task['owned_text_ids']),
            'planned_unit_range_chars':task['planned_range_chars'],'source_range_union_chars':union,
            'source_versions':len({k[0] for k in ranges}),'semantic_pipeline_steps':sum(
                c['cost']['explanation_step_count'] for c in task.get('pipeline_work',{}).values()),
            'structural_pipeline_steps':sum(c['cost']['structural_step_count'] for c in task.get('pipeline_work',{}).values())}
    union=sum(hi-lo for rs in all_ranges.values() for lo,hi in merge_ranges(rs))
    summed=sum(r['source_range_union_chars'] for r in per_task.values())
    cuts=[]
    for eid,e in assets.edges.items():
        r=e.raw
        if r['kind']=='lineage' and owners[r['from_node_id']]!=owners[r['to_node_id']]:
            cuts.append({'edge_id':eid,'from_node_id':r['from_node_id'],'to_node_id':r['to_node_id'],
                'level':r.get('lineage_level','direct'),'from_owner':owners[r['from_node_id']],
                'to_owner':owners[r['to_node_id']],'evidence':r.get('evidence',[])})
    return {'tasks':per_task,'total_tasks':len(per_task),'core_tasks':sum(bool(t['core_node_ids']) for t in planned['tasks']),
        'max_source_range_union_chars':max((r['source_range_union_chars'] for r in per_task.values()),default=0),
        'summed_source_range_chars':summed,'global_source_range_chars':union,'cross_task_duplicate_chars':summed-union,
        'macro_edge_count':len(assets.edges),'macro_cross_owner_edges':len(cuts),'cuts':cuts,
        'all_assets_unique_owned':all(len(planned['ownership'][k])==len(v) for k,v in
             [('nodes',assets.nodes),('edges',assets.edges),('texts',assets.texts)]),
        'legacy_D2_is_not_macro_D2':True}
