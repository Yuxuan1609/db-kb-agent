"""Register addressable SQL evidence and select work without expanding whole script families."""
from collections import defaultdict
import hashlib
import re

from .clustering_lab.sql_writes import static_writes
from .probes import decode_bytes_auto
from .processing_contracts import stable_id
from .physical_lineage import _physical


def bind_required_consumers(evidence, policy):
    """Bind explicit material paths to consumer TextAssets in this exact source inventory."""
    bindings = (policy or {}).get('required_consumers', {})
    if not isinstance(bindings, dict):
        raise ValueError('required_consumers must map original paths to lists of consumer paths')
    by_path = defaultdict(set)
    for unit in evidence['units']:
        for path in unit['rel_paths']:
            by_path[path].update(unit['text_ids'])
    documents = evidence.get('document_manifest', {}).get('paths', {})
    consumers = {}
    for path, targets in bindings.items():
        if path not in by_path or not isinstance(targets, list):
            raise ValueError(f'Unknown material path or invalid required_consumers for {path}')
        ids = set()
        for target in targets:
            if not isinstance(target, str) or target == path or target not in by_path:
                raise ValueError(f'Unknown or circular required consumer for {path}: {target}')
            ids.update([documents[target]['text_id']] if target in documents else by_path[target])
        consumers[path] = sorted(ids)
    for unit in evidence['units']:
        paths = [p for p in unit['rel_paths'] if p in consumers]
        if paths:
            unit['required_consumer_text_ids'] = sorted({tid for p in paths for tid in consumers[p]})
            remaining = set(unit['rel_paths']) - set(paths)
            unit['unrestricted_text_ids'] = sorted({tid for p in remaining for tid in
                                                    ([documents[p]['text_id']] if p in documents else by_path[p])})


def _position(text, offset, locator):
    line = text.count('\n', 0, offset)
    column = offset - text.rfind('\n', 0, offset) - 1
    if not line:
        column += locator.get('columns', [0])[0]
    return locator['lines'][0] + line, column


def register_steps(catalog, evidence, hydrated):
    """Keep natural units for replay. A routine's individual writes have their own M0 locators."""
    metadata = {u['unit_id']: u for u in evidence['units']}
    sources = {s['source_version_id']: s for s in evidence['sources']}
    source_lines = {}
    children = []
    for unit in hydrated:
        if unit['kind'] != 'sql_statement' or 'statement_index' not in unit['locator']:
            continue
        uid, text, loc = unit['unit_id'], unit['text'], unit['locator']
        steps = static_writes(text)
        unit['sql_steps'] = metadata[uid]['sql_steps'] = []
        sid = unit['source_version_id']
        if steps and sid not in source_lines:
            raw, _ = decode_bytes_auto((catalog / sources[sid]['snapshot_path']).read_bytes())
            positions, offset = [], 0
            for original_line in raw.splitlines():
                positions.append(offset)
                offset += len(original_line) + 1
            source_lines[sid] = positions
        for index, op in enumerate(steps, 1):
            start, stop = op['offsets']
            line, col = _position(text, start, loc)
            end_line, end_col = _position(text, stop, loc)
            position = {'lines': [line, end_line], 'columns': [col, end_col],
                        'statement_index': loc['statement_index'], 'write_index': index}
            step_id = stable_id('step', [unit['source_version_id'], position])
            ref = uid
            if len(steps) > 1 or op['routine_index'] is not None:
                ref = stable_id('unit', [unit['source_version_id'], position])
                body = text[start:stop]
                data = body.encode('utf-8')
                path = f'sources/processing/units/{ref}.txt'
                (catalog / path).write_bytes(data)
                row = {k: unit[k] for k in ('source_version_id', 'rel_path', 'rel_paths', 'format', 'text_id', 'text_ids')}
                row.update(unit_id=ref, kind='sql_step', locator=position, text_path=path,
                           text_sha256=hashlib.sha256(data).hexdigest(), char_count=len(body),
                           title=f"{op['op_type']} {op['physical_target']}",
                           target_tables=sorted({op['target'], *op['reads']}), parent_unit_id=uid)
            record = {**op, 'step_id': step_id, 'evidence_unit_id': ref,
                      'locator': position, 'start_line': line, 'end_line': end_line,
                      'source_offsets': [source_lines[sid][line - 1] + col, source_lines[sid][end_line - 1] + end_col]}
            unit['sql_steps'].append(record)
            if ref != uid:
                row['sql_step'] = record
                children.append({**row, 'text': body})
                evidence['units'].append(row)
    evidence['sql_step_index_version'] = 1
    hydrated.extend(children)


