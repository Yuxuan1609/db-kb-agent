"""Receipt-backed reads of exact frozen Unicode ranges, with no gap filling."""
import hashlib
import uuid

from .clustering_lab.contracts import contained, file_hash, read_json, write_json
from .processing_contracts import canonical_hash


def merge_ranges(ranges):
    merged = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(hi, merged[-1][1])
        else:
            merged.append([lo, hi])
    return merged


def _valid_range(span, length):
    return (isinstance(span, list) and len(span) == 2 and all(type(x) is int for x in span)
            and 0 <= span[0] < span[1] <= length)


def recorded_ranges(pack, sid, uid, expected, length):
    whole = contained(pack, f'reads/{sid}/{uid}.json')
    if whole.is_file():
        if read_json(whole) != expected:
            raise ValueError(f'Invalid whole-unit receipt: {uid}')
        return [[0, length]]
    ranges = []
    for kind in ('pages', 'ranges'):
        folder = contained(pack, f'reads/{sid}/{kind}/{uid}')
        if not folder.exists():
            continue
        for path in sorted(folder.glob('*.json')):
            receipt = read_json(contained(pack, path.relative_to(pack).as_posix()))
            span = receipt.get('char_range')
            if not _valid_range(span, length) or receipt != {**expected, 'char_range': span}:
                raise ValueError(f'Invalid range receipt: {uid}/{path.name}')
            if kind == 'pages':
                page = int(path.stem)
                if page < 1 or span != [(page - 1) * 12000, min(page * 12000, length)]:
                    raise ValueError(f'Invalid page receipt: {uid}/{path.name}')
            elif path.stem != f'{span[0]}-{span[1]}':
                raise ValueError(f'Invalid range receipt filename: {uid}/{path.name}')
            ranges.append(span)
    return merge_ranges(ranges)


def has_read_range(pack, sid, uid, span, expected, length, *, required_ranges=None):
    check_span = [0, length] if span is None else span
    if not _valid_range(check_span, length):
        raise ValueError(f'Invalid citation range: {uid}')
    read_spans = recorded_ranges(pack, sid, uid, expected, length)
    if any(lo <= check_span[0] and check_span[1] <= hi for lo, hi in read_spans):
        return True
    if required_ranges:
        all_required_read = all(
            any(lo <= r_lo and r_hi <= hi for lo, hi in read_spans)
            for r_lo, r_hi in required_ranges
        )
        if all_required_read:
            if span is None or check_span == [0, length]:
                return True
            overlaps = [
                [max(check_span[0], r_lo), min(check_span[1], r_hi)]
                for r_lo, r_hi in required_ranges
                if max(check_span[0], r_lo) < min(check_span[1], r_hi)
            ]
            if overlaps and all(
                any(lo <= o_lo and o_hi <= hi for lo, hi in read_spans)
                for o_lo, o_hi in overlaps
            ):
                return True
    return False


def serve_ranges(pack, sid, requests):
    from .shard_task_pack import pack_input

    pack, manifest, bundle, plan = pack_input(pack)
    if sid not in manifest['tasks']:
        raise ValueError(f'Unknown shard: {sid}')
    context = read_json(contained(pack, f'tasks/{sid}/context.json'))
    if canonical_hash(context) != manifest['tasks'][sid]['context_hash']:
        raise ValueError('Task context changed')
    catalog = contained(bundle, plan['candidate_catalog'])
    if not isinstance(requests, list) or any(not isinstance(request, dict) for request in requests):
        raise ValueError('Range requests must be a list of objects')
    served = []
    for request in requests:
        if set(request) != {'unit_id', 'char_range'}:
            raise ValueError('Range request requires unit_id and char_range only')
        uid, span = request['unit_id'], request['char_range']
        if not isinstance(uid, str) or uid not in context['evidence']:
            raise ValueError(f'Unit outside shard evidence scope: {uid}')
        meta = context['evidence'][uid]
        data = contained(catalog, meta['text_path']).read_bytes()
        if (hashlib.sha256(data).hexdigest() != meta['text_sha256']
                or file_hash(contained(catalog, meta['snapshot_path'])) != meta['sha256']):
            raise ValueError(f'Frozen evidence changed: {uid}')
        text = data.decode('utf-8')
        if not _valid_range(span, len(text)):
            raise ValueError(f'Range outside evidence unit: {uid}')
        served.append({'unit_id': uid, 'citation': {'unit_id': uid, 'char_range': list(span)},
                       'source_version_id': meta['source_version_id'],
                       'original_paths': meta['rel_paths'], 'locator': meta['locator'],
                       'char_range': span, 'text': text[span[0]:span[1]]})
    # No receipts are written if any request fails validation.
    for item in served:
        uid, (lo, hi) = item['unit_id'], item['char_range']
        write_json(contained(pack, f'reads/{sid}/ranges/{uid}/{lo}-{hi}.json'),
                   {'plan_id': plan['plan_id'], 'unit_id': uid,
                    'text_sha256': context['evidence'][uid]['text_sha256'], 'char_range': [lo, hi]})
    record_read_event(pack, sid, plan['plan_id'], served, mode='range')
    return served


def record_read_event(pack, sid, plan_id, served, *, mode):
    rows = []
    for item in served:
        start = item.get('char_range', [(item.get('page') or 1) * 12000 - 12000])[0]
        rows.append({'unit_id': item['unit_id'], 'char_range': [start, start + len(item['text'])]})
    write_json(contained(pack, f'reads/{sid}/events/{uuid.uuid4().hex}.json'),
               {'plan_id': plan_id, 'mode': mode, 'ranges': rows})


def reading_metrics(pack, sid):
    from .shard_queries import task_context

    pack, _, plan, context = task_context(pack, sid)
    task = next(t for t in plan['tasks'] if t['shard_id'] == sid)
    actual = 0
    for uid, unit in context['evidence'].items():
        expected = {'plan_id': plan['plan_id'], 'unit_id': uid, 'text_sha256': unit['text_sha256']}
        actual += sum(hi - lo for lo, hi in recorded_ranges(pack, sid, uid, expected, unit['char_count']))
    delivered, pages, events = 0, 0, 0
    folder = contained(pack, f'reads/{sid}/events')
    for path in sorted(folder.glob('*.json')) if folder.exists() else []:
        record = read_json(path)
        if record.get('plan_id') != plan['plan_id']:
            raise ValueError('Reading event belongs to a different plan')
        chars = sum(hi - lo for lo, hi in (row['char_range'] for row in record['ranges']))
        delivered += chars
        pages += chars if record['mode'] == 'page' else 0
        events += 1
    planned = task.get('planned_range_chars')
    return {'planned_range_chars': planned, 'actual_unique_chars': actual,
            'delivered_chars': delivered, 'repeated_delivery_chars': max(0, delivered - actual),
            'page_delivered_chars': pages, 'read_events': events,
            'delivery_over_plan': delivered / planned if planned else None,
            'whole_unit_fallback_count': task.get('workload', {}).get('whole_unit_fallback_count', 0),
            'semantic_work_items': sum(not row.get('structural', False) for row in context.get('work_items', []))}
