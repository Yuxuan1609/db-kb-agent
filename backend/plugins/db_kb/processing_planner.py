"""Project accepted clusters into asset ownership and bounded reading plans.

Business domains are deliberately absent. Asset IDs determine write ownership;
candidate evidence can be shared, while every text asset has one writing task.
Budgets are measured in characters, not estimated or actual model tokens.
"""
from __future__ import annotations

from collections import defaultdict
import heapq
import json
from typing import Any

from .asset_model import KnowledgeAssets, _resolve_basis
from .processing_contracts import stable_id
from .topology_layout import compute_topology_layout


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _table_name(node) -> str:
    return node.raw.get("object", {}).get("fully_qualified_name") or node.node_id


def _topology(assets: KnowledgeAssets) -> tuple[dict, dict[str, int]]:
    stages = {
        nid: (node.raw.get("position") or {}).get("stage", "unknown")
        for nid, node in assets.nodes.items()
    }
    lineage = [(e.raw["from_node_id"], e.raw["to_node_id"])
               for e in assets.edges.values() if e.raw["kind"] == "lineage"]
    associations = [e.raw["node_ids"] for e in assets.edges.values() if e.raw["kind"] == "association"]
    result = compute_topology_layout(stages, lineage, associations)
    order = {nid: i for i, nid in enumerate(n for row in result.layers for n in row)}
    # Only lineage SCCs are shared reachability units. Association groups do not
    # turn their members into interchangeable ancestors or descendants.
    group_of = {n: meta["group_id"] if meta["group_kind"] == "lineage_scc" else "node:" + n
                for n, meta in result.nodes.items()}
    members, successors = defaultdict(set), defaultdict(set)
    for nid, group in group_of.items():
        members[group].add(nid)
    for a, b in lineage:
        if group_of[a] != group_of[b]:
            successors[group_of[a]].add(group_of[b])
    terminal_nodes, terminal_cycles = {}, {}
    for group in sorted(members, key=lambda g: min(order[n] for n in members[g]), reverse=True):
        children = successors[group]
        if children:
            terminal_nodes[group] = set().union(*(terminal_nodes[g] for g in children))
            terminal_cycles[group] = set().union(*(terminal_cycles[g] for g in children))
        elif any(result.nodes[n]["in_cycle"] for n in members[group]):
            terminal_nodes[group], terminal_cycles[group] = set(), {group}
        else:
            terminal_nodes[group], terminal_cycles[group] = set(members[group]), set()
    hints = {}
    for row in result.layers:
        for row_index, nid in enumerate(row):
            meta, group = result.nodes[nid], group_of[nid]
            source = meta["layout_source"]
            if source is None:
                raw = assets.nodes[nid].raw
                position = raw.get("position") or {}
                basis, _ = _resolve_basis(position if "basis" in position else raw)
                source = f"stage_{basis}" if stages[nid] != "unknown" else "fallback_unknown"
            children = successors[group]
            downstream = set().union(*(terminal_nodes[g] for g in children)) if children else set()
            # Include the starting closed SCC as a terminal cycle indication,
            # but never describe its members as terminal result tables.
            cycles = terminal_cycles[group]
            hints[nid] = {
                "topo_layer": meta["layer_index"], "order_in_layer": row_index,
                "layout_source": source, "in_cycle_scc": meta["in_cycle"],
                "scc_group_id": group if meta["group_kind"] == "lineage_scc" else None,
                "cycle_peers": sorted(_table_name(assets.nodes[n]) for n in members[group] - {nid})
                if meta["in_cycle"] else [],
                "was_right_shifted_source": result.analysis[nid]["was_right_shifted_source"],
                "downstream_terminal_tables": sorted(_table_name(assets.nodes[n]) for n in downstream),
                "terminal_scc_ids": sorted(cycles),
            }
    return hints, order


