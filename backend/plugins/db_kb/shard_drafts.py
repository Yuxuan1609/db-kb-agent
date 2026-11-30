"""Idempotent local draft updates without publishing unfinished work."""
from copy import deepcopy
from pathlib import Path

from jsonschema import Draft202012Validator

from .clustering_lab.contracts import contained, read_json, write_json
from .processing_contracts import canonical_hash
from .shard_delivery import is_structural_record, return_schema
from .shard_task_pack import FrozenTasks, pack_input


def _workspace(work):
    from .shard_assembly import Assembly

    work = Path(work).resolve()
    if work.name != 'work' or work.parent.parent.name != 'tasks':
        raise ValueError('Use the assigned tasks/<shard_id>/work directory')
    pack, manifest, bundle, plan = pack_input(work.parents[2])
    sid = work.parent.name
    if manifest.get('worker_layout') != 1 or sid not in manifest['tasks']:
        raise ValueError('Unknown shard workspace')
    run = Assembly(pack)
    return work, pack, sid, plan, run.frozen.template(sid), run


def _rows(reply):
    for name, key in (('nodes', 'node_id'), ('edges', 'edge_id'), ('texts', 'text_id')):
        for row in reply.get(name, []):
            yield name + '/' + row[key], row
    for pid, records in reply.get('pipeline_details', {}).items():
        for lid, row in records.items():
            yield f'pipeline_details/{pid}/{lid}', row


def _draft_errors(reply, plan, template):
    schema = deepcopy(return_schema(plan))
    def allow_todo(value):
        if isinstance(value, dict):
            if 'enum' in value and 'observed' in value['enum']:
                value['enum'].append('TODO')
            for child in value.values():
                allow_todo(child)
        elif isinstance(value, list):
            for child in value:
                allow_todo(child)
    allow_todo(schema)
    errors = [f'{e.json_path}: {e.message}' for e in Draft202012Validator(schema).iter_errors(reply)]
    if errors:
        return errors
    for key in ('plan_id', 'shard_id', 'schema_version'):
        if reply.get(key) != template[key]:
            errors.append(f'Frozen draft identity changed: {key}')
    expected = dict(_rows(template))
    actual_rows = list(_rows(reply))
    actual = dict(actual_rows)
    if len(actual) != len(actual_rows) or actual.keys() != expected.keys():
        errors.append('Draft must retain each frozen receipt identity exactly once')
    for eid, row in actual.items():
        if eid.startswith('edges/') and eid in expected:
            for key in ('kind', 'endpoints', 'transformation_id'):
                if row[key] != expected[eid][key]:
                    errors.append(f'Frozen edge structure changed: {eid}/{key}')
    return errors


