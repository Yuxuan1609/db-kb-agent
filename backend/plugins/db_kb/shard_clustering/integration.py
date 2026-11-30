"""Adapt prepared assets to the same projection used by offline experiments."""
from collections import defaultdict
from copy import deepcopy
import random
from pathlib import Path
import hashlib
import inspect

from ..processing_contracts import canonical_hash, stable_id
from ..clustering_lab.contracts import validate_result
from ..clustering_lab.features import build_feature_set, project_features, restore_result
from .registry import get_registered_strategies, get_strategy


MACRO_ALGORITHMS = {'macro_anchor_cost', 'macro_workload'}


def build_input(assets, corpus, units, *, script_texts=(), macro_targets=False):
    physical = {nid: n for nid, n in assets.nodes.items() if n.raw['object'].get('type') != 'temp_pipeline'}
    names = {n.raw['object']['fully_qualified_name']: nid for nid, n in physical.items()}
    if len(names) != len(physical):
        raise ValueError('Ambiguous table identities')
    family_ids = {key: stable_id('family', key) for key in corpus['script_families']}
    family_for_text = {tid: family_ids[t.raw['processing_family_key']] for tid, t in assets.texts.items()
                       if t.raw.get('processing_family_key') in family_ids}
    # Legacy frozen catalogs predate processing_family_key on TextAsset. Their
    # evidence manifest already contains the authoritative text-to-family map.
    family_for_text.update({entry['raw']['text_id']: family_ids[entry['family_key']] for entry in script_texts
                            if entry.get('family_key') in family_ids})
    document_units, node_units, family_units = defaultdict(list), defaultdict(list), defaultdict(list)
    clean_units = [{k: deepcopy(v) for k, v in u.items() if k != 'text'} for u in units]
    for unit in sorted(clean_units, key=lambda u: u['unit_id']):
        uid = unit['unit_id']
        if unit['kind'] == 'document':
            document_units[unit['source_version_id'], unit['locator'].get('sheet_name') or None].append(unit)
        else:
            for tid in unit.get('text_ids', [unit.get('text_id')]):
                if tid in family_for_text:
                    family_units[family_for_text[tid]].append(uid)
            for name in unit.get('target_tables', []):
                if name in names:
                    node_units[names[name]].append(uid)
    documents = []
    for (source, sheet), parts in sorted(document_units.items(), key=lambda item: str(item[0])):
        documents.append({'document_id': stable_id('document', [source, sheet]), 'source_version_id': source,
                          'sheet_name': sheet, 'rel_paths': sorted({p for u in parts for p in u.get('rel_paths', [u['rel_path']])}),
                          'evidence_unit_ids': [u['unit_id'] for u in parts], 'char_count': sum(u['char_count'] for u in parts)})
    families = [{'family_id': fid, 'family_key': key, 'metadata': deepcopy(corpus['script_families'][key]),
                 'evidence_unit_ids': sorted(set(family_units[fid]))} for key, fid in sorted(family_ids.items())]
    tables = [{'node_id': nid, 'table_name': name,
               'metadata': {k: deepcopy(assets.nodes[nid].raw[k]) for k in ('title', 'business_definition', 'fields', 'basis', 'evidence')
                            if k in assets.nodes[nid].raw},
               'sql_facts': deepcopy(corpus['tables'].get(name, {})), 'evidence_unit_ids': sorted(set(node_units[nid]))}
              for name, nid in sorted(names.items())]
    context = {'tables': tables, 'families': families, 'documents': documents, 'evidence_units': clean_units,
               'target_node_ids': sorted(names[name] for name in corpus['table_lifecycle']['core_produced']),
               'sql_view': {k: deepcopy(corpus[k]) for k in ('tables', 'script_families', 'table_lifecycle', 'compressed_lineage_edges')},
               'provenance': {'source_fingerprint': canonical_hash(sorted((u['unit_id'], u['text_sha256']) for u in clean_units))}}
    if assets.pipeline_subgraphs:
        from ..pipeline_planning import pipeline_features
        if macro_targets:
            context['graph_interface_version'] = 'macro-pipeline/2'
            context['pipeline_nodes'] = pipeline_features(assets)
            internal_steps = {sid for graph in assets.pipeline_subgraphs.values()
                              for sid, r in graph['records'].items() if r['kind'] == 'step'}
            direct_ranges = defaultdict(set)
            for unit in clean_units:
                for step in unit.get('sql_steps', []):
                    if step['step_id'] not in internal_steps and step.get('mutation'):
                        direct_ranges[step['target']].add((unit['source_version_id'], *step['source_offsets']))
            for table in context['tables']:
                spans = sorted(direct_ranges[table['table_name']])
                table['macro_cost'] = {'physical_table_count': 1, 'range_tokens': [list(r) for r in spans],
                                       'range_basis': 'non_pipeline_static_write_upper_bound'}
            table_names = {t['node_id']: t['table_name'] for t in context['tables']}
            for pipe in context['pipeline_nodes']:
                nid = pipe['node_id']
                table_names[nid] = '__pipeline__.' + nid
                refs = sorted({e['unit_id'] for r in assets.pipeline_subgraphs[nid]['records'].values()
                               for e in r.get('evidence', [])})
                context['tables'].append({'node_id': nid, 'table_name': table_names[nid],
                                          'metadata': {'object_kind': 'temp_pipeline', 'fields': []},
                                          'sql_facts': {'table_lifecycle': 'core_produced'}, 'evidence_unit_ids': refs})
                pipe['cost']['range_tokens'] = sorted(
                    [r['source_version_id'], *r['source_offsets']]
                    for r in assets.pipeline_subgraphs[nid]['records'].values()
                    if r['kind'] == 'step' and r.get('semantic_requirement') != 'structural')
                context['target_node_ids'].append(nid)
            context['target_node_ids'].sort()
            context['macro_graph'] = {
                'node_ids': sorted(assets.nodes),
                'edges': [deepcopy(edge.raw) for _, edge in sorted(assets.edges.items())],
                'partition_policy': 'recluster_physical_and_atomic_pipeline_targets',
            }
            context['sql_view']['compressed_lineage_edges'] = [
                {'from_table': table_names[e.raw['from_node_id']], 'to_table': table_names[e.raw['to_node_id']],
                 'via_compressed_tables': [], 'lineage_level': e.raw.get('lineage_level', 'direct')}
                for e in assets.edges.values() if e.raw['kind'] == 'lineage']
        else:
            context['graph_interface_version'] = 'macro-pipeline/1'
            context['pipeline_nodes'] = pipeline_features(assets)
            context['macro_graph'] = {
                'node_ids': sorted(assets.nodes),
                'edges': [deepcopy(edge.raw) for _, edge in sorted(assets.edges.items())],
                'partition_policy': 'fixed_physical_control_pipeline_owner_by_output_steps',
            }
    context['case_id'] = 'live_' + canonical_hash(context)
    return context