def index_edge_paths(lineage, units):
    """Join each physical hop to its exact source version, span, read and write."""
    lookup = defaultdict(set)
    for uid, unit in units.items():
        for step in unit.get('sql_steps', ()):
            for source in step['physical_reads']:
                key = (unit['source_version_id'], tuple(step['source_offsets']),
                       _physical(source), _physical(step['physical_target']))
                lookup[key].add(step['evidence_unit_id'])
    hops = {}
    for key, hop in lineage.get('hops', {}).items():
        identity = (hop['source_version_id'], tuple(hop['offsets']), hop['from_table'].casefold(), hop['to_table'].casefold())
        hops[key] = {**hop, 'evidence_unit_ids': sorted(lookup.get(identity, ()))}
    paths = defaultdict(list)
    for row in lineage.get('paths', []):
        paths[row['from_table'], row['to_table']].append(row['hop_ids'])
    return hops, paths


def equivalent_primary_steps(reasons, units):
    """Share one reading of identical bytes, never a receipt across source versions."""
    groups = defaultdict(list)
    for uid, why in reasons.items():
        u = units[uid]
        steps = [u['sql_step']] if 'sql_step' in u else u.get('sql_steps', [])
        if len(steps) != 1 or len(u['text_ids']) != 1:
            continue
        op = steps[0]
        # Legacy family names abstract dates. Keep distinct dated paths,
        # physical instances and repeated occurrences in one script separate.
        dates = {token for path in u['rel_paths'] for token in
                 re.findall(r'20\d{6}|20\d{4}|(?<!\d)\d{1,2}月份?|20\d\d[-./年]\d{1,2}(?:[-./月]\d{1,2})?', path)}
        loc = op['locator']
        key = (u['text_ids'][0], u['text_sha256'], loc['statement_index'], loc['write_index'],
               op['op_type'], op['physical_target'], tuple(op['physical_reads']), tuple(sorted(dates)), tuple(why))
        groups[key].append(uid)
    alternatives = {}
    for ids in groups.values():
        if len(ids) < 2 or len({units[uid]['source_version_id'] for uid in ids}) != len(ids):
            continue
        first, *others = sorted(ids, key=lambda uid: (units[uid]['rel_path'], uid))
        for uid in others:
            alternatives[uid] = first
            del reasons[uid]
    return alternatives


def route_worklist(task, names, units, scores, children, assets, required):
    """Scope mandatory work by assets and original type; all other candidates remain searchable."""
    owned = {names[n] for n in task['owned_node_ids']}
    core = {names[n] for n in task['core_node_ids']}
    text_ids = set(task['owned_text_ids'])
    reasons = defaultdict(set)
    script_evidence = defaultdict(list)
    for uid in required:
        scores.setdefault(uid, 0)
        reasons[uid].add('confirmed_consumer')
    for uid in sorted(scores):
        unit = units[uid]
        if 'required_consumer_text_ids' in unit and not text_ids.intersection(unit['unrestricted_text_ids']):
            continue
        steps = unit.get('sql_steps', [])
        texts = set(unit.get('text_ids', ())) & text_ids
        if unit['kind'] != 'sql_statement':
            if texts:
                reasons[uid].add('owned_document')
            if core.intersection(unit.get('target_tables', ())):
                reasons[uid].add('mentions_core')
            continue
        for step in steps:
            ref = step['evidence_unit_id']
            if ref in children:
                scores[ref] = scores[uid]
            if step['target'] in owned:
                reasons[ref].add('writes_owned_table')
            if core.intersection(step['reads']):
                reasons[ref].add('reads_core_table')
        facts = unit.get('sql_structure', {})
        readonly_query = facts.get('status') == 'complete' and facts.get('query_blocks') and not facts.get('writes')
        if not steps and not readonly_query and owned.intersection(unit.get('target_tables', ())):
            reasons[uid].add('mentions_owned_table')
        for tid in texts:
            script_evidence[tid].extend(step['evidence_unit_id'] for step in steps)
            if not steps:
                script_evidence[tid].append(uid)
    # A script with no table evidence still needs an entry point for its owner.
    # Other statements/versions remain available on demand for specific claims.
    for tid in sorted(text_ids):
        if assets.texts[tid].raw['kind'] == 'script':
            refs = script_evidence[tid]
            if refs and not any(r in reasons for r in refs):
                reasons[refs[0]].add('owned_script_entry')
    return {uid: sorted(rs) for uid, rs in sorted(reasons.items())}