def _merge_dict(base, delta):
    result = deepcopy(base)
    for key, value in delta.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_dict(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _document_identity(row):
    subject = deepcopy(row.get('subject'))
    if isinstance(subject, dict) and subject.get('target_type') == 'field' and isinstance(subject.get('target_id'), str):
        subject['target_id'] = subject['target_id'].replace('#field.', '.')
    assertion = row.get('assertion') or {}
    return canonical_hash({**{key: row.get(key) for key in ('source_name', 'unit_id', 'claim_key', 'scope')},
                           'subject': subject,
                           'question_id': assertion.get('question_id'), 'condition_id': assertion.get('condition_id')})


def _checkable_draft(reply):
    checkable = deepcopy(reply)
    for _, row in _rows(checkable):
        if row['status'] == 'TODO':
            row.update(status='insufficient', detail='Draft work remains incomplete', evidence=[], semantic={})
    return checkable


def _validate_increment(pack_or_run, reply):
    from .shard_assembly import Assembly, _check_reply
    from .shard_reads import has_read_range

    run = pack_or_run if isinstance(pack_or_run, Assembly) else Assembly(pack_or_run)
    pack = run.pack
    sid = reply['shard_id']
    task = run.frozen.tasks[sid]
    visible = set(task['owned_node_ids'] + task['readonly_node_ids'])
    template = run.frozen.template(sid)
    checkable = _checkable_draft(reply)
    read_docs = []
    for index, doc in enumerate(checkable.get('documents', [])):
        uid = doc['unit_id']
        if uid not in task['candidate_evidence_unit_ids']:
            raise ValueError(f'Evidence outside shard {sid}: {uid}')
        run.validate_document(doc, index, task, template, visible)
        unit = run.frozen.units[uid]
        expected = {'unit_id': uid, 'plan_id': run.plan['plan_id'], 'text_sha256': unit['text_sha256']}
        req_ranges = task.get('required_evidence_ranges', {}).get(uid)
        if has_read_range(pack, sid, uid, doc.get('char_range'), expected, unit['char_count'], required_ranges=req_ranges):
            read_docs.append(doc)
    checkable['documents'] = read_docs
    _check_reply(run, checkable)


def update_return(work, delta):
    work, pack, _, plan, template, run = _workspace(work)
    original = read_json(contained(work, 'return.json'))
    errors = _draft_errors(original, plan, template)
    if errors:
        raise ValueError('\n'.join(errors))
    if not isinstance(delta, dict):
        raise ValueError('Update must be an object')
    result = deepcopy(original)
    for kind, value in delta.items():
        if kind in ('nodes', 'edges', 'texts', 'documents', 'boundaries') and (
                not isinstance(value, list) or any(not isinstance(row, dict) for row in value)):
            raise ValueError(f'{kind} update must be a list of objects')
        if kind == 'pipeline_details' and not isinstance(value, dict):
            raise ValueError('pipeline_details update must be an object')
        if kind in ('nodes', 'edges', 'texts'):
            key = {'nodes': 'node_id', 'edges': 'edge_id', 'texts': 'text_id'}[kind]
            if not isinstance(value, list):
                raise ValueError(f'{kind} update must be a list')
            indexed = {row[key]: row for row in result[kind]}
            seen = set()
            for row in value:
                identity = row.get(key)
                if identity not in indexed or identity in seen:
                    raise ValueError(f'Unknown or duplicate {kind} update identity: {identity}')
                seen.add(identity)
                indexed[identity] = _merge_dict(indexed[identity], row)
            result[kind] = [indexed[row[key]] for row in result[kind]]
        elif kind == 'documents':
            # Subject and typed condition participate in the same distinction
            # used by global claim grouping. Value changes update that claim.
            for row in value:
                if ('subject' in row and not isinstance(row['subject'], dict)) or (
                        'assertion' in row and not isinstance(row['assertion'], dict)):
                    raise ValueError('Document subject and assertion must be objects')
            indexed = {_document_identity(row): row for row in result[kind]}
            for row in value:
                indexed[_document_identity(row)] = deepcopy(row)
            result[kind] = [indexed[key] for key in sorted(indexed)]
        elif kind == 'boundaries':
            indexed = {canonical_hash(row): row for row in [*result[kind], *value]}
            result[kind] = [indexed[key] for key in sorted(indexed)]
        elif kind == 'pipeline_details':
            result[kind] = _merge_dict(result.get(kind, {}), value)
        else:
            result[kind] = deepcopy(value)
    errors = _draft_errors(result, plan, template)
    if errors:
        raise ValueError('\n'.join(errors))
    _validate_increment(run, result)
    old_hash, new_hash = canonical_hash(original), canonical_hash(result)
    if old_hash != new_hash:
        write_json(contained(work, f'draft_history/{old_hash}.json'), original)
        write_json(contained(work, 'return.json'), result)
    return {'status': 'saved' if old_hash != new_hash else 'unchanged', 'draft_fingerprint': new_hash,
            'remaining_items': sum(row['status'] == 'TODO' for _, row in _rows(result))}


def status_local(work):
    work, pack, sid, plan, template, run = _workspace(work)
    reply = read_json(contained(work, 'return.json'))
    from .shard_assembly import _read_reply, validate_classification_review
    review_errors = []
    review_path = contained(work, 'review.json')
    if review_path.is_file():
        try:
            validate_classification_review(_read_reply(review_path), plan_id=plan['plan_id'], shard_id=sid,
                                           active_shards=run.active_tasks, deferred_shards=run.deferred)
        except (ValueError, OSError) as exc:
            review_errors.append(str(exc))
    errors = _draft_errors(reply, plan, template)
    if errors:
        return {'shard_id': sid, 'structure_errors': errors, 'review_errors': review_errors, 'ready_to_submit': False}
    missing = [identity for identity, row in _rows(reply) if row['status'] == 'TODO']
    insufficient = [identity for identity, row in _rows(reply) if row['status'] == 'insufficient']
    writable = {f'{kind}/{target}' for kind, owners in plan['ownership'].items()
                for target, owner in owners.items() if owner == sid}
    writable.difference_update(f'edges/{eid}' for eid, edge in run.assets.edges.items()
                               if edge.raw.get('lineage_level') == 'pipeline_boundary')
    writable.update(f'pipeline_details/{pid}/{lid}' for pid, rows in reply.get('pipeline_details', {}).items()
                    for lid in rows if not is_structural_record(run.assets.pipeline_subgraphs[pid]['records'][lid]))
    warnings = [identity for identity, row in _rows(reply)
                if identity in writable and row['status'] == 'observed' and not row['semantic'] and row['detail'] not in
                ('Frozen table instance', 'Frozen pipeline boundary', 'Frozen pipeline structure')]
    validation_errors, pending = [], []
    from .shard_assembly import _check_reply
    try:
        if not missing:
            pending = _check_reply(run, reply)['pending']
        else:
            checkable = _checkable_draft(reply)
            # Check completed rows and M3 field/semantic rules now. Remaining TODO
            # work must not hide an already-entered readonly write, invalid field ID,
            # or an unread/cross-version claim.
            _check_reply(run, checkable)
    except (ValueError, KeyError) as exc:
        validation_errors.append(str(exc))
    return {'shard_id': sid, 'structure_errors': [], 'missing_items': missing,
            'insufficient_items': insufficient, 'quality_hints': {'observed_without_increment': warnings},
            'validation_errors': validation_errors, 'pending': pending, 'review_errors': review_errors,
            'ready_to_submit': not missing and not validation_errors and not review_errors,
            'draft_fingerprint': canonical_hash(reply)}