def _fixed_core_groups(control, assets, objects):
    """Resolve a material-scoped A/B control against the current physical inventory."""
    groups = control.get('core_groups') if isinstance(control, dict) else None
    if not isinstance(groups, dict) or not groups:
        raise ValueError('Fixed partition requires nonempty core_groups')
    owners = {}
    for cid, names in groups.items():
        if not isinstance(names, list) or not names:
            raise ValueError(f'Empty or invalid fixed core group: {cid}')
        for name in names:
            if name in owners:
                raise ValueError(f'Duplicate fixed core table: {name}')
            owners[name] = cid
    actual = set()
    resolved = defaultdict(list)
    for obj in objects:
        if obj['kind'] != 'table' or not obj['is_target']:
            continue
        names = {assets.nodes[nid].raw['object']['fully_qualified_name']
                 for nid in obj.get('target_native_ids', [obj['native_id']])}
        actual.update(names)
        memberships = {owners[n] for n in names if n in owners}
        if len(memberships) > 1:
            raise ValueError(f'Schema equivalence spans fixed core groups: {sorted(names)}')
        if memberships:
            resolved[memberships.pop()].append(obj['object_id'])
    retired = set(owners) - actual
    allowed_absences = control.get('permitted_absences', {})
    if (set(allowed_absences) - owners.keys() or not retired.issubset(allowed_absences)
            or actual - owners.keys()):
        raise ValueError(f'Fixed core inventory changed: added={sorted(actual - owners.keys())}, '
                         f'removed={sorted(owners.keys() - actual)}')
    if resolved.keys() != groups.keys():
        raise ValueError('A fixed core group lost all its members')
    for cid, members in resolved.items():
        if stable_id('cluster', sorted(members)) != cid and not retired.intersection(groups[cid]):
            raise ValueError(f'Fixed cluster identity differs after schema alignment: {cid}')
    return [sorted(resolved[cid]) for cid in sorted(resolved)]