def _candidate_scores(assets, corpus_plan, units, names) -> dict[str, dict[str, int]]:
    candidates = {nid: {} for nid in assets.nodes}
    table_to_clusters = defaultdict(set)
    for cluster in corpus_plan.get("table_clusters", []):
        for table in cluster["core_produced_tables"]:
            table_to_clusters[table].add(cluster["cluster_id"])
    route_clusters = defaultdict(set)
    for route in corpus_plan.get("document_routing", []):
        for match in route["matched_clusters"]:
            route_clusters[(route["rel_path"], route.get("sheet_name"))].add(match["cluster_id"])
    for nid, node in assets.nodes.items():
        name = names[nid]
        entry = corpus_plan.get("tables", {}).get(name, {})
        family_ids = set(entry.get("written_by_families", [])) | set(entry.get("read_by_families", []))
        family_files = {path for fid in family_ids
                        for path in corpus_plan.get("script_families", {}).get(fid, {}).get("files", [])}
        cited = {e["unit_id"] for e in node.raw.get("evidence", []) if e.get("unit_id")}
        for uid, unit in units.items():
            paths = set(unit.get("rel_paths", [])) | {unit.get("rel_path", "")}
            route_ids = set().union(*(route_clusters[(p, unit.get("locator", {}).get("sheet_name"))]
                                      | route_clusters[(p, None)] for p in paths))
            if uid in cited:
                candidates[nid][uid] = 0
            elif name in unit.get("target_tables", []) or nid in unit.get("target_node_ids", []):
                candidates[nid][uid] = 1
            elif paths & family_files:
                candidates[nid][uid] = 2
            elif route_ids & table_to_clusters[name]:
                candidates[nid][uid] = 3
    for edge in assets.edges.values():
        cited = {e["unit_id"] for e in edge.raw.get("evidence", []) if e.get("unit_id") in units}
        for nid in edge.endpoints:
            for uid in cited:
                candidates[nid][uid] = 0
    return candidates


def _asset_summaries(task, assets, names) -> list[dict]:
    summaries = [
        {"kind": "node", "id": nid, "table": names[nid], "field_count": len(assets.nodes[nid].raw.get("fields", []))}
        for nid in task["owned_node_ids"]
    ]
    summaries.extend({"kind": "edge", "id": eid, "endpoints": sorted(assets.edges[eid].endpoints)}
                     for eid in task["owned_edge_ids"])
    summaries.extend({"kind": "text", "id": tid, "title": assets.texts[tid].raw.get("title", tid)}
                     for tid in task["owned_text_ids"])
    return summaries


