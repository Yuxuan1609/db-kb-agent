"""Trace static writes through concrete table instances before projecting catalog endpoints."""
from collections import defaultdict, deque
from bisect import bisect_left
import hashlib

from .clustering_lab.sql_writes import static_writes
from .engine import normalize_table_identifier
from .processing_contracts import stable_id


def _physical(name):
    return '.'.join(part.strip('"`').casefold() for part in name.split('.'))


def record_writes(hops, overwrites, rel_path, raw, text):
    version = 'src_' + hashlib.sha256(raw).hexdigest()[:24]
    # Match the LF-normalized coordinates used by frozen evidence units.
    for step in static_writes('\n'.join(text.splitlines())):
        target = _physical(step['physical_target'])
        if step['full_overwrite'] and not any(_physical(n) == target for n in step['physical_reads']):
            overwrites[(version, target)].add(step['offsets'][0])
        for raw_source in step['physical_reads']:
            source = _physical(raw_source)
            if source == target:
                continue
            key = stable_id('hop', [version, step['offsets'], source, target])
            if key not in hops:
                hops[key] = {'from_table': source, 'to_table': target, 'source_version_id': version,
                             'rel_path': rel_path, 'lines': [step['start_line'], step['end_line']],
                             'offsets': step['offsets']}


def trace_paths(hops, active_targets, pruned, inventory, folded_edges, overwrites):
    """Keep one reproducible witness per endpoint pair and all direct hops for reinspection."""
    incoming = defaultdict(list)
    instances = defaultdict(set)
    canonical = {}
    barriers = {key: sorted(offsets) for key, offsets in overwrites.items()}
    for hid, hop in sorted(hops.items()):
        source, target = hop['from_table'], hop['to_table']
        incoming[target].append(hid)
        for physical in (source, target):
            if physical not in canonical:
                canonical[physical] = normalize_table_identifier(physical)['canonical']
            instances[canonical[physical]].add(physical)
    paths, edges, upstreams = [], [], {}
    for target in sorted(active_targets):
        witnesses = {}
        pending = deque((hid, ()) for t in sorted(instances[target]) for hid in incoming[t])
        visited = set()
        while pending:
            hid, downstream = pending.popleft()
            if hid in visited:
                continue
            visited.add(hid)
            hop = hops[hid]
            physical = hop['from_table']
            source = canonical[physical]
            chain = (hid, *downstream)
            if source not in pruned:
                if source in inventory and source != target:
                    witnesses.setdefault(source, chain)
                continue
            resets = barriers.get((hop['source_version_id'], physical), ())
            preceding = bisect_left(resets, hop['offsets'][0])
            last_overwrite = resets[preceding - 1] if preceding else -1
            for previous in incoming[physical]:
                producer = hops[previous]
                if producer['source_version_id'] == hop['source_version_id']:
                    if not last_overwrite <= producer['offsets'][0] < hop['offsets'][0]:
                        continue
                elif preceding or '.' not in physical or '{' in physical or '$' in physical:
                    # A foreign writer after a local full replacement would need explicit
                    # scheduling evidence. Dynamic and unqualified names also need binding.
                    continue
                pending.append((previous, chain))
        upstreams[target] = sorted(witnesses)
        for source, chain in sorted(witnesses.items()):
            paths.append({'from_table': source, 'to_table': target, 'hop_ids': list(chain)})
            edges.append({'from_table': source, 'to_table': target, 'via_compressed_tables':
                          sorted({canonical[hops[hid]['to_table']] for hid in chain[:-1]})})
    supported = {(p['from_table'], p['to_table']) for p in paths}
    unresolved = [e for e in folded_edges if (e['from_table'], e['to_table']) not in supported]
    return upstreams, edges, {'schema_version': 1, 'hops': hops, 'paths': paths, 'unresolved': unresolved}