def cluster_assets(assets, corpus, units, *, strategy=None, parameters=None, algorithm_id=None, algorithm_version=None,
                   script_texts=(), schema_alignment=None, algorithm=None, max_clusters=50, fixed_partition=None):
    """Build a complete production partition; experimental deferral is not publication."""
    from .capacity import limit_clusters
    descriptor = None
    if strategy is None:
        descriptor = get_strategy(algorithm)
        strategy = descriptor.strategy
    else:
        if algorithm is not None:
            descriptor = get_strategy(algorithm)
            if descriptor.strategy is not strategy:
                raise ValueError('Injected strategy does not match the selected algorithm')
        else:
            matches = [entry for entry in get_registered_strategies().values() if entry.strategy is strategy]
            descriptor = next((entry for entry in matches if entry.algorithm_id == algorithm_id),
                              matches[0] if matches else None)
    if descriptor is not None:
        if ((algorithm_id is not None and algorithm_id != descriptor.algorithm_id)
                or (algorithm_version is not None and algorithm_version != descriptor.algorithm_version)):
            raise ValueError('Strategy identity/version does not match its registry descriptor')
        raw_params = deepcopy(parameters)
        if descriptor.algorithm_id in MACRO_ALGORITHMS and isinstance(raw_params if raw_params is not None else {}, dict):
            raw_params = {'defer_unattached_ddl': False, **(raw_params or {})}
        parameters = descriptor.resolve_parameters(raw_params)
        algorithm_id, algorithm_version = descriptor.algorithm_id, descriptor.algorithm_version
    elif not algorithm_id or not algorithm_version:
        raise ValueError('Injected strategies require an explicit identity and version')
    if not isinstance(parameters if parameters is not None else {}, dict):
        raise ValueError('Clustering parameters must be a mapping')
    is_macro = algorithm_id in MACRO_ALGORITHMS
    context = build_input(assets, corpus, units, script_texts=script_texts, macro_targets=is_macro)
    feature_set = build_feature_set(context, {u['unit_id']: u['text'] for u in units}, schema_alignment=schema_alignment)
    projection = project_features(feature_set, ['S', 'D', 'T', 'P'])
    runtime = {'status': 'disabled', 'case_id': context['case_id'], 'projection_id': projection['projection_id']}
    if fixed_partition is not None:
        if descriptor is None or algorithm_id != 'anchor_relation_profile':
            raise ValueError('Fixed comparison requires the registered anchor_relation_profile strategy')
        runtime['fixed_core_groups'] = _fixed_core_groups(fixed_partition, assets, feature_set['objects'])
        if len(runtime['fixed_core_groups']) > max_clusters:
            raise ValueError('Capacity limit would alter the fixed core partition')
    result = strategy(deepcopy(projection), parameters=deepcopy(parameters or {}), rng=random.Random(0),
                      features=runtime)
    natural_count = len(result['clusters'])
    result = limit_clusters(result, projection, max_clusters)
    result = restore_result(result, feature_set, projection['channels'])
    text_owner_overrides, routing_decisions = None, None
    if is_macro:
        from ..clustering_lab.operational import evidence_priority_routes
        result, text_owner_overrides, routing_decisions = evidence_priority_routes(result, context, units)
    if result.get('unassigned_node_ids') or {
        nid for cluster in result['clusters'] for nid in cluster['member_ids']
    } != set(context['target_node_ids']):
        raise ValueError(
            'Production clustering requires complete core-table coverage; '
            'evaluate candidates with unassigned tables in the experiment pipeline first'
        )
    # Experimental strategies may include an empty deferral list even after all
    # targets have been assigned. Keep the production result schema strict.
    if result.get('unassigned_node_ids') == []:
        result.pop('unassigned_node_ids')
    validate_result(result, context)
    # Resolve declared documents/families to evidence for the execution adapter.
    docs = {d['document_id']: d for d in context['documents']}
    families = {f['family_id']: f for f in context['families']}
    for cluster in result['clusters']:
        cluster['routing_evidence_unit_ids'] = sorted({uid for did in cluster.get('document_ids', [])
                                                     for uid in docs[did]['evidence_unit_ids']})
        cluster['script_family_keys'] = [families[f]['family_key'] for f in cluster.get('family_ids', [])]
    try:
        strategy_fingerprint = hashlib.sha256(inspect.getsource(strategy).encode('utf-8')).hexdigest()
    except (OSError, TypeError):
        strategy_fingerprint = None
    manifest = {'algorithm_id': algorithm_id, 'algorithm_version': algorithm_version,
                'parameters': parameters or {}, 'projection_id': projection['projection_id'],
                'result_fingerprint': canonical_hash(result), 'embedding': 'disabled', 'llm_called': False,
                'natural_core_clusters': natural_count, 'max_core_clusters': max_clusters,
                'production_contract': 'complete_unique_ownership',
                'strategy': {'algorithm_id': algorithm_id, 'algorithm_version': algorithm_version,
                             'registered': descriptor is not None,
                             'source_fingerprint': strategy_fingerprint,
                             'allow_unassigned': descriptor.allow_unassigned if descriptor else False},
                'schema_alignment': feature_set['preprocessing'].get('schema_alignment')}
    if fixed_partition is not None:
        manifest['fixed_partition_fingerprint'] = canonical_hash(fixed_partition)
        present = {assets.nodes[n].raw['object']['fully_qualified_name'] for n in context['target_node_ids']}
        manifest['retired_control_tables'] = sorted(set(fixed_partition.get('permitted_absences', {})) - present)
    if descriptor is not None:
        manifest['implementation_fingerprints'] = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                                                   for name in ('signals.py', 'deterministic.py', 'integration.py', 'topology.py', 'capacity.py', 'registry.py', 'anchor_relation_profile.py', 'orthogonal.py', 'stages.py', 'macro_anchor.py')}
    if is_macro:
        manifest['routing_policy'] = 'explicit_consumers_before_soft_routes'
        manifest['text_owner_overrides'] = text_owner_overrides
        manifest['routing_decisions'] = routing_decisions
    return context, result, manifest