def _context_plan(task, assets, names, units, scores, max_context_chars, reserved_chars, reasons=None):
    usable = max_context_chars - reserved_chars
    ordered = sorted(scores, key=lambda uid: (scores[uid], uid))
    worklist = ordered if reasons is None else [uid for uid in ordered if uid in reasons]
    initial = {"assets": _asset_summaries(task, assets, names), "evidence": []}
    asset_reads_required = _json_chars(initial) > usable
    if asset_reads_required:
        # The complete ownership is in the task manifest. Asset details can be
        # read separately; do not let a giant structural summary consume all
        # evidence capacity or pretend it was fully supplied to the model.
        initial["assets"] = []
    consumed = dict.fromkeys(worklist, 0)
    for uid in worklist:
        unit = units[uid]
        record = {"unit_id": uid, "source_version_id": unit["source_version_id"],
                  "locator": unit["locator"], "offset": 0, "text": ""}
        initial["evidence"].append(record)
        if _json_chars(initial) > usable:
            initial["evidence"].pop()
            continue
        text = unit["text"]
        low, high = 0, min(len(text), max(256, usable // 4))
        while low < high:
            middle = (low + high + 1) // 2
            record["text"] = text[:middle]
            if _json_chars(initial) <= usable:
                low = middle
            else:
                high = middle - 1
        record["text"] = text[:low]
        if not low and text:
            initial["evidence"].pop()
        consumed[uid] = low
    stages, stage, chars = [], [], 0
    # Response metadata is covered by reserved_chars; stage content itself is
    # bounded by usable and the evidence reader accepts these exact ranges.
    for uid in worklist:
        offset, length = consumed[uid], len(units[uid]["text"])
        while offset < length:
            take = min(usable - chars, length - offset, 64000)
            stage.append({"unit_id": uid, "offset": offset, "max_chars": take})
            chars += take
            offset += take
            if chars == usable:
                stages.append({"stage_index": len(stages) + 1, "requests": stage, "content_chars": chars})
                stage, chars = [], 0
    if stage:
        stages.append({"stage_index": len(stages) + 1, "requests": stage, "content_chars": chars})
    task.update(
        candidate_evidence_unit_ids=ordered,
        evidence_candidates=[{"unit_id": uid, "priority": scores[uid], "char_count": len(units[uid]["text"]),
                              "text_path": units[uid].get("text_path")} for uid in ordered],
        initial_context=initial, initial_context_chars=_json_chars(initial),
        context_limit_chars=max_context_chars, reserved_chars=reserved_chars,
        asset_reads_required=asset_reads_required, reading_stages=stages,
        workload={"measure": "characters", "evidence_chars": sum(len(units[uid]["text"]) for uid in ordered),
                  "structure_estimate_chars": sum(240 + 80 * len(assets.nodes[n].raw.get("fields", [])) for n in task["owned_node_ids"])
                  + 160 * len(task["owned_edge_ids"]),
                  "requires_staged_reading": bool(stages) or asset_reads_required},
    )
    if reasons is not None:
        task['primary_evidence_unit_ids'] = worklist
        task['primary_reasons'] = reasons
        budget = task['workload']
        all_ids = set(ordered)
        budget['evidence_chars'] = sum(len(units[uid]['text']) for uid in ordered if units[uid].get('parent_unit_id') not in all_ids)
        budget['primary_chars'] = sum(len(units[uid]['text']) for uid in worklist if units[uid].get('parent_unit_id') not in reasons)
        budget['on_demand_chars'] = budget['evidence_chars'] - budget['primary_chars']


def build_processing_tasks(
    assets: KnowledgeAssets, corpus_plan: dict, evidence_units: list[dict], *,
    max_shard_tables: int = 12, max_context_chars: int = 24000, reserved_chars: int = 4000,
    clustering_result: dict | None = None, max_execution_shards: int = 50, step_worklists: bool = False,
    inherited_plan: dict | None = None,
    macro_partition: bool = False, noncore_owner_overrides: dict | None = None,
    text_owner_overrides: dict | None = None,
) -> dict:
    """Return a serializable task/ownership plan, without mutating any assets.

    ``evidence_units`` carry hydrated full ``text`` for planning only. The
    returned manifest contains bounded initial excerpts plus complete read
    ranges; complete content remains in the catalog's evidence store. Neither
    max_shard_tables (diagnostic only) nor context size changes cluster membership.
    """
    if macro_partition and inherited_plan is not None:
        raise ValueError('A fresh macro partition cannot inherit a physical partition')
    if type(macro_partition) is not bool:
        raise ValueError('macro_partition must be boolean')
    if text_owner_overrides is not None and (not isinstance(text_owner_overrides, dict)
            or set(text_owner_overrides)-assets.texts.keys()):
        raise ValueError('Text owner overrides contain unknown assets')
    if noncore_owner_overrides is not None and not isinstance(noncore_owner_overrides, dict):
        raise ValueError('Noncore owner overrides must be a mapping')
    if isinstance(max_shard_tables, bool) or not isinstance(max_shard_tables, int) or max_shard_tables < 1:
        raise ValueError("max_shard_tables must be a positive integer")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (max_context_chars, reserved_chars)):
        raise ValueError("Context limits must be integer character counts")
    if reserved_chars < 0 or max_context_chars - reserved_chars < 256:
        raise ValueError("Context budget must leave at least 256 characters after reserve")
    units = {}
    for unit in evidence_units:
        uid = unit["unit_id"]
        if uid in units:
            raise ValueError(f"Duplicate evidence unit ID: {uid}")
        if not isinstance(unit.get("text"), str):
            raise ValueError(f"Evidence unit must include hydrated text: {uid}")
        units[uid] = unit
    # New write slices share their parent's source and TextAssets. Ownership
    # and partition scores must not double-count both representations.
    children = {uid: unit for uid, unit in units.items() if unit.get('kind') == 'sql_step'}
    original_units = units
    units = {uid: unit for uid, unit in units.items() if uid not in children}
    hints, order = _topology(assets)
    names = {nid: _table_name(node) for nid, node in assets.nodes.items()}
    candidates = _candidate_scores(assets, corpus_plan, units, names)
    by_name = {name: nid for nid, name in names.items()}
    clusters = clustering_result["clusters"] if clustering_result is not None else [
        {"cluster_id": stable_id("cluster", sorted(by_name[t] for t in c["core_produced_tables"])),
         "member_ids": sorted(by_name[t] for t in c["core_produced_tables"]),
         "rationale": "Preserve supplied corpus cluster; no budget subdivision."}
        for c in corpus_plan.get("table_clusters", [])]
    tasks, ownership = [], {"nodes": {}, "edges": {}, "texts": {}}
    pipeline_ids = set(assets.pipeline_subgraphs)
    physical_ids = set(assets.nodes) - pipeline_ids
    routed_units = {}

    def add_task(shard_id, kind, nodes, *, core=(), rationale=""):
        task = {"shard_id": shard_id, "kind": kind, "owned_node_ids": sorted(nodes),
                "core_node_ids": sorted(core), "owned_edge_ids": [], "owned_text_ids": [],
                "readonly_text_ids": [], "clustering_rationale": rationale}
        tasks.append(task)
        ownership["nodes"].update((n, shard_id) for n in nodes)
        return task

    for cluster in sorted(clusters, key=lambda c: c['cluster_id']):
        members = cluster['member_ids']
        if not members or len(members) != len(set(members)) or set(members) - assets.nodes.keys() or set(members) & ownership['nodes'].keys():
            raise ValueError('Invalid or overlapping cluster members')
        add_task(cluster['cluster_id'], 'tables', members, core=members, rationale=cluster.get('rationale', ''))
        routed_units[cluster['cluster_id']] = set(cluster.get('routing_evidence_unit_ids', []))
        if routed_units[cluster['cluster_id']] - units.keys():
            raise ValueError('Cluster routes unknown evidence')
    if inherited_plan is not None:
        from .pipeline_planning import inherited_tasks
        tasks = inherited_tasks(assets, inherited_plan, clusters)
        ownership['nodes'] = {nid: task['shard_id'] for task in tasks for nid in task['owned_node_ids']}
    expected = {by_name[t] for t in corpus_plan.get('table_lifecycle', {}).get('core_produced', [])}
    if macro_partition:
        expected |= pipeline_ids
    if expected and {nid for task in tasks for nid in task['core_node_ids']} != expected:
        raise ValueError('Cluster membership must partition the core tables')
    # Attach external/dependency nodes to a nearest core owner. Sharing a source
    # never merges the core groups; other consumers receive read-only references.
    adjacency = defaultdict(set)
    for edge in assets.edges.values():
        for a in edge.endpoints:
            adjacency[a].update(set(edge.endpoints) - {a})
    # The catalog may lack a parsed edge for an otherwise known script input.
    # Use the frozen family membership for ownership only, never core merging.
    for family in corpus_plan.get('script_families', {}).values():
        nodes = {by_name[t] for t in family.get('read_tables', []) + family.get('written_tables', []) if t in by_name}
        for nid in nodes:
            adjacency[nid].update(nodes - {nid})
    nearest = {nid: (0, sid) for nid, sid in ownership['nodes'].items()}
    queue = [(distance, sid, nid) for nid, (distance, sid) in nearest.items()]
    heapq.heapify(queue)
    while queue:
        distance, sid, nid = heapq.heappop(queue)
        if nearest[nid] != (distance, sid):
            continue
        for other in sorted(adjacency[nid]):
            if other in pipeline_ids:
                continue
            proposed = (distance + 1, sid)
            if other not in nearest or proposed < nearest[other]:
                nearest[other] = proposed
                heapq.heappush(queue, (*proposed, other))
    by_task = {task["shard_id"]: task for task in tasks}
    for nid in sorted(set(nearest) - ownership['nodes'].keys()):
        sid = nearest[nid][1]
        by_task[sid]['owned_node_ids'].append(nid)
        ownership['nodes'][nid] = sid
    for nid, sid in sorted((noncore_owner_overrides or {}).items()):
        if nid not in physical_ids or nid in expected or sid not in by_task:
            raise ValueError('Owner overrides require known noncore physical nodes and current tasks')
        old = ownership['nodes'].get(nid)
        if old is not None:
            by_task[old]['owned_node_ids'].remove(nid)
        by_task[sid]['owned_node_ids'].append(nid)
        ownership['nodes'][nid] = sid
    # Detached components retain an explicit task; evidence co-occurrence joins
    # them where possible, without creating one task per external node by default.
    detached = physical_ids - ownership['nodes'].keys()
    for unit in units.values():
        mentioned = sorted({by_name[t] for t in unit.get('target_tables', []) if t in by_name} & detached)
        for nid in mentioned:
            adjacency[nid].update(mentioned)
    while detached:
        pending, component = [min(detached)], set()
        while pending:
            nid = pending.pop()
            if nid in component or nid not in detached:
                continue
            component.add(nid)
            pending.extend(adjacency[nid] & detached - component)
        detached -= component
        sid = stable_id('shard', {'detached_nodes': sorted(component)})
        by_task[sid] = add_task(sid, 'tables', component, rationale='Detached dependency component; no core cluster anchor.')
    from .pipeline_planning import assign_pipelines, add_pipeline_evidence
    pipeline_ownership = assign_pipelines(assets, tasks, ownership, original_units, routed_units,
                                          preserve_partition=macro_partition)
    by_task = {task['shard_id']: task for task in tasks}
    for eid, edge in sorted(assets.edges.items()):
        boundary = set(edge.endpoints) & pipeline_ids
        owner_node = (next(iter(boundary)) if edge.raw.get('lineage_level') == 'pipeline_boundary'
                      else edge.raw["to_node_id"] if edge.raw["kind"] == "lineage" else min(edge.endpoints))
        task_id = ownership["nodes"][owner_node]
        ownership["edges"][eid] = task_id
        by_task[task_id]["owned_edge_ids"].append(eid)
    text_units = defaultdict(set)
    for uid, unit in units.items():
        for tid in unit.get('text_ids', [unit.get('text_id')]):
            if tid in assets.texts:
                text_units[tid].add(uid)
    reference_units = defaultdict(set)
    for uid, unit in units.items():
        reference_units[json.dumps([unit['source_version_id'], unit['locator']], sort_keys=True)].add(uid)
    standalone = {}
    for tid, text in sorted(assets.texts.items()):
        for ref in text.raw.get('evidence', []):
            if ref.get('unit_id') in units:
                text_units[tid].add(ref['unit_id'])
            text_units[tid].update(reference_units[json.dumps([ref.get('source_version_id'), ref.get('locator')], sort_keys=True)])
        uids = text_units[tid]
        touched = {by_name[t] for uid in uids for t in units[uid].get('target_tables', []) if t in by_name}
        scores = {}
        for sid, task in by_task.items():
            if task['kind'] != 'tables':
                continue
            score = (len(uids & routed_units.get(sid, set())), len(touched & set(task['core_node_ids'])),
                     len(touched & set(task['owned_node_ids'])))
            if any(score):
                scores[sid] = score
        inherited_owner = (inherited_plan or {}).get('ownership', {}).get('texts', {}).get(tid)
        if tid in (text_owner_overrides or {}):
            inherited_owner = text_owner_overrides[tid]
            if not isinstance(inherited_owner, str) or not inherited_owner:
                raise ValueError('Text owner override must name a task')
            if inherited_owner not in by_task:
                kind = 'script' if text.raw.get('kind') == 'script' else 'text'
                by_task[inherited_owner] = add_task(inherited_owner, kind, [], rationale='Explicit frozen text owner control.')
        if inherited_owner is not None:
            owner = inherited_owner
            if owner not in by_task:
                raise ValueError('Inherited text owner is not a current task')
            for sid in scores.keys() - {owner}:
                by_task[sid]['readonly_text_ids'].append(tid)
        elif scores:
            owner = min(scores, key=lambda sid: (tuple(-v for v in scores[sid]), sid))
            for sid in scores.keys() - {owner}:
                by_task[sid]['readonly_text_ids'].append(tid)
        else:
            kind = 'script' if text.raw.get('kind') == 'script' else 'text'
            sources = sorted({(units[u]['source_version_id'], units[u]['locator'].get('sheet_name') or '') for u in uids})
            # Regroup parsed fragments from the same source/sheet into one task.
            key = (kind, tuple(sources)) if sources else (kind, tid)
            owner = standalone.setdefault(key, stable_id('shard', {'standalone': key}))
            if owner not in by_task:
                by_task[owner] = add_task(owner, kind, [], rationale='Unrouted source/sheet group; theme grouping remains open.')
        by_task[owner]['owned_text_ids'].append(tid)
        ownership['texts'][tid] = owner
    from .processing_capacity import converge_independent_tasks
    natural_tasks = len(tasks)
    diagnostics = ([] if inherited_plan is not None else
                   converge_independent_tasks(tasks, ownership, routed_units, units, text_units, candidates, max_execution_shards))
    if inherited_plan is not None and len(tasks) > max_execution_shards:
        diagnostics.append({'code': 'inherited_task_count_above_limit',
                            'message': 'Physical owners retained; dispatch activation controls the concurrency limit.'})
    if pipeline_ids:
        from .pipeline_planning import pipeline_cost
        current_tasks = {task['shard_id']: task for task in tasks}
        for task in tasks:
            task.pop('pipeline_work', None)
        for decision in pipeline_ownership:
            pid = decision['pipeline_node_id']
            owner = ownership['nodes'][pid]
            if owner != decision['owner_shard_id']:
                decision['owner_before_count_convergence'] = decision['owner_shard_id']
                decision['owner_shard_id'] = owner
            graph = assets.pipeline_subgraphs[pid]
            current_tasks[owner].setdefault('pipeline_work', {})[pid] = {
                'structure_fingerprint': graph['structure_fingerprint'], 'local_ids': sorted(graph['records']),
                'step_ids': sorted(r['local_id'] for r in graph['records'].values() if r['kind'] == 'step'),
                'cost': pipeline_cost(graph), 'owner_shard_id': owner}
    if step_worklists:
        from .processing_steps import equivalent_primary_steps, index_edge_paths, route_worklist
        hops, paths = index_edge_paths(corpus_plan.get('physical_lineage', {}), units)
        required = defaultdict(set)
        writing, reading = defaultdict(set), defaultdict(set)
        for uid, unit in units.items():
            for tid in unit.get('required_consumer_text_ids', []):
                required[ownership['texts'][tid]].add(uid)
            for step in unit.get('sql_steps', ()):
                writing[step['target']].add(uid)
                for table in step['reads']:
                    reading[table].add(uid)
    for task in tasks:
        task['owned_node_ids'].sort(key=lambda nid: (order[nid], nid))
        owned = set(task["owned_node_ids"])
        related = set().union(*(assets.edges[e].endpoints for e in task["owned_edge_ids"])) if task["owned_edge_ids"] else set()
        # Output consumers retain a readable reference to the pipeline even
        # though its generated boundary edges belong to the pipeline owner.
        for edge in assets.edges.values():
            if edge.raw.get('lineage_level') == 'pipeline_boundary' and edge.endpoints & owned:
                related.update(edge.endpoints)
        task["readonly_node_ids"] = sorted(related - owned)
        task["upstream_task_ids"] = sorted({ownership["nodes"][n] for n in related - owned})
        scores = {}
        for nid in task["owned_node_ids"]:
            for uid, priority in candidates[nid].items():
                scores[uid] = min(scores.get(uid, priority), priority)
        scores.update((uid, 1) for uid in routed_units.get(task['shard_id'], set()))
        for tid in task['owned_text_ids'] + task['readonly_text_ids']:
            scores.update((uid, 0) for uid in text_units[tid])
        if step_worklists:
            # A procedure-body write may be invisible in the coarse outline
            # that produced the file/cluster routes. Route it from the step.
            for nid in task['owned_node_ids']:
                for uid in writing[names[nid]]:
                    scores.setdefault(uid, 1)
            for nid in task['core_node_ids']:
                for uid in reading[names[nid]]:
                    scores.setdefault(uid, 1)
        task["owned_tables"] = [names[n] for n in task["owned_node_ids"] if n in physical_ids]
        task['owned_pipeline_ids'] = sorted(set(task['owned_node_ids']) & pipeline_ids)
        task["topology_hints"] = {names[n]: hints[n] for n in task["owned_node_ids"]}
        task["related_asset_ids"] = sorted({n for uid in scores for n in assets.nodes
                                            if names[n] in units[uid].get("target_tables", [])})
        # Include source references even when parsing did not produce a graph edge.
        references = related | set(task['related_asset_ids'])
        task['readonly_node_ids'] = sorted(references - owned)
        task['upstream_task_ids'] = sorted({ownership['nodes'][n] for n in references - owned})
        reasons = None
        if step_worklists:
            consumer_units = required[task['shard_id']]
            # Owners retain the ability to write. Direct consumers may read these texts.
            vocab_texts = {tid for uid in consumer_units for tid in units[uid]['text_ids']}
            task['readonly_text_ids'] = sorted((set(task['readonly_text_ids']) | vocab_texts) - set(task['owned_text_ids']))
            reasons = route_worklist(task, names, units, scores, children, assets, consumer_units)
            task['equivalent_primary_steps'] = equivalent_primary_steps(reasons, original_units)
            task['edge_paths'], task['lineage_hops'] = {}, {}
            for eid in task['owned_edge_ids']:
                edge = assets.edges[eid].raw
                if edge['kind'] != 'lineage' or edge.get('lineage_level') == 'pipeline_boundary':
                    continue
                endpoints = (names[edge['from_node_id']], names[edge['to_node_id']])
                chains = paths.get(endpoints, [])
                task['edge_paths'][eid] = chains
                for chain in chains:
                    for hid in chain:
                        hop = hops[hid]
                        task['lineage_hops'][hid] = hop
                        for ref in hop['evidence_unit_ids']:
                            scores.setdefault(ref, 1)
                # A single complete witness suffices; alternative chains stay searchable.
                complete = (chain for chain in chains if chain and all(hops[h]['evidence_unit_ids'] for h in chain))
                witness = next(complete, None)
                if witness is None:
                    diagnostics.append({'shard_id': task['shard_id'], 'edge_id': eid,
                                        'code': 'missing_edge_witness', 'message': 'No fully addressable path'})
                    continue
                for hid in witness:
                    refs = hops[hid]['evidence_unit_ids']
                    ref = min(refs, key=lambda uid: (uid not in reasons, uid))
                    why = reasons.setdefault(ref, [])
                    if 'owned_edge_witness' not in why:
                        why.append('owned_edge_witness')
                    task['equivalent_primary_steps'].pop(ref, None)
        add_pipeline_evidence(task, assets, original_units, scores, reasons)
        _context_plan(task, assets, names, original_units, scores, max_context_chars, reserved_chars, reasons)
        if task.get('pipeline_work'):
            task['workload']['pipeline_costs'] = {pid: item['cost'] for pid, item in task['pipeline_work'].items()}
        task['workload']['physical_table_count'] = len(task['owned_tables'])
        task['workload']['pipeline_count'] = len(task['owned_pipeline_ids'])
        if len(task['core_node_ids']) > max_shard_tables:
            diagnostics.append({'shard_id': task['shard_id'], 'code': 'large_core_cluster',
                                'message': 'Cluster retained; table threshold is diagnostic, never a task splitter.'})
        if not scores:
            diagnostics.append({"shard_id": task["shard_id"], "code": "no_matched_evidence",
                                "message": "Task retained; original evidence must be supplied before semantic processing."})
    return {"tasks": sorted(tasks, key=lambda t: t["shard_id"]), "ownership": ownership,
            "diagnostics": diagnostics, "pipeline_ownership": pipeline_ownership,
            "parameters": {"max_shard_tables": max_shard_tables, "max_context_chars": max_context_chars,
                           "reserved_chars": reserved_chars, "cost_measure": "characters",
                           "boundary_policy": "cluster_first_budget_within_shard",
                           **({'macro_partition':True} if macro_partition else {}),
                           **({'noncore_owner_overrides':noncore_owner_overrides} if noncore_owner_overrides is not None else {}),
                           **({'text_owner_overrides':text_owner_overrides} if text_owner_overrides is not None else {}),
                           "max_execution_shards": max_execution_shards, "tasks_before_count_convergence": natural_tasks}}
