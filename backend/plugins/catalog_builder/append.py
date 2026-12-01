"""Batch-scoped maintenance of a published Catalog, orchestrated by the host."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import hashlib
import tempfile
import uuid

from plugins.db_kb.asset_loader import load_knowledge_assets, resolve_catalog_manifest, source_snapshot_paths
from plugins.db_kb.asset_mutations import asset_content_fingerprint, clone_assets, recover_catalog_transaction, StaleCatalogError
from plugins.db_kb.clustering_lab.contracts import read_json, separate, write_json
from plugins.db_kb.logical_assets import resolve_node, resolve_node_info, resolve_field, rewrite_references, unique_rows
from plugins.db_kb.processing import prepare_asset_processing, _yaml
from plugins.db_kb.processing_contracts import canonical_hash, catalog_fingerprint
from plugins.db_kb.shard_clustering.registry import DEFAULT_ALGORITHM_ID
from plugins.db_kb.shard_task_pack import make_pack


def _existing_sources(target):
    """Read only snapshot metadata on the unchanged-input fast path."""
    from plugins.db_kb.asset_loader import _yaml as read_yaml
    by_hash = {}
    paths = defaultdict(set)
    for path in source_snapshot_paths(target):
        snapshot = read_yaml(path)
        for version in snapshot.get('versions', []):
            digest = version.get('sha256')
            if digest:
                by_hash.setdefault(digest, set()).add(version['source_version_id'])
        for item in snapshot.get('items', []):
            paths[item['source_version_id']].update(o.get('path') for o in item.get('occurrences', []))
    return by_hash, paths


def _select_files(source, folder, target):
    known, occurrences = _existing_sources(target)
    new, copies, unchanged = {}, {}, []
    paths = [source] if source.is_file() else sorted(source.rglob('*'))
    for path in paths:
        rel = path.name if source.is_file() else path.relative_to(source).as_posix()
        if not path.is_file() or any(p.startswith(('.', '~$')) for p in Path(rel).parts) or path.suffix.lower() == '.bak':
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(source):
            raise ValueError(f'Expected an original inside the material batch: {rel}')
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        matches = known.get(digest, set())
        if len(matches) > 1:
            raise ValueError(f'Multiple source identities for {rel}: {sorted(matches)}')
        if matches:
            sid, = matches
            if rel in occurrences[sid]:
                unchanged.append(rel)
            else:
                copies.setdefault(sid, []).append(rel)
        else:
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            new[rel] = digest
    if not (new or copies or unchanged):
        raise ValueError('Append input has no eligible files')
    return new, copies, unchanged


def _target(args):
    from plugins.db_kb.engine import get_kb_workspace
    ws = get_kb_workspace()
    target = Path(args.get('catalog_root') or ws.catalog_root).expanduser().resolve()
    if target.name and target.with_name(f'.{target.name}.transaction.json').is_file():
        recover_catalog_transaction(target)
    if not resolve_catalog_manifest(target):
        raise ValueError(f'Append requires a published Catalog: {target}')
    return target


def _related_seed(base, requested, root):
    # Only physical identities/registered field slots are needed to authorize document links.
    nodes = {}
    for value in requested:
        nid = resolve_node(base, value)
        raw = base.nodes[nid].raw
        if nid in base.pipeline_subgraphs:
            raise ValueError('Use a physical table as a related document target')
        nodes[nid] = {'node_id': nid, 'object': deepcopy(raw['object']), 'title': raw.get('title', nid),
                      'domain_ids': [], 'fields': [{k: f[k] for k in ('field_id', 'name', 'data_type') if k in f}
                                                   for f in raw.get('fields', [])]}
        nodes[nid]['object'].setdefault('fully_qualified_name', '.'.join(filter(None, (
            raw['object'].get('schema'), raw['object'].get('name')))))
    _yaml(root / 'catalog.yaml', {'format_version': '0.2', 'catalog_id': 'append_scope', 'domains': {}})
    _yaml(root / 'graph/nodes.yaml', {'nodes': list(nodes.values())})
    _yaml(root / 'graph/edges.yaml', {'edges': []})


def prepare(args):
    from core.config_loader import get_paths
    from .service import _guidance, _check
    from .settings import preparation_profile, execution_profile
    execution = execution_profile(args)
    given = Path(args['source_dir']).expanduser()
    import stat
    if given.is_symlink() or (hasattr(stat, "IO_REPARSE_TAG_MOUNT_POINT") and
                              getattr(given.lstat(), "st_reparse_tag", None) == stat.IO_REPARSE_TAG_MOUNT_POINT):
        raise ValueError('Append requires original material files')
    source = given.resolve(strict=True)
    target = _target(args)
    from plugins.db_kb.asset_loader import _yaml as read_yaml
    metadata = read_yaml(resolve_catalog_manifest(target))
    cid = metadata.get('catalog_id') or metadata['kb_id']
    if args.get('catalog_id', cid) != cid:
        raise ValueError('Catalog identity does not match append target')
    unsupported = set(args) & {'catalog_title', 'clustering_algorithm', 'clustering_parameters', 'dispatch_rounds', 'batch_size'}
    if unsupported:
        raise ValueError(f'Create-only options in append: {sorted(unsupported)}')
    separate(source, target)
    root = separate(args.get('workspace_dir') or get_paths()['data_dir'] / 'catalog_workspaces' / uuid.uuid4().hex,
                    source, target)
    root.mkdir(parents=True, exist_ok=False)
    new, copies, unchanged = _select_files(source, root / 'materials', target)
    from .service import report_materials
    from plugins.db_kb.material_sources import material_format
    from plugins.db_kb.processing_evidence import _document_units
    skipped = {}
    for name in list(new):
        staged = root / 'materials' / name
        ext = material_format(staged)
        if ext in {'.docx', '.pdf'}:
            units, diagnostics = _document_units(staged, ext)
            if units:
                continue
            codes = sorted({d['code'] for d in diagnostics})
        elif staged.suffix.lower() == '.doc':
            codes = ['legacy_word_requires_conversion']
        else:
            continue
        skipped[name] = {'status': 'no_units', 'reason': 'document_unreadable', 'diagnostic_codes': codes}
        # Only remove our staged copy. Leaving it in the published snapshot
        # would cause a retry with a repaired reader to report "already registered".
        staged.unlink()
        del new[name]
    if skipped and not new and not copies:
        return {'workspace_dir': str(root), 'status': 'no_readable_changes',
                **report_materials(root, None, skipped), 'unchanged': unchanged}
    batch = {'new_files': new, 'new_occurrences': copies, 'unchanged': unchanged}
    base = load_knowledge_assets(target) if new or copies else None
    info = {'schema': 'catalog-builder-append/1', 'workspace_dir': str(root), 'mode': 'append',
            'source_dir': str(source), 'catalog_root': str(target), 'catalog_id': cid, 'batch': batch,
            'baseline': asset_content_fingerprint(base) if base is not None else None,
            'prompt_files': {}, 'plan_id': None,
            **({'skipped_documents': skipped} if skipped else {}),
            **({'execution_profile': execution} if execution else {})}
    local_task = {}
    if new:
        seed = None
        if args.get('related_node_ids'):
            seed = root / 'related'
            _related_seed(base, args['related_node_ids'], seed)
        profile = preparation_profile(args['preparation_profile']) if args.get('preparation_profile') else {}
        opts = deepcopy(profile.get('preparation_options', {}))
        policy = opts.get('material_policy')
        if policy:
            policy['metadata_only'] = {p: h for p, h in policy['metadata_only'].items() if p in new}
            policy['required_consumers'] = {p: [c for c in consumers if c in new]
                                            for p, consumers in policy.get('required_consumers', {}).items() if p in new}
        if 'business_annotations' in opts:
            opts['business_annotations'] = [row for row in opts['business_annotations']
                                            if row.get('originals') and all(new.get(p) == h for p, h in row['originals'].items())]
        prepare_asset_processing(root / 'materials', root / 'prepare', candidate_catalog=seed,
                                 catalog_id='append_scope', clustering_algorithm=DEFAULT_ALGORITHM_ID,
                                 clustering_parameters={}, max_execution_shards=args.get('max_local_tasks', 1),
                                 document_bindings={}, **opts)
        _check()
        pack = root / 'dispatch'
        make_pack(root / 'prepare', pack, scope='all', execution_profile=execution, append=True)
        manifest = read_json(pack / 'manifest.json')
        info['plan_id'] = manifest['plan_id']
        index = read_json(root / 'prepare/candidate_catalog/sources/processing/index.json')
        info['material_status'] = {p: row['status'] for p, row in index['material_inventory'].items()}
        failed = {p: status for p, status in info['material_status'].items() if status not in ('extracted', 'reference')}
        if failed or set(new) != set(info['material_status']):
            raise ValueError(f'Incomplete material extraction; inspect the batch inventory: {failed}')
        local = load_knowledge_assets(root / 'prepare/candidate_catalog')
        matches = _node_matches(base, local)
        context = {nid: {'target_node_id': match, 'title': base.nodes[match].raw.get('title'),
                          'definition': base.nodes[match].raw.get('business_definition')}
                   if match in base.nodes else {'target_node_id': nid, 'new': True}
                   for nid, match in matches.items()}
        write_json(root / 'matched_nodes.json', context)
        entries = read_json(pack / 'dispatch_prompts.json')['shards']
        info['prompt_files'] = {sid: item['prompt_file'] for sid, item in entries.items()}
        if len(manifest['tasks']) == 1:
            sid, task = next(iter(manifest['tasks'].items()))
            local_task = {'task_prompt': info['prompt_files'][sid], 'evidence_units': task['units'],
                          'evidence_chars': task['classification']['evidence_chars']}
    info['batch_id'] = canonical_hash(info)
    write_json(root / 'workspace.json', info)
    previous_paths = defaultdict(list)
    if base:
        for sid, rows in base.occurrences.items():
            for row in rows:
                if row.get('path') in new:
                    previous_paths[row['path']].append(sid)
    review = {sid: base.source_impacts(sid)['review_candidates']
              for sid in sorted({sid for ids in previous_paths.values() for sid in ids})}
    write_json(root / 'prior_evidence.json', {'previous_versions_by_path': dict(previous_paths),
                                             'assets_to_review': review})
    from .execution import attach_execution
    return attach_execution(root, execution if new else {}, {**info, **local_task,
            **report_materials(root, root / 'prepare' if new else None, skipped), 'previous_versions_by_path': dict(previous_paths),
            'prior_evidence_path': str(root / 'prior_evidence.json'),
            'status': 'prepared' if new or copies else 'unchanged',
            'guidance': _guidance(args.get('load_guidance', True), append=True), 'core_shards': len(info['prompt_files']),
            'next_step': 'For a simple task L1 opens task_prompt and completes the M3 return directly. For larger workloads use prompt_files to divide work as needed. Then inspect, assemble and publish.'
                         if new else ('assemble and publish the new occurrences' if copies else 'Already registered')})


def _node_matches(base, local):
    matches = {}
    for nid, node in local.nodes.items():
        obj = node.raw['object']
        if nid in local.pipeline_subgraphs:
            if nid in base.nodes and nid not in base.pipeline_subgraphs:
                raise ValueError(f'Pipeline identity collides with an existing table: {nid}')
            matches[nid] = nid
            continue
        name = obj.get('fully_qualified_name') or '.'.join(filter(None, (obj.get('schema'), obj.get('name'))))
        try:
            match = resolve_node_info(base, name)['node_id']
        except KeyError:
            if nid in base.nodes and name.casefold() not in base.physical_alias_index:
                raise ValueError(f'Node identity collision for {name}')
            match = nid
        matches[nid] = match
    return matches


def _combine_record(current, incoming, original, target):
    """Union evidence and keyed collections; scalar edits come only from semantic M3 changes."""
    keyed = {'fields': ('field_id',), 'claims': ('claim_id',), 'script_versions': ('version_id',),
             'field_mappings': ('from_field', 'to_field')}
    verified = current.get('basis') == 'verified'
    previous_evidence = deepcopy(current.get('evidence', []))
    for k, v in incoming.items():
        if k in ('node_id', 'edge_id', 'text_id', 'object', 'verification', 'position', 'ui_visible', 'domain_ids'):
            continue
        if k in keyed:
            prev = current.setdefault(k, [])
            def key(row):
                return tuple(row.get(f) for f in keyed[k])
            index = {key(row): row for row in prev}
            originals = {key(row): row for row in original.get(k, [])}
            for row in v:
                identity = key(row)
                old = index.get(identity)
                if old is None:
                    prev.append(deepcopy(row))
                    index[identity] = prev[-1]
                elif k == 'script_versions':
                    if old.get('content_sha256') != row.get('content_sha256'):
                        raise ValueError(f'Script version collision: {identity}')
                else:
                    _combine_record(old, row, originals.get(identity, {}), f'{target}/{k}/{identity}')
        elif k == 'data_type' and current.get(k) and str(current[k]).casefold() != str(v).casefold():
            raise ValueError(f'Conflicting physical type at {target}: {current[k]} vs {v}')
        elif isinstance(v, list):
            current[k] = unique_rows([*current.get(k, []), *v])
        elif k not in current or (original.get(k) != v and v != current[k]):
            if current.get(k) and verified:
                raise ValueError(f'Review conflicting verified value at {target}/{k}')
            if current.get(k) and k in ('note', 'summary', 'business_definition', 'comment', 'statement', 'text'):
                _remember_assertion(current, k, current[k], previous_evidence, target)
            current[k] = deepcopy(v)


def _remember_assertion(raw, key, value, evidence, identity):
    logical = raw.setdefault('extensions', {}).setdefault('db_kb', {}).setdefault('logical', {})
    row = {'origin_id': identity, 'values': {key: value}, 'evidence': evidence}
    logical['variant_assertions'] = unique_rows([*logical.get('variant_assertions', []), row])


def _merge(base, local, original, copies):
    candidate = clone_assets(base)
    nodes = _node_matches(base, local)
    fields = {}
    for lid, nid in nodes.items():
        if nid in base.nodes:
            name = local.nodes[lid].raw['object'].get('fully_qualified_name', nid)
            for field in local.nodes[lid].raw.get('fields', []):
                fid = field['field_id']
                try:
                    new_fid = resolve_field(base, name, fid)[1]
                except KeyError:
                    continue
                fields[lid, fid] = nid, new_fid
    edges = {}
    by_endpoints = defaultdict(list)
    for eid, e in base.edges.items():
        raw = e.raw
        if raw['kind'] == 'lineage' and raw.get('lineage_level', 'direct') == 'direct' and not raw.get('transformation_id'):
            by_endpoints[raw['from_node_id'], raw['to_node_id']].append(eid)
    for eid, e in local.edges.items():
        raw = e.raw
        endpoints = nodes.get(raw.get('from_node_id')), nodes.get(raw.get('to_node_id'))
        choices = by_endpoints[endpoints] if raw.get('lineage_level') == 'direct' else []
        if eid in base.edges:
            old = base.edges[eid]
            if old.endpoints != {nodes[n] for n in e.endpoints} or (
                raw.get('from_node_id') and old.raw.get('from_node_id') != endpoints[0]):
                raise ValueError(f'Edge identity collision: {eid}')
            if old.raw.get('kind') != raw['kind'] or old.raw.get('lineage_level', 'direct') != raw.get('lineage_level', 'direct'):
                raise ValueError(f'Edge kind or granularity differs: {eid}')
            edges[eid] = eid
        elif len(choices) == 1:
            edges[eid] = choices[0]
        elif choices:
            raise ValueError(f'Ambiguous existing edges: {choices}')
        else:
            edges[eid] = eid
    overlap = set(local.pipeline_subgraphs) & set(base.pipeline_subgraphs)
    for pid, graph in local.pipeline_subgraphs.items():
        members = set(graph['members'])
        for existing_id, old_graph in base.pipeline_subgraphs.items():
            if pid != existing_id and members.intersection(old_graph['members']):
                raise ValueError(f'Overlapping pipeline membership needs migration review: {pid}/{existing_id}')
    for assets in (original, local):
        rewrite_references(assets, node_remap=nodes, edge_remap=edges, field_remap=fields)
        for nid, node in assets.nodes.items():
            for field in node.raw.get('fields', []):
                key = nid, field['field_id']
                if key in fields:
                    field['field_id'] = fields[key][1]
    for collection, remap, identity_key in [('nodes', nodes, 'node_id'), ('edges', edges, 'edge_id'),
                                             ('texts', {}, 'text_id')]:
        for lid, obj in getattr(local, collection).items():
            key = remap.get(lid, lid)
            existing = getattr(candidate, collection).get(key)
            initial = getattr(original, collection)[lid]
            if existing is None:
                obj.raw[identity_key] = key
                getattr(candidate, collection)[key] = obj
            else:
                old_evidence = deepcopy(existing.raw.get('evidence', []))
                _combine_record(existing.raw, obj.raw, initial.raw, key)
                if collection == 'texts' and obj.body != initial.body:
                    if existing.raw.get('basis') == 'verified' and existing.body != obj.body:
                        raise ValueError(f'Review conflicting verified text at {key}')
                    if existing.body and existing.body != obj.body:
                        _remember_assertion(existing.raw, 'body', existing.body, old_evidence, key)
                    existing.body = obj.body
    for nid, graph in local.pipeline_subgraphs.items():
        from plugins.db_kb.pipeline_graph import structural_fingerprint, validate_subgraph
        if nid in overlap:
            prior = base.pipeline_subgraphs[nid]
            if prior['members'] != graph['members']:
                raise ValueError(f'Existing pipeline membership needs migration review: {nid}')
            for lid in prior['records'].keys() & graph['records'].keys():
                if prior['records'][lid] != graph['records'][lid]:
                    raise ValueError(f'Conflicting local pipeline record: {nid}/{lid}')
            graph = {**prior, 'records': {**prior['records'], **graph['records']},
                     **{k: unique_rows([*prior.get(k, []), *graph.get(k, [])])
                        for k in ('boundaries', 'relations', 'diagnostics', 'paths')}}
            graph['structure_fingerprint'] = structural_fingerprint(graph)
        validate_subgraph(graph)
        candidate.pipeline_subgraphs[nid] = graph
    if local.pipeline_subgraphs:
        candidate.metadata['required_capabilities'] = sorted(set(candidate.metadata.get('required_capabilities', []))
                                                             | {'pipeline_subgraph/1'})
    for sid, version in local.source_versions.items():
        if sid in candidate.source_versions and candidate.source_versions[sid].raw != version.raw:
            raise ValueError(f'Source identity collision: {sid}')
        candidate.source_versions[sid] = version
    for sid, rows in local.occurrences.items():
        candidate.occurrences[sid] = unique_rows([*candidate.occurrences.get(sid, []), *rows])
    for sid, paths in copies.items():
        candidate.occurrences[sid] = unique_rows([*candidate.occurrences.get(sid, []), *({'path': p} for p in paths)])
    candidate.rebuild_reactive_indices()
    return candidate


def _build_candidate(base, root, info, assembly, domain_id):
    from plugins.db_kb.asset_mutations import validate_candidate_references
    from plugins.db_kb.catalog_api import empty_assets
    if info['plan_id']:
        frozen = read_json(root / 'prepare/processing_plan.json')
        original_root = root / 'prepare/candidate_catalog'
        if frozen['baseline_fingerprint'] != catalog_fingerprint(original_root):
            raise ValueError('Local batch inputs changed after preparation')
        original = load_knowledge_assets(original_root)
        local = load_knowledge_assets(assembly / 'catalog')
    else:
        original = local = empty_assets(root)
    candidate = _merge(base, local, original, info['batch']['new_occurrences'])
    if domain_id:
        from plugins.db_kb.catalog_api import _domain
        members = {arg: sorted(getattr(candidate, kind).keys() - getattr(base, kind).keys())
                   for kind, arg in [('nodes', 'add_node_ids'), ('edges', 'add_edge_ids'), ('texts', 'add_text_ids')]}
        if domain_id not in base.metadata.get('domains', {}):
            raise ValueError(f'Unknown append domain: {domain_id}')
        stored = candidate.metadata['domains'][domain_id]
        raw = stored if isinstance(stored, dict) else {'name': stored}
        candidate.metadata['domains'][domain_id] = raw
        for kind in ('node', 'text'):
            noun = kind + '_ids'
            if noun not in raw:
                raw[noun] = [key for key, row in getattr(base, kind+'s').items() if domain_id in row.raw.get('domain_ids', [])]
        _domain(candidate, 'upsert', {'domain_id': domain_id, **members}, legacy=False)
    validate_candidate_references(candidate)
    return candidate


def finalize(root, info, manifest, args, *, confirm=None):
    from plugins.db_kb.shard_work import _slot_lock
    def run(approval, approved_assembly=None):
        with _slot_lock(root / '.append.lock'):
            return _finalize(root, info, manifest, args, confirm=approval,
                             approved_assembly=approved_assembly)

    result = run(lambda message, version: False)
    held = result.get('result', {})
    if held.get('status') != 'pending_user_confirmation' or 'review_version' not in held:
        return result
    # Release both the workspace and Catalog locks while the user reviews.
    # Rebuild against the current baseline and returns before consuming consent.
    from .quality import human_approved
    version = held['review_version']
    if not human_approved(held['message'], version, confirm):
        return result
    return run(lambda message, current: current == version, held['assembly_fingerprint'])


def _finalize(root, info, manifest, args, *, confirm=None, approved_assembly=None):
    from plugins.db_kb.asset_mutations import collect_catalog_lock_diffs
    from plugins.db_kb.catalog_api import submit
    from plugins.db_kb.engine import KBWorkspace, get_kb_workspace
    from plugins.db_kb.shard_assembly import run_assembly
    from .service import _write, _report_paths, inspect_workspace
    if canonical_hash({k: v for k, v in info.items() if k != 'batch_id'}) != info['batch_id']:
        raise ValueError('Append workspace identity changed')
    action = args['action']
    if action not in ('inspect', 'assemble', 'publish'):
        raise ValueError('Append supports inspect, assemble and publish')
    if 'domain_id' in args and action != 'assemble':
        raise ValueError('Select the append domain at assembly')
    target = Path(info['catalog_root'])
    if 'catalog_root' in args and Path(args['catalog_root']).resolve() != target:
        raise ValueError('Append publication target was frozen at prepare')
    plan = root / 'append_change.json'
    if action == 'inspect' and info['plan_id']:
        return inspect_workspace(root, info, manifest, args)
    if info['baseline'] is None:
        result = {'status': 'unchanged'}
    elif action == 'inspect':
        result = {'status': 'occurrences_only', 'batch': info['batch']}
    else:
        ws = get_kb_workspace()
        with ws._lock:
            if target.with_name(f'.{target.name}.transaction.json').is_file():
                recover_catalog_transaction(target)
            base = load_knowledge_assets(target)
            current = asset_content_fingerprint(base)
            change = read_json(plan) if plan.exists() else None
            returns = [root / 'dispatch/returns' / (sid + '.json') for sid in manifest['tasks']]
            submitted = {file.stem: read_json(file) for file in returns}
            revisions = {sid: canonical_hash(value) for sid, value in submitted.items()}
            revision = canonical_hash(revisions)
            assembly = root / 'assemblies' / revision
            if action == 'publish' and not change:
                raise ValueError('Assemble and review the batch before publication')
            if approved_assembly is not None and canonical_hash(change) != approved_assembly:
                raise StaleCatalogError('Append assembly changed during approval; review the revised candidate')
            if action == 'publish' and revision != change['return_revision']:
                raise ValueError('Shard returns changed; assemble the revised batch before publishing')
            if action == 'publish' and current == change['candidate_fingerprint']:
                result = {'status': 'already_applied'}
            elif current != info['baseline']:
                raise StaleCatalogError('Target changed since append preparation; prepare against its current version')
            elif action == 'assemble':
                if info['plan_id'] and not assembly.exists():
                    # Assemble a frozen copy even if a worker concurrently revises its slot.
                    assembly.parent.mkdir(exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=assembly.parent) as temp:
                        ready = Path(temp) / 'assembled'
                        frozen_files = []
                        for sid, reply in submitted.items():
                            file = Path(temp) / (sid + '.json')
                            write_json(file, reply)
                            frozen_files.append(file)
                        run_assembly(root / 'dispatch', frozen_files, ready)
                        ready.rename(assembly)
                if info['plan_id']:
                    compiled = read_json(assembly / 'm3.json')
                    from plugins.db_kb.processing_compiler import _file_map
                    if compiled.get('output_files') != _file_map(assembly / 'catalog'):
                        raise ValueError('Compiled batch changed after M3; recover the original assembly')
                domain_id = args.get('domain_id')
                candidate = _build_candidate(base, root, info, assembly, domain_id)
                affected = {}
                for kind in ('nodes', 'edges', 'texts'):
                    old, new = getattr(base, kind), getattr(candidate, kind)
                    affected[kind] = {'added': sorted(new.keys() - old.keys()),
                                      'updated': sorted(key for key in old if old[key] != new[key])}
                result = {'status': 'assembled', 'candidate_fingerprint': asset_content_fingerprint(candidate),
                          'baseline': current, 'return_revision': revision, 'affected': affected, 'batch': info['batch'],
                          'domain_id': domain_id,
                          'assembly_report': str(assembly / 'assembly.json') if info['plan_id'] else None,
                          'm3_report': str(assembly / 'm3.json') if info['plan_id'] else None,
                          'lock_diffs': collect_catalog_lock_diffs(base, candidate)}
                result['issues_fingerprint'] = canonical_hash(read_json(assembly / 'assembly.json')['exceptions']
                                                              if info['plan_id'] else [])
                if info['plan_id'] or info.get('skipped_documents'):
                    from .quality import publication_review
                    result['publication_review'] = publication_review(root, candidate, append=True)
                _write(plan, result)
            else:
                candidate = _build_candidate(base, root, info, assembly, change.get('domain_id'))
                issues = read_json(assembly / 'assembly.json')['exceptions'] if info['plan_id'] else []
                if canonical_hash(issues) != change['issues_fingerprint']:
                    raise ValueError('Append issue report changed after assembly')
                if asset_content_fingerprint(candidate) != change['candidate_fingerprint']:
                    raise ValueError('Append candidate changed after assembly')
                if info['plan_id'] or info.get('skipped_documents'):
                    from .quality import publication_gate
                    pending = publication_gate(root, candidate, target, append=True, confirm=confirm)
                    if pending:
                        pending['assembly_fingerprint'] = canonical_hash(change)
                        return {'action': action, 'workspace_dir': str(root), 'result': pending,
                                'report_paths': {'publication_review': pending['review_path']}}
                active = ws.catalog_root == target
                if not active and change['lock_diffs']:
                    raise ValueError('Load the target with db_kb_sync to review its lock proposal')
                owner = ws if active else KBWorkspace(target)
                for proposal in owner.pending_lock_proposals.values():
                    if (proposal.status == 'pending' and getattr(proposal, 'receipt', {}).get('batch_id') == info['batch_id']
                            and asset_content_fingerprint(proposal.candidate) == change['candidate_fingerprint']):
                        return {'action': action, 'workspace_dir': str(root),
                                'result': {**proposal.to_dict(), 'status': 'pending_user_confirmation'}}
                # Only the validated additions from this batch may extend frozen pipeline structure.
                result = submit(owner, base, candidate, {'asset_kind': 'catalog', 'action': 'append',
                                'asset_id': base.catalog_id, 'batch_id': info['batch_id'], 'append_issues': issues,
                                'append_scope': {'batch_id': info['batch_id'], 'plan_id': info['plan_id'],
                                                 'submitted_shards': sorted(submitted)}},
                                structural=candidate.pipeline_subgraphs != base.pipeline_subgraphs,
                                append_files=assembly / 'catalog')
    return {'action': action, 'workspace_dir': str(root), 'result': result,
            'report_paths': _report_paths(root), 'requires_host_review': True}
