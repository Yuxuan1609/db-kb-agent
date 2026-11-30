"""Shared structural evidence used by the D1/D2 diagnostics."""
from collections import defaultdict
from ..flow_structure import dispersed_consumers


def produced_hubs(view, config):
    floor = config.get('dataflow_graph_clarity', {}).get('thresholds', {}).get('produced_hub_reader_floor', 8)
    writes = defaultdict(set)
    core = set(view['all_core_lids'])
    for lid in core:
        for fid in view['profiles_by_lid'][lid]['written_by_family_ids']:
            writes[fid].add(lid)
    return {lid for lid, p in view['profiles_by_lid'].items()
            if lid in core and p['written_by_family_ids'] and len(p['external_reader_family_ids']) >= floor
            and (len(p['core_downstream_node_ids']) >= 2 or
                 dispersed_consumers(lid, p['external_reader_family_ids'], writes, core))}


def stage_handoffs(view, config):
    """Recognize narrow, one-way table or macro pipeline handoffs between stages."""
    owners = view['owners_by_lid']
    profiles = view['profiles_by_lid']
    sizes = {s['shard_id']: len(s['active_core_member_ids']) for s in view['shards']}
    shard_chars = {s['shard_id']: s.get('total_evidence_chars', 0) for s in view['shards']}
    soft_cfg = config.get('size_and_duplication_soft_metrics', {})
    limit = soft_cfg.get('per_shard_active_core_tables', {}).get('max_comfort', 15)
    max_chr = soft_cfg.get('per_shard_evidence_chars', {}).get('max_comfort', 120000)
    crossing = defaultdict(set)
    graph = defaultdict(set)
    for edge in view['directed_lineage_edges']:
        u, v = edge['from_logical_node_id'], edge['to_logical_node_id']
        for a in owners.get(u, ()):
            for b in owners.get(v, ()):
                if a != b:
                    crossing[a, b].add(u)
                    graph[a].add(b)
    reachable = {}
    for sid in sizes:
        seen, todo = set(), list(graph[sid])
        while todo:
            other = todo.pop()
            if other not in seen:
                seen.add(other)
                todo.extend(graph[other] - seen)
        reachable[sid] = seen
    handoffs = set()
    file_targets = defaultdict(set)
    for lu in view['lu_by_id'].values():
        if lu['unit_type'] == 'table_transformation':
            file_targets[lu['source_version_id']].update(n for n in lu['write_node_ids'] if n in owners)
    for step in view['intra_file_step_edges']:
        via = step.get('via_logical_node_id')
        if via not in profiles:
            continue
        if len(file_targets[step['source_version_id']]) <= limit:
            continue
        downstream = view['lu_by_id'][step['to_logical_unit_id']]['write_node_ids']
        for a in owners.get(via, ()):
            for lid in downstream:
                for b in owners.get(lid, ()):
                    width = len(crossing[a, b])
                    if (a != b and a not in reachable[b] and via in crossing[a, b]
                            and width <= max(1, min(sizes[a], sizes[b]) // 2)):
                        handoffs.add((step['from_logical_unit_id'], step['to_logical_unit_id'], via, a, b))
    # Also recognize one-way macro pipeline boundary handoffs (no cycle between shards)
    for edge in view['directed_lineage_edges']:
        if not edge.get('is_core_to_core'):
            continue
        u, v = edge['from_logical_node_id'], edge['to_logical_node_id']
        p_u, p_v = profiles.get(u, {}), profiles.get(v, {})
        if p_u.get('object_kind') != 'temp_pipeline' and p_v.get('object_kind') != 'temp_pipeline':
            continue
        is_shared_sink = len(p_v.get('written_by_family_ids', ())) > 1 or len(p_v.get('core_upstream_node_ids', ())) >= 2
        for a in owners.get(u, ()):
            for b in owners.get(v, ()):
                if a == b or a in reachable.get(b, set()):
                    continue
                is_workload_split = (shard_chars.get(a, 0) + shard_chars.get(b, 0)) > max_chr
                if is_shared_sink or is_workload_split:
                    handoffs.add((f"pipe_src:{u}", f"pipe_dst:{v}", u, a, b))
    return handoffs
