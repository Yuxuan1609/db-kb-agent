"""Candidate-only mutation API shared by new tools and legacy upsert adapters."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
import inspect
import json
import re

from .asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge, TextAsset
from .asset_mutations import (StaleCatalogError, asset_content_fingerprint, clone_assets,
                              collect_catalog_lock_diffs, commit_candidate)
from .logical_assets import (identity_aliases, merge_nodes, resolve_claim, resolve_edge, resolve_field,
                             resolve_node, resolve_text, unique_rows)
from .reactive_graph import (canonicalize_domain_id, lock_proposal_diff_page,
                             try_interactive_web_qa_confirmation)


@dataclass
class CatalogProposal:
    proposal_id: str
    candidate: KnowledgeAssets
    baseline_fingerprint: str
    diff_summary: list
    receipt: dict
    structural_migration: bool = False
    asset_kind: str = 'catalog'
    asset_id: str = ''
    status: str = 'pending'
    append_files: Path | None = None

    def to_dict(self, *, offset=0, limit=20, expected_diff_fingerprint=None):
        return {'proposal_id': self.proposal_id, 'asset_kind': self.asset_kind,
                'asset_id': self.asset_id, 'status': self.status,
                'baseline_fingerprint': self.baseline_fingerprint,
                **lock_proposal_diff_page(self.proposal_id, self.diff_summary, offset=offset, limit=limit,
                                          expected_diff_fingerprint=expected_diff_fingerprint)}


def empty_assets(root):
    cid = root.name or 'default_catalog'
    return KnowledgeAssets(root=root, metadata={'catalog_id': cid, 'kb_id': cid,
                           'format_version': '0.2', 'title': cid, 'domains': {}},
                           nodes={}, edges={}, texts={}, source_versions={}, occurrences={},
                           domain_index={}, text_target_index={}, evidence_index={})


def _finish(workspace, baseline, candidate, receipt, *, structural=False, confirmed=None, index_only=False, append_files=None):
    workspace.assets = commit_candidate(baseline, candidate,
        expected_fingerprint=asset_content_fingerprint(baseline),
        structural_migration=structural, confirmed_lock_diffs=confirmed, domain_index_update=index_only,
        append_files=append_files, append_issues=receipt.get('append_issues'), append_scope=receipt.get('append_scope'))
    workspace.last_synced_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    return {**receipt, 'status': 'applied'}


def _compute_impact_hint(baseline, candidate, receipt):
    kind = receipt.get('asset_kind')
    action = receipt.get('action')
    if kind not in {'node', 'edge', 'text'}:
        return None
    out_edges: set[str] = set()
    assoc_edges: set[str] = set()
    mounted_texts: set[str] = set()
    locked_downstream: list[str] = []
    seed_paths: list[str] = []

    def _add_locked(path: str):
        if path and path in candidate.lock_index and path not in locked_downstream:
            locked_downstream.append(path)

    if kind == 'node':
        nid = receipt.get('node_id') or receipt.get('target_node_id') or ''
        if action in {'upsert', 'merge'} and nid in candidate.nodes:
            old_node = baseline.nodes.get(nid)
            new_raw = candidate.nodes[nid].raw
            old_raw = old_node.raw if old_node else {}
            old_fields = {
                str(f['field_id']): f
                for f in (old_raw.get('fields') or [])
                if isinstance(f, dict) and f.get('field_id')
            }
            new_fields = {
                str(f['field_id']): f
                for f in (new_raw.get('fields') or [])
                if isinstance(f, dict) and f.get('field_id')
            }
            changed_fids = [
                fid for fid in sorted(set(old_fields) | set(new_fields))
                if old_fields.get(fid) != new_fields.get(fid)
            ]
            node_meta_changed = (
                old_node is None
                or any(old_raw.get(k) != new_raw.get(k) for k in ('title', 'business_definition', 'position', 'object', 'basis'))
                or action == 'merge'
            )
            out_edges = set(candidate.lineage_adj_out.get(nid, set()))
            assoc_edges = set(candidate.assoc_adj.get(nid, set()))
            mounted_texts.update(candidate.text_target_index.get(('node', nid), set()))
            focus_fids = set(changed_fids) if (changed_fids and not node_meta_changed) else None
            for fid in (changed_fids or new_fields):
                mounted_texts.update(candidate.text_target_index.get(('field', f'{nid}.{fid}'), set()))
            for eid in sorted(out_edges):
                e_raw = candidate.edges[eid].raw
                to_nid = str(e_raw.get('to_node_id') or '')
                mappings = [m for m in (e_raw.get('field_mappings') or []) if isinstance(m, dict)]
                if focus_fids is None:
                    _add_locked(eid)
                    _add_locked(to_nid)
                for m in mappings:
                    ff = str(m.get('from_field') or '').strip()
                    tf = str(m.get('to_field') or '').strip()
                    if focus_fids is not None and ff and ff not in focus_fids:
                        continue
                    _add_locked(eid)
                    _add_locked(f'{eid}#mapping.{ff}->{tf}')
                    if to_nid and tf:
                        _add_locked(f'{to_nid}#field.{tf}')
                    elif to_nid:
                        _add_locked(to_nid)
            for tid in sorted(mounted_texts):
                _add_locked(tid)
            if focus_fids is not None and 1 <= len(changed_fids) <= 5:
                seed_paths = [f'{nid}#field.{fid}' for fid in changed_fids]
            else:
                seed_paths = [nid]
        elif action == 'delete' and nid:
            seed_paths = []
            return {
                'direct_downstream_edge_count': 0,
                'direct_association_count': 0,
                'direct_mounted_text_count': 0,
                'downstream_locked_targets': [],
                'has_downstream_lock_conflict_risk': False,
                'suggest_waterfall_check': False,
                'recommended_seed_paths': seed_paths,
            }
    elif kind == 'edge':
        eid = receipt.get('edge_id') or ''
        if action == 'upsert' and eid in candidate.edges:
            e_raw = candidate.edges[eid].raw
            mounted_texts.update(candidate.text_target_index.get(('edge', eid), set()))
            if e_raw.get('kind') == 'lineage':
                to_nid = str(e_raw.get('to_node_id') or '')
                if to_nid:
                    out_edges = set(candidate.lineage_adj_out.get(to_nid, set()))
                    _add_locked(to_nid)
                    for m in e_raw.get('field_mappings') or []:
                        if isinstance(m, dict) and m.get('to_field'):
                            _add_locked(f"{to_nid}#field.{m['to_field']}")
                    seed_paths = [to_nid]
            else:
                assoc_edges = {eid}
                for ep in e_raw.get('node_ids') or []:
                    _add_locked(str(ep))
                seed_paths = [eid]
            for tid in sorted(mounted_texts):
                _add_locked(tid)
    elif kind == 'text':
        tid = receipt.get('text_id') or ''
        if action == 'upsert' and tid in candidate.texts:
            links = candidate.texts[tid].raw.get('links') or []
            for link in links:
                if not isinstance(link, dict):
                    continue
                ttype = str(link.get('target_type') or '')
                ttarget = str(link.get('target_id') or '')
                if ttype in {'node', 'edge', 'field'} and ttarget:
                    norm = ttarget if (ttype != 'field' or '#field.' in ttarget) else ttarget.replace('.', '#field.', 1)
                    _add_locked(norm)

    suggest_wf = bool(out_edges or assoc_edges or mounted_texts) if kind != 'text' else False
    return {
        'direct_downstream_edge_count': len(out_edges),
        'direct_association_count': len(assoc_edges),
        'direct_mounted_text_count': len(mounted_texts),
        'downstream_locked_targets': locked_downstream[:10],
        'has_downstream_lock_conflict_risk': bool(locked_downstream),
        'suggest_waterfall_check': suggest_wf,
        'recommended_seed_paths': seed_paths[:5],
    }


def submit(workspace, baseline, candidate, receipt, *, structural=False, index_only=False, append_files=None):
    candidate.search_texts.clear()
    candidate.rebuild_reactive_indices()
    if not index_only and receipt.get('asset_kind') in {'node', 'edge', 'text'}:
        hint = _compute_impact_hint(baseline, candidate, receipt)
        if hint is not None:
            receipt = {**receipt, 'impact_hint': hint}
    diffs = collect_catalog_lock_diffs(baseline, candidate, domain_index_update=index_only)
    if diffs:
        decision = (try_interactive_web_qa_confirmation(receipt.get('asset_id', baseline.catalog_id), diffs)
                    if len(diffs) <= 20 and len(json.dumps(diffs, ensure_ascii=False)) < 20000 else None)
        if decision is False:
            return {'status': 'rejected_by_user', 'diff_summary': diffs[:20], 'diff_count': len(diffs)}
        if decision is None:
            workspace._proposal_seq += 1
            pid = f'lock_prop_{workspace._proposal_seq:04d}'
            proposal = CatalogProposal(pid, candidate, asset_content_fingerprint(baseline), diffs,
                                       receipt, structural, asset_id=receipt.get('asset_id', baseline.catalog_id),
                                       append_files=append_files)
            workspace.pending_lock_proposals[pid] = proposal
            out = {**proposal.to_dict(), 'status': 'pending_user_confirmation'}
            if 'impact_hint' in receipt:
                out['impact_hint'] = receipt['impact_hint']
            return out
    result = _finish(workspace, baseline, candidate, receipt, structural=structural, confirmed=diffs,
                     index_only=index_only, append_files=append_files)
    if diffs:
        result['confirmed_via'] = 'web_qa'
    return result


def confirm(workspace, proposal):
    baseline = workspace.assets or empty_assets(workspace.catalog_root)
    if proposal.candidate.root != baseline.root or proposal.baseline_fingerprint != asset_content_fingerprint(baseline):
        raise StaleCatalogError('Lock proposal is stale; recompute the complete change')
    result = _finish(workspace, baseline, proposal.candidate, proposal.receipt,
                     structural=proposal.structural_migration, confirmed=proposal.diff_summary, append_files=proposal.append_files)
    proposal.status = 'confirmed'
    return {**result, 'confirmed_via': 'proposal_confirm', 'proposal': proposal.to_dict()}


def _builder(workspace, candidate):
    # Reuse existing argument/patch semantics on an isolated candidate only.
    from .engine import KBWorkspace

    class Builder(KBWorkspace):
        def _stage_or_confirm_lock_diffs(self, **kwargs):
            return True, {}

        def _commit_asset_mutation(self, *, asset_kind, asset_id, raw, body=''):
            self._guard_pipeline_mutation(asset_kind, asset_id, raw)
            collection = getattr(self.assets, {'node': 'nodes', 'edge': 'edges', 'text': 'texts'}[asset_kind])
            factory = {'node': DataObjectNode, 'edge': ObjectRelationEdge, 'text': TextAsset}[asset_kind]
            collection[asset_id] = factory(deepcopy(raw), body) if asset_kind == 'text' else factory(deepcopy(raw))
            for did in raw.get('domain_ids', []):
                self.assets.metadata.setdefault('domains', {}).setdefault(did, {'name': did, 'title': did})
            self.assets.rebuild_reactive_indices()

    builder = Builder(kb_root=workspace.catalog_root)
    builder.assets = candidate
    return builder


def _field_id(raw, value):
    fields = raw.get('fields', [])
    exact = [f for f in fields if f['field_id'] == value]
    matches = exact or [f for f in fields if str(f.get('name', '')).casefold() == str(value).casefold()]
    if len(matches) > 1:
        raise ValueError(f'Ambiguous field {value!r}')
    return matches[0]['field_id'] if matches else value


def _merge_extensions(previous, patch):
    result = deepcopy(previous)
    for key, value in patch.items():
        result[key] = (_merge_extensions(result[key], value)
                       if isinstance(result.get(key), dict) and isinstance(value, dict) else deepcopy(value))
    return result


def _validate_meta(meta):
    for group in meta.get('schema_equivalences', []):
        if not isinstance(group, dict) or not isinstance(group.get('schemas'), list):
            raise ValueError('Schema equivalences require schemas lists')
        schemas = group['schemas']
        if len(schemas) < 2 or any(not isinstance(s, str) or not s.strip() for s in schemas):
            raise ValueError('A schema equivalence requires two nonempty schema names')
        if len({s.casefold() for s in schemas}) != len(schemas):
            raise ValueError('Schema equivalence contains duplicate names')
        if group.get('relationship', 'equivalent') not in {'equivalent', 'migration'}:
            raise ValueError('Unknown schema relationship')
    for rule in meta.get('time_variant_conventions', []):
        if not isinstance(rule, dict):
            raise ValueError('Time variant conventions must be objects')
        if rule.get('pattern'):
            try:
                re.compile(rule['pattern'])
            except re.error as exc:
                raise ValueError(f'Invalid time variant pattern: {exc}') from exc
            if not isinstance(rule.get('replacement'), str):
                raise ValueError('Time patterns require an explicit replacement')


def _qualified_field(candidate, value):
    if not isinstance(value, str):
        return value
    for prefix in sorted(identity_aliases(candidate), key=len, reverse=True):
        for separator in ('#field.', '.'):
            if value.casefold().startswith(prefix + separator):
                node, fid = resolve_field(candidate, value[:len(prefix)], value[len(prefix) + len(separator):])
                return f'{node}#field.{fid}'
    return value


def _normalize_link(candidate, link):
    row = deepcopy(link)
    kind, target = row.get('target_type'), row.get('target_id')
    resolver = {'node': resolve_node, 'edge': resolve_edge, 'text': resolve_text}.get(kind)
    if resolver and target:
        row['target_id'] = resolver(candidate, target)
    elif kind == 'field':
        row['target_id'] = _qualified_field(candidate, target)
    return row


def _set_members(current, args, noun):
    set_key, add_key, remove_key = f'set_{noun}', f'add_{noun}', f'remove_{noun}'
    reset, add, remove = args.get(set_key), args.get(add_key) or [], args.get(remove_key) or []
    if reset is not None and (add_key in args or remove_key in args):
        raise ValueError(f'{set_key} cannot be combined with add/remove')
    if set(add) & set(remove):
        raise ValueError(f'Overlapping additions/removals for {noun}')
    values = reset if reset is not None else [*current, *add]
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ValueError(f'{noun} must contain string identities')
    return list(dict.fromkeys(v for v in values if v not in remove))


def _domain(candidate, action, args, legacy):
    domains = candidate.metadata.setdefault('domains', {})
    did = canonicalize_domain_id(args['domain_id'], existing_ids=set(domains))
    if action == 'delete':
        if did not in domains:
            raise KeyError(did)
        del domains[did]
        for records in (candidate.nodes, candidate.texts):
            for item in records.values():
                item.raw['domain_ids'] = [d for d in item.raw.get('domain_ids', []) if d != did]
        for text in candidate.texts.values():
            text.raw['links'] = [l for l in text.raw.get('links', [])
                                 if not (l.get('target_type') == 'domain' and l.get('target_id') == did)]
        return {'domain_id': did}
    if action != 'upsert':
        raise ValueError('Domain action must be upsert/delete')
    raw = deepcopy(domains.get(did) or {'domain_id': did})
    if not isinstance(raw, dict):
        raw = {'name': str(raw)}
    for key in ('title', 'name', 'summary', 'basis'):
        if args.get(key) is not None:
            raw[key] = deepcopy(args[key])
    if args.get('extensions') is not None:
        raw['extensions'] = _merge_extensions(raw.get('extensions', {}), args['extensions'])
    if args.get('title') is not None:
        raw['name'] = args['title']
    elif args.get('name') is not None:
        raw['title'] = args['name']
    raw.setdefault('title', raw.get('name') or did)
    raw.setdefault('name', raw['title'])
    changed_members = set()
    for noun, records in (('node_ids', candidate.nodes), ('entry_node_ids', candidate.nodes),
                           ('edge_ids', candidate.edges), ('text_ids', candidate.texts)):
        updates = deepcopy(args)
        touched = any(k in args for k in (f'set_{noun}', f'add_{noun}', f'remove_{noun}'))
        if legacy and args.get(noun) is not None:
            if args.get('mode', 'merge') not in {'merge', 'replace'}:
                raise ValueError('Domain mode must be merge/replace')
            updates[('set_' if args.get('mode') == 'replace' or noun == 'entry_node_ids' else 'add_') + noun] = args[noun]
            touched = True
        if touched:
            changed_members.add(noun)
            resolver = resolve_node if noun in {'node_ids', 'entry_node_ids'} else resolve_edge if noun == 'edge_ids' else resolve_text
            for verb in ('set', 'add', 'remove'):
                key = f'{verb}_{noun}'
                if updates.get(key) is not None:
                    updates[key] = list(dict.fromkeys(resolver(candidate, identity) for identity in updates[key]))
            current = list(dict.fromkeys(resolver(candidate, identity) for identity in raw.get(noun, [])))
            raw[noun] = _set_members(current, updates, noun)
            if set(raw[noun]) - set(records):
                raise ValueError(f'Domain references unknown {noun}')
    domains[did] = raw
    for noun, records in (('node_ids', candidate.nodes), ('text_ids', candidate.texts)):
        if noun in changed_members:
            for identity, item in records.items():
                memberships = list(item.raw.get('domain_ids', []))
                if identity in raw[noun]:
                    if did not in memberships:
                        item.raw['domain_ids'] = [*memberships, did]
                elif did in memberships:
                    item.raw['domain_ids'] = [d for d in memberships if d != did]
    return {'domain_id': did, 'title': raw['title'], 'node_ids': raw.get('node_ids', []),
            'edge_ids': raw.get('edge_ids', []), 'text_ids': raw.get('text_ids', [])}


def _delete(candidate, kind, args):
    records = getattr(candidate, kind + ('es' if kind == 'text' else 's')) if kind != 'text' else candidate.texts
    resolver = {'node': resolve_node, 'edge': resolve_edge, 'text': resolve_text}[kind]
    identity = resolver(candidate, args[kind + '_id'])
    removed_edges = set()
    if kind == 'node':
        removed_edges = {eid for eid, edge in candidate.edges.items() if identity in edge.endpoints}
        pipeline_refs = [pid for pid, graph in candidate.pipeline_subgraphs.items()
                         if any(b.get('external_node_id') == identity for b in graph.get('boundaries', []))]
        if pipeline_refs and identity not in candidate.pipeline_subgraphs:
            raise ValueError('Delete of an external pipeline identity requires a reviewed structural migration')
        domain_refs = any(identity in (d.get('node_ids', []) + d.get('entry_node_ids', []))
                          for d in candidate.metadata.get('domains', {}).values() if isinstance(d, dict))
        if not args.get('clean_dangling_refs', True) and (removed_edges or domain_refs or any(
            (l.get('target_type') == 'node' and l.get('target_id') == identity) or
            (l.get('target_type') == 'field' and any(l.get('target_id', '').startswith(identity + sep)
                                                   for sep in ('#field.', '.')))
            for t in candidate.texts.values() for l in t.raw.get('links', []))):
            raise ValueError('Node still has dependent references')
        for eid in removed_edges:
            del candidate.edges[eid]
        candidate.pipeline_subgraphs.pop(identity, None)
    del records[identity]
    for domain in candidate.metadata.get('domains', {}).values():
        if not isinstance(domain, dict):
            continue
        for key in ('node_ids', 'entry_node_ids', 'edge_ids', 'text_ids'):
            if key in domain:
                domain[key] = [v for v in domain[key] if v != identity and v not in removed_edges]
    for text in candidate.texts.values():
        text.raw['links'] = [l for l in text.raw.get('links', []) if not (
            (l.get('target_type') == kind and l.get('target_id') == identity)
            or (kind == 'node' and l.get('target_type') == 'field' and
                (l.get('target_id', '').startswith(identity + '#field.') or l.get('target_id', '').startswith(identity + '.')))
            or (l.get('target_type') == 'edge' and l.get('target_id') in removed_edges))]
    transformations = {e.raw.get('transformation_id') for e in candidate.edges.values()}
    for text in candidate.texts.values():
        text.raw['links'] = [l for l in text.raw.get('links', []) if not (
            l.get('target_type') == 'transformation' and l.get('target_id') not in transformations)]
    return {kind + '_id': identity, 'removed_edge_count': len(removed_edges)}


def _upsert(workspace, candidate, kind, args, legacy):
    payload = deepcopy(args)
    identity_key = kind + '_id'
    requested_identity = payload.get(identity_key)
    identities = getattr(candidate, {'node': 'nodes', 'edge': 'edges', 'text': 'texts'}[kind])
    if payload.get(identity_key):
        try:
            payload[identity_key] = {'node': resolve_node, 'edge': resolve_edge, 'text': resolve_text}[kind](candidate, payload[identity_key])
        except KeyError:
            pass
    if 'domains' in payload:
        payload['domain_ids'] = payload.pop('domains')
    if kind == 'node':
        obj = deepcopy(payload.pop('object_meta', None) or {})
        for external, internal in (('object_type', 'type'), ('fully_qualified_name', 'fully_qualified_name'),
                                   ('schemas', 'schemas'), ('physical_variants', 'physical_variants'), ('time_variants', 'time_variants')):
            if external in payload:
                obj[internal] = payload.pop(external)
        if obj.get('fully_qualified_name'):
            schema, _, name = obj['fully_qualified_name'].rpartition('.')
            obj.setdefault('schema', schema)
            obj.setdefault('name', name)
        if obj:
            payload['object_meta'] = obj
        old = identities.get(payload.get(identity_key))
        raw = old.raw if old else {}
        patches = payload.get('fields_patch') or []
        for field in patches:
            if field.get('field_id') and old:
                try:
                    field['field_id'] = resolve_field(candidate, requested_identity, field['field_id'])[1]
                except KeyError:
                    pass  # A genuinely new stable field identity remains a valid patch.
            elif not field.get('field_id'):
                if not field.get('name'):
                    raise ValueError('Each field requires name or field_id')
                field['field_id'] = _field_id(raw, field['name'])
        for value in payload.pop('remove_fields', []) or []:
            try:
                fid = resolve_field(candidate, requested_identity, value)[1]
            except KeyError:
                fid = _field_id(raw, value)
            patches.append({'field_id': fid, '_delete': True})
        if patches:
            payload['fields_patch'] = patches
    elif kind == 'edge':
        if 'relation_kind' in payload:
            payload['kind'] = payload.pop('relation_kind')
        if 'field_mappings_patch' in payload:
            payload['field_mappings'] = payload.pop('field_mappings_patch')
        old = identities.get(payload.get(identity_key))
        if old and not payload.get('kind'):
            payload['kind'] = old.raw['kind']
        endpoint_ids = {payload.get('from_node_id'), payload.get('to_node_id')}
        if old:
            endpoint_ids.update(old.endpoints)
        if (payload.get('field_mappings') or payload.get('join_keys')) and (
            endpoint_ids & candidate.pipeline_subgraphs.keys()
            or (old and old.raw.get('lineage_level') == 'pipeline_boundary')):
            raise ValueError('Pipeline connections are frozen; local mappings belong to the internal semantic contract')
        endpoint_inputs = {}
        for endpoint in ('from_node_id', 'to_node_id'):
            value = payload.get(endpoint) or (old.raw.get(endpoint) if old else None)
            if value:
                endpoint_inputs[endpoint] = value
                payload[endpoint] = resolve_node(candidate, value)
        if payload.get('node_ids') is not None:
            payload['node_ids'] = list(dict.fromkeys(resolve_node(candidate, n) for n in payload['node_ids']))
        patches = payload.get('field_mappings') or []
        for mapping in patches:
            for field_key, endpoint in (('from_field', 'from_node_id'), ('to_field', 'to_node_id')):
                if field_key not in mapping:
                    continue
                normalized = _qualified_field(candidate, mapping[field_key])
                if isinstance(normalized, str) and '#field.' in normalized and endpoint in endpoint_inputs:
                    named_node, _, fid = normalized.partition('#field.')
                    if named_node != payload[endpoint]:
                        raise ValueError('Field mapping refers to a different endpoint')
                    normalized = fid
                elif endpoint in endpoint_inputs:
                    normalized = resolve_field(candidate, endpoint_inputs[endpoint], normalized)[1]
                mapping[field_key] = normalized
        for field in payload.pop('remove_target_fields', []) or []:
            matches = [m for m in (old.raw.get('field_mappings', []) if old else []) if m.get('to_field') == field]
            if len(matches) > 1:
                raise ValueError('Target field matches multiple mappings; specify exact mapping patch')
            patches.extend({**m, '_delete': True} for m in matches)
        if patches:
            payload['field_mappings'] = patches
    else:
        old = identities.get(payload.get(identity_key))
        old_raw = old.raw if old else {}
        for key in ('links', 'add_links', 'remove_links'):
            if payload.get(key) is not None:
                payload[key] = [_normalize_link(candidate, link) for link in payload[key]]
        patches = payload.get('claims_patch') or []
        for patch in patches:
            if old and patch.get('claim_id'):
                try:
                    patch['claim_id'] = resolve_claim(candidate, requested_identity, patch['claim_id'])[1]
                except KeyError:
                    pass
        for cid in payload.pop('remove_claim_ids', []) or []:
            if old:
                cid = resolve_claim(candidate, requested_identity, cid)[1]
            patches.append({'claim_id': cid, '_delete': True})
        if patches:
            payload['claims_patch'] = patches
        if any(k in payload for k in ('add_links', 'remove_links', 'remove_link_targets')):
            links = deepcopy(payload.pop('links', old_raw.get('links', [])))
            removed = payload.pop('remove_links', []) or []
            targets = payload.pop('remove_link_targets', []) or []
            normalized_targets = []
            for target in targets:
                matches = set()
                for resolver in (resolve_node, resolve_edge, resolve_text):
                    try:
                        matches.add(resolver(candidate, target))
                    except KeyError:
                        pass
                if len(matches) > 1:
                    raise ValueError('Ambiguous link target; use remove_links')
                normalized_targets.append(next(iter(matches)) if matches else _qualified_field(candidate, target))
            targets = normalized_targets
            for target in targets:
                if len({l.get('target_type') for l in links if l.get('target_id') == target}) > 1:
                    raise ValueError('Ambiguous link target; use remove_links')
            links = [l for l in links if l not in removed and l.get('target_id') not in targets]
            payload['links'] = unique_rows([*links, *(payload.pop('add_links', []) or [])])
    builder = _builder(workspace, candidate)
    method = getattr(builder, '_prepare_upsert_' + kind)
    accepted = set(inspect.signature(method).parameters)
    extra = {key: payload.pop(key) for key in list(payload) if key not in accepted}
    if set(extra) - {'extensions', 'join_logic'}:
        raise ValueError(f'Unknown {kind} parameters: {sorted(set(extra) - {"extensions", "join_logic"})}')
    result = method(**payload)
    identity = result[identity_key]
    raw = identities[identity].raw
    if extra.get('extensions') is not None:
        raw['extensions'] = _merge_extensions(raw.get('extensions', {}), extra['extensions'])
    if kind == 'edge' and extra.get('join_logic') is not None:
        raw['join_logic'] = extra['join_logic']
    return result


def mutate(workspace, kind, action, args, *, legacy=False):
    with workspace._lock:
        baseline = workspace.assets or empty_assets(workspace.catalog_root)
        candidate = clone_assets(baseline)
        args = deepcopy(args)
        expected = args.pop('expected_catalog_fingerprint', None)
        if expected is not None and expected != asset_content_fingerprint(baseline):
            raise StaleCatalogError('Mutation baseline fingerprint changed')
        structural = False
        if kind == 'catalog':
            if action not in {'upsert_meta', 'remove_meta', 'refresh_views'}:
                raise ValueError('Invalid Catalog action')
            meta = candidate.metadata.setdefault('meta', {}) if action != 'refresh_views' else candidate.metadata.get('meta', {})
            if action == 'upsert_meta':
                for key in ('title', 'description'):
                    if args.get(key) is not None:
                        candidate.metadata[key] = args.pop(key)
                for key in ('schema_equivalences', 'time_variant_conventions', 'global_notes', 'environment_notes'):
                    if args.get(key) is not None:
                        meta[key] = deepcopy(args.pop(key))
                if args:
                    raise ValueError(f'Unknown Catalog metadata keys: {sorted(args)}')
                _validate_meta(meta)
            elif action == 'remove_meta':
                keys = args.get('meta_keys')
                if not isinstance(keys, list) or not keys:
                    raise ValueError('remove_meta requires explicit meta_keys')
                if any(k in {'schema_equivalences', 'time_variant_conventions'} for k in keys) and any(
                    n.raw.get('object', {}).get('physical_variants') for n in candidate.nodes.values()):
                    raise ValueError('Logical variants depend on these identity rules')
                for key in keys:
                    meta.pop(key, None)
            receipt = {'catalog_id': baseline.catalog_id}
        elif kind == 'domain':
            receipt = _domain(candidate, action, args, legacy)
        elif action == 'upsert':
            receipt = _upsert(workspace, candidate, kind, args, legacy)
        elif kind == 'node' and action == 'merge':
            receipt = merge_nodes(candidate, args['target_node_id'], args['source_node_ids'],
                                  identity_note=args.get('identity_note'))
            receipt['merged_node_count'] = len(receipt['merged_node_ids'])
            receipt['field_alias_count'] = len(receipt['field_remap'])
            structural = True
        elif action == 'delete':
            structural = kind == 'node' and resolve_node(candidate, args['node_id']) in candidate.pipeline_subgraphs
            receipt = _delete(candidate, kind, args)
        else:
            raise ValueError(f'Invalid {kind} action: {action}')
        if not legacy:
            receipt = {key: value for key, value in receipt.items() if not isinstance(value, (list, dict))}
            receipt.update(action=action, asset_kind=kind)
        return submit(workspace, baseline, candidate, receipt, structural=structural,
                      index_only=kind == 'domain' and action == 'upsert')