def apply_to_corpus(corpus, context, result, manifest):
    """Keep the corpus's existing public keys; replace memberships and routing."""
    updated = deepcopy(corpus)
    names = {t['node_id']: (t['node_id'] if t.get('metadata', {}).get('object_kind') == 'temp_pipeline' else t['table_name'])
             for t in context['tables']}
    families = {f['family_id']: f['family_key'] for f in context['families']}
    docs = {d['document_id']: d for d in context['documents']}
    routes, clusters, shards = defaultdict(list), [], []
    for cluster in result['clusters']:
        cid, members = cluster['cluster_id'], sorted(names[n] for n in cluster['member_ids'])
        family_keys = sorted(families[f] for f in cluster.get('family_ids', []))
        family_records = [corpus['script_families'][f] for f in family_keys]
        core_set = set(corpus['table_lifecycle']['core_produced'])
        associated = set(members) | {t for f in family_records for t in f['read_tables'] + f['written_tables'] if t not in core_set}
        lifecycle = corpus['table_lifecycle']
        diffs = [{'family_key': f, **corpus['script_families'][f]['version_digest']} for f in family_keys
                 if corpus['script_families'][f].get('version_digest', {}).get('logic_diff_hunks')]
        upstream = sorted({e['from_table'] for e in corpus['compressed_lineage_edges']
                           if e['to_table'] in members} - set(members))
        clusters.append({'cluster_id': cid, 'core_produced_tables': members, 'script_families': family_keys,
                         'domain_upstream_tables': sorted(associated & set(lifecycle.get('domain_specific_upstreams', []))),
                         'global_hub_upstreams': sorted(associated & set(lifecycle.get('global_super_hub_upstreams', []))),
                         'ephemeral_tmp_tables': sorted(associated & set(lifecycle.get('single_family_ephemeral_tmp', []))),
                         'shared_tmp_tables': sorted(associated & set(lifecycle.get('cross_family_shared_tmp', []))),
                         'internal_step_tables': sorted(associated & set(corpus.get('internal_step_tables', []))), 'family_logic_diffs': diffs,
                         'chinese_proxy_text': '', 'column_fingerprint': [], 'explicit_doc_mentions': [],
                         'clustering_rationale': cluster['rationale']})
        inputs = []
        for did in cluster.get('document_ids', []):
            for path in docs[did]['rel_paths']:
                key = (path, docs[did]['sheet_name'])
                score = cluster.get('document_scores', {}).get(did)
                routes[key].append({'cluster_id': cid, 'layer': 'deterministic_v1', 'score': score})
                inputs.append({'unit_id': did, 'rel_path': key[0], 'sheet_name': key[1], 'match_layer': 'deterministic_v1', 'score': score})
        shards.append({'shard_id': cid, 'owned_node_ids': members,
                       'owned_lineage_edges': [e for e in corpus['compressed_lineage_edges'] if e['to_table'] in members],
                       'readonly_upstream_refs': upstream, 'input_documents': inputs,
                       'folded_internal_and_tmp_tables': sorted(set(clusters[-1]['internal_step_tables'] + clusters[-1]['ephemeral_tmp_tables'] + clusters[-1]['shared_tmp_tables'])),
                       'family_logic_diffs': diffs})
    updated['table_clusters'], updated['subagent_shards'] = clusters, shards
    updated['document_routing'] = [{'unit_id': stable_id('document_route', [p, s]), 'rel_path': p, 'sheet_name': s,
                                    'title': s or Path(p).stem, 'format': Path(p).suffix.lstrip('.'), 'matched_clusters': matches}
                                   for (p, s), matches in sorted(routes.items(), key=lambda item: str(item[0]))]
    assigned = {did for c in result['clusters'] for did in c.get('document_ids', [])}
    updated['standalone_text_assets'] = [
        {'unit_id': did, 'document_id': did, 'rel_path': path, 'sheet_name': d['sheet_name'],
         'format': Path(path).suffix.lstrip('.'), 'title': d['sheet_name'] or Path(path).stem,
         'reason': 'unrouted_by_deterministic_strategy', 'source_version_id': d['source_version_id']}
        for did, d in docs.items() if did not in assigned for path in d['rel_paths']]
    updated['clustering'] = manifest
    return updated
