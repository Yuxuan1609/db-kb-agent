"""Build first-class pipeline assets with versioned, second-class SQL structure.

The default graph intentionally summarizes a component. Exact queries traverse
table states and statements inside that component and never join script versions
merely because they reuse a temporary table name.
"""
from collections import defaultdict, deque
from copy import deepcopy

from .engine import normalize_table_identifier
from .physical_lineage import _physical
from .processing_contracts import canonical_hash, stable_id


VERSION = "pipeline_subgraph/1"


def structural_fingerprint(subgraph):
    value = deepcopy(subgraph)
    value.pop("structure_fingerprint", None)
    for record in value.get("records", {}).values():
        record.pop("semantic", None)
    return canonical_hash(value)


def _canonical(name):
    return normalize_table_identifier(name)["canonical"]


def _steps(evidence, lineage):
    result = {}
    units = {unit['unit_id']: unit for unit in evidence.get('units', [])}
    for unit in evidence.get("units", []):
        rows = unit.get("sql_steps", [])
        if unit.get("sql_step"):
            rows = [*rows, unit["sql_step"]]
        for row in rows:
            key = row["step_id"]
            addressed = units[row['evidence_unit_id']]
            ref = {"unit_id": row["evidence_unit_id"], "source_version_id": addressed["source_version_id"],
                   "locator": addressed.get('locator', row["locator"])}
            result[key] = {**deepcopy(row), "source_version_id": unit["source_version_id"],
                           "evidence": [ref], "text_ids": sorted(unit.get("text_ids", [])),
                           "rel_paths": sorted(unit.get("rel_paths", []))}
            structure_unit = units.get(row.get('sql_structure_unit_id', row['evidence_unit_id']), {})
            if 'sql_structure' not in result[key] and structure_unit.get('sql_structure'):
                result[key]['sql_structure'] = structure_unit['sql_structure']
            if row['op_type'] == 'DELETE':
                facts = result[key].get('sql_structure', {})
                writes = [w for w in facts.get('writes', []) if w.get('op_type') == 'DELETE'
                          and _physical(w['physical_target']) == _physical(row['physical_target'])]
                if len(writes) == 1 and writes[0].get('full_overwrite') and facts.get('table_dependency_status') == 'complete':
                    result[key]['full_overwrite'] = True
    known = {(r["source_version_id"], tuple(r["source_offsets"])) for r in result.values()}
    # Old frozen inputs may contain only physical hops. Retain these as partial
    # steps rather than inventing full-overwrite or SQL operation semantics.
    fallback = {}
    for hop in lineage.get("hops", {}).values():
        key = (hop["source_version_id"], tuple(hop["offsets"]))
        if key in known:
            continue
        row = fallback.setdefault(key, {
            "step_id": stable_id("step", key), "source_version_id": key[0],
            "source_offsets": list(key[1]), "physical_target": hop["to_table"],
            "physical_reads": [], "op_type": "UNKNOWN_WRITE", "full_overwrite": False,
            "mutation": True, "evidence": [], "text_ids": [], "rel_paths": [hop.get("rel_path", "")],
            "locator": {"lines": hop["lines"]}, "partial": True,
        })
        row["physical_reads"].append(hop["from_table"])
    result.update((r["step_id"], r) for r in fallback.values())
    for event in evidence.get('sql_lifecycle', []):
        version, operation = event['source_version_id'], event['op_type']
        target = _physical(event['physical_target'])
        matched = next((r for r in result.values() if r['source_version_id'] == version
                        and _physical(r['physical_target']) == target and r['op_type'] == operation
                        and r['source_offsets'][0] <= event['source_offsets'][0] < r['source_offsets'][1]), None)
        uncertain = bool(event.get('partial') or event.get('conditional') or event.get('partitioned'))
        if matched is not None:
            if operation.startswith('CREATE_'):
                matched['full_overwrite'] = not uncertain
            if uncertain:
                matched['partial'] = True
            continue
        if operation.startswith('CREATE_') or operation == 'INSERT_OVERWRITE':
            # Do not turn an unmatched parser candidate into an invented write.
            continue
        sid = stable_id('step', [version, event['source_offsets'], operation, target])
        result[sid] = {**deepcopy(event), 'step_id': sid, 'physical_reads': [],
                       'full_overwrite': True, 'mutation': True, 'lifecycle_event': True,
                       'partial': uncertain}
        if operation == 'RENAME' and event.get('new_name'):
            result[sid]['physical_reads'] = [target]
            result[sid]['physical_target'] = event['new_name']
            result[sid]['renamed_from'] = target
    for row in result.values():
        row["physical_reads"] = sorted({_physical(name) for name in row["physical_reads"]})
    return sorted(result.values(), key=lambda r: (r["source_version_id"], r["source_offsets"], r["step_id"]))


def _components(steps, internal):
    parents = {name: name for name in internal}

    def root(name):
        while parents[name] != name:
            parents[name] = parents[parents[name]]
            name = parents[name]
        return name

    used = set()
    for step in steps:
        names = sorted({_canonical(n) for n in [step["physical_target"], *step["physical_reads"]]} & internal)
        used.update(names)
        for name in names[1:]:
            parents[root(name)] = root(names[0])
    groups = defaultdict(set)
    for name in sorted(used):
        groups[root(name)].add(name)
    return sorted(groups.values(), key=lambda names: sorted(names))


def _build_subgraph(pipeline_id, members, steps, node_names, nodes):
    records, relations, boundaries, diagnostics = {}, [], [], []
    current = {}

    def fields(local_id, step, name):
        known = {f["field_id"]: f for f in records[local_id]["fields"]}
        for candidate in step.get("sql_structure", {}).get("field_candidates", []):
            if _physical(candidate["table"]) != _physical(name) or candidate["column"] == "*":
                continue
            field_id = candidate["column"]
            refs = [{**deepcopy(ref), "char_range": list(candidate["char_range"])} for ref in step["evidence"]]
            item = known.setdefault(field_id, {"field_id": field_id, "name": field_id, "basis": "direct",
                                               "structural_origin": candidate["origin"], "evidence": []})
            evidence_refs = {canonical_hash(ref): ref for ref in item.get("evidence", []) + refs}
            item["evidence"] = [evidence_refs[key] for key in sorted(evidence_refs)]
            if candidate.get("data_type"):
                item.setdefault("data_type", candidate["data_type"].upper())
        records[local_id]["fields"] = [known[key] for key in sorted(known)]

    def table(step, name, role):
        version = step["source_version_id"]
        physical = _physical(name)
        identity = [version, step["step_id"], physical, role]
        local_id = stable_id("local", identity)
        external = node_names.get(_canonical(name))
        records[local_id] = {
            "local_id": local_id, "kind": "table_instance", "physical_name": physical,
            "source_version_id": version, "role": role,
            "lifecycle_start": step["source_offsets"][0], "fields": [], "semantic": {},
            "semantic_requirement": "structural",
        }
        if external:
            records[local_id]["external_node_id"] = external
            # A physical field's prose/review state is semantic content. Only
            # its registered identity/type belongs in the frozen local shape.
            records[local_id]["fields"] = [
                {key: deepcopy(field[key]) for key in ('field_id', 'name', 'data_type') if key in field}
                for field in nodes[external].get('fields', [])]
        fields(local_id, step, name)
        return local_id

    def relation(source, target, step, role):
        rid = stable_id("relation", [source, target, role])
        relations.append({"relation_id": rid, "from_local_id": source, "to_local_id": target,
                          "source_version_id": step["source_version_id"], "role": role,
                          "evidence": deepcopy(step["evidence"])})

    def boundary(local_id, direction, step):
        external = records[local_id].get("external_node_id")
        if external:
            bid = stable_id("boundary", [local_id, direction, external])
            boundaries.append({"boundary_id": bid, "direction": direction,
                               "external_node_id": external, "local_id": local_id,
                               "step_id": step["step_id"], "source_version_id": step["source_version_id"],
                               "evidence": deepcopy(step["evidence"])})
        else:
            diagnostics.append({"code": "unregistered_boundary", "local_id": local_id,
                                "source_version_id": step["source_version_id"],
                                "physical_name": records[local_id]["physical_name"]})

    for step in steps:
        sid, version = step["step_id"], step["source_version_id"]
        structural = (step['op_type'] in {'DROP', 'TRUNCATE', 'RENAME'}
                      or step['op_type'].startswith('CREATE_') and not step.get('mutation', True))
        records[sid] = {
            "local_id": sid, "kind": "step", "step_id": sid, "source_version_id": version,
            "source_offsets": list(step["source_offsets"]), "op_type": step["op_type"],
            "physical_target": _physical(step["physical_target"]),
            "physical_reads": sorted({_physical(n) for n in step["physical_reads"]}),
            "full_overwrite": bool(step.get("full_overwrite")),
            "evidence": deepcopy(step["evidence"]), "text_ids": step["text_ids"],
            "rel_paths": step["rel_paths"], "fields": [], "semantic": {}, "read_local_ids": [],
            "semantic_requirement": "structural" if structural else "explanation",
        }
        if step.get('lifecycle_event'):
            records[sid]['lifecycle_event'] = True
        if step.get('control_flow'):
            records[sid]['control_flow'] = deepcopy(step['control_flow'])
        facts = step.get('sql_structure', {})
        if facts.get('table_dependency_status'):
            records[sid]['table_dependency_status'] = facts['table_dependency_status']
            records[sid]['field_binding_status'] = facts.get('status', 'unknown')
            records[sid]['field_diagnostics'] = deepcopy([
                d for d in facts.get('diagnostics', []) if d.get('scope') == 'field_binding'])
        if step.get("partial"):
            diagnostics.append({"code": "partial_step", "local_id": sid, "source_version_id": version})
        for name in sorted(set(step["physical_reads"])):
            key = (version, _physical(name))
            if _canonical(name) in members:
                local_id = current.get(key)
                if local_id is None:
                    local_id = table(step, name, "unresolved_input")
                    current[key] = local_id
                    diagnostics.append({"code": "missing_local_writer", "local_id": local_id,
                                        "source_version_id": version, "physical_name": _physical(name)})
                elif records[local_id].get('role') == 'dropped_state':
                    diagnostics.append({'code': 'read_after_drop', 'local_id': sid,
                                        'source_version_id': version, 'physical_name': _physical(name)})
            else:
                local_id = table(step, name, "external_input")
                boundary(local_id, "input", step)
            fields(local_id, step, name)
            records[sid]["read_local_ids"].append(local_id)
            relation(local_id, sid, step, "read")
        target = step["physical_target"]
        internal = _canonical(target) in members
        role = ('dropped_state' if step['op_type'] == 'DROP' else 'write_state') if internal else 'external_output'
        local_id = table(step, target, role)
        records[sid]["write_local_id"] = local_id
        relation(sid, local_id, step, "write")
        if internal:
            key = (version, _physical(target))
            previous = current.get(key)
            if previous and not step.get("full_overwrite"):
                relation(previous, local_id, step, "retained_rows")
            current[key] = local_id
            if step.get('renamed_from'):
                current.pop((version, _physical(step['renamed_from'])), None)
        else:
            boundary(local_id, "output", step)

    return {"schema_version": VERSION, "pipeline_node_id": pipeline_id, "members": sorted(members),
            "records": dict(sorted(records.items())), "relations": sorted(relations, key=lambda r: r["relation_id"]),
            "boundaries": sorted(boundaries, key=lambda b: b["boundary_id"]),
            "paths": [], "diagnostics": diagnostics}


def build_pipeline_graph(nodes, edges, corpus, evidence, *, previous_subgraphs=None, text_assets=None, metadata=None):
    """Return a new graph and subgraphs without modifying any caller-owned data."""
    previous_subgraphs = previous_subgraphs or {}
    old_pipelines = {nid: node for nid, node in nodes.items() if node.get('object', {}).get('type') == 'temp_pipeline'}
    if old_pipelines.keys() != previous_subgraphs.keys():
        raise ValueError('Rebuilding pipeline assets requires all previous_subgraphs')
    nodes = {nid: node for nid, node in nodes.items() if nid not in old_pipelines}
    old_pipeline_edges = {eid: edge for eid, edge in edges.items()
                          if {edge.get('from_node_id'), edge.get('to_node_id')} & old_pipelines.keys()}
    edges = {eid: edge for eid, edge in edges.items()
             if not ({edge.get('from_node_id'), edge.get('to_node_id')} & old_pipelines.keys())}
    edges = deepcopy(edges)
    for graph in previous_subgraphs.values():
        validate_subgraph(graph)
        for path in graph.get('paths', []):
            original = path.get('legacy_conclusion')
            if original:
                edges.setdefault(original['edge_id'], deepcopy(original))
    output_nodes, output_edges = deepcopy(nodes), deepcopy(edges)
    node_names = {_canonical(n["object"]["fully_qualified_name"]): nid for nid, n in nodes.items()
                  if n.get("object", {}).get("fully_qualified_name")}
    lineage = corpus.get("physical_lineage", {})
    steps = _steps(evidence, lineage)
    for name, nid in node_names.items():
        writes = [step for step in steps if _canonical(step['physical_target']) == name]
        if writes:
            output_nodes[nid]['write_step_refs'] = [{
                **{key: deepcopy(step[key]) for key in
                    ('step_id', 'source_version_id', 'source_offsets', 'full_overwrite', 'evidence', 'partial')
                    if key in step}, 'physical_target': _physical(step['physical_target'])} for step in writes]
    compressed = sorted((e for e in corpus.get("compressed_lineage_edges", []) if e.get("via_compressed_tables")),
                        key=lambda e: (e["from_table"], e["to_table"]))
    internal = {name for row in compressed for name in row["via_compressed_tables"]}
    internal.update(corpus.get("internal_step_tables", []))
    internal.difference_update(node_names)
    subgraphs, member_owner = {}, {}
    for members in _components(steps, internal):
        selected = [r for r in steps if {_canonical(n) for n in [r["physical_target"], *r["physical_reads"]]} & members]
        pipeline_id = stable_id("node_pipe", sorted(members))
        subgraph = _build_subgraph(pipeline_id, members, selected, node_names, nodes)
        subgraphs[pipeline_id] = subgraph
        member_owner.update((name, pipeline_id) for name in members)
        refs = {canonical_hash(ref): ref for r in selected for ref in r["evidence"]}
        output_nodes[pipeline_id] = {
            "node_id": pipeline_id, "title": f"加工管道 ({len(members)} 个内部表)",
            "object": {"type": "temp_pipeline", "name": pipeline_id,
                       "subgraph_ref": f"graph/pipelines/{pipeline_id}.json"},
            "position": {"stage": "intermediate", "basis": "inferred"},
            "basis": "inferred", "fields": [], "domain_ids": [],
            "evidence": [refs[key] for key in sorted(refs)],
        }
        grouped = defaultdict(list)
        for bound in subgraph["boundaries"]:
            grouped[bound["direction"], bound["external_node_id"]].append(bound)
        for (direction, external), bindings in sorted(grouped.items()):
            source, target = (external, pipeline_id) if direction == "input" else (pipeline_id, external)
            eid = stable_id("edge", ["lineage", source, target])
            output_edges[eid] = {
                "edge_id": eid, "kind": "lineage", "from_node_id": source, "to_node_id": target,
                "lineage_level": "pipeline_boundary", "basis": "inferred",
                "boundary_refs": [b["boundary_id"] for b in bindings],
                "summary": "管道输入连接。" if direction == "input" else "管道输出连接。",
            }
    by_pair = {(e.get("from_node_id"), e.get("to_node_id")): eid for eid, e in edges.items() if e.get("kind") == "lineage"}
    direct_pairs = {(node_names.get(_canonical(h["from_table"])), node_names.get(_canonical(h["to_table"])))
                    for h in lineage.get("hops", {}).values()}
    migration = {"retired_edges": [], "retained_direct_edges": [], "pending": [], "pipelines": [], 'pipeline_edges': []}
    paths = {(p["from_table"], p["to_table"]): p for p in lineage.get("paths", [])}
    for row in compressed:
        pair = (node_names.get(row["from_table"]), node_names.get(row["to_table"]))
        eid = by_pair.get(pair)
        if eid is None:
            continue
        owners = {member_owner[name] for name in row["via_compressed_tables"] if name in member_owner}
        record = {"edge_id": eid, "pipeline_node_ids": sorted(owners), "original_edge": deepcopy(edges[eid]),
                  "path": deepcopy(paths.get((row["from_table"], row["to_table"]), {}))}
        if len(owners) != 1:
            migration["pending"].append({**record, "reason": "unresolved_pipeline_membership"})
            continue
        pid = next(iter(owners))
        subgraphs[pid]["paths"].append({"original_edge_id": eid, "from_node_id": pair[0], "to_node_id": pair[1],
                                        **record["path"], "legacy_conclusion": deepcopy(edges[eid]),
                                        "status": "legacy_witness"})
        if pair in direct_pairs:
            migration["retained_direct_edges"].append(record)
        elif _has_lock(edges[eid]):
            migration["pending"].append({**record, "reason": "locked_legacy_conclusion"})
        else:
            output_edges.pop(eid)
            migration["retired_edges"].append(record)
    for edge in output_edges.values():
        if edge.get("kind") == "lineage":
            edge.setdefault("lineage_level", "direct")
            if edge['lineage_level'] == 'direct':
                source = nodes.get(edge['from_node_id'], {}).get('object', {}).get('fully_qualified_name')
                target = nodes.get(edge['to_node_id'], {}).get('object', {}).get('fully_qualified_name')
                if source and target:
                    matched = [step for step in steps if _canonical(step['physical_target']) == _canonical(target)
                               and _canonical(source) in {_canonical(name) for name in step['physical_reads']}]
                    if matched:
                        edge['direct_step_refs'] = [{
                            **{key: deepcopy(step[key]) for key in
                                ('step_id', 'source_version_id', 'source_offsets', 'full_overwrite', 'evidence', 'partial')
                                if key in step}, 'physical_source': _physical(read),
                            'physical_target': _physical(step['physical_target'])}
                            for step in matched for read in step['physical_reads']
                            if _canonical(read) == _canonical(source)]
    for graph in subgraphs.values():
        graph["structure_fingerprint"] = structural_fingerprint(graph)
    for old_id, old in sorted(previous_subgraphs.items()):
        new = subgraphs.get(old_id)
        same = new is not None and new['structure_fingerprint'] == old['structure_fingerprint']
        replacements = sorted(pid for pid, graph in subgraphs.items() if set(old['members']) & set(graph['members']))
        record = {'old_pipeline_node_id': old_id, 'new_pipeline_node_ids': replacements,
                  'status': 'inherited' if same else 'structure_changed',
                  'old_structure_fingerprint': old['structure_fingerprint']}
        if same:
            for local_id, row in old['records'].items():
                new['records'][local_id]['semantic'] = deepcopy(row.get('semantic', {}))
            for key, value in old_pipelines[old_id].items():
                if key not in {'node_id', 'object', 'fields', 'evidence'}:
                    output_nodes[old_id][key] = deepcopy(value)
            refs = {canonical_hash(ref): deepcopy(ref) for ref in
                    output_nodes[old_id].get('evidence', []) + old_pipelines[old_id].get('evidence', [])}
            output_nodes[old_id]['evidence'] = [refs[key] for key in sorted(refs)]
        else:
            record['original_node'] = deepcopy(old_pipelines[old_id])
            record['original_subgraph'] = deepcopy(old)
            # Conservatively retain changed verified conclusions for explicit
            # review; rebuilding structure is not a semantic approval.
            migration['pending'].append({**record, 'reason': 'pipeline_structure_changed'})
        migration['pipelines'].append(record)
    structural_keys = ('kind', 'from_node_id', 'to_node_id', 'lineage_level', 'boundary_refs')
    for eid, old_edge in sorted(old_pipeline_edges.items()):
        new_edge = output_edges.get(eid)
        same = new_edge is not None and all(old_edge.get(key) == new_edge.get(key) for key in structural_keys)
        record = {'edge_id': eid, 'status': 'inherited' if same else 'structure_changed',
                  'original_edge': deepcopy(old_edge)}
        if same:
            output_edges[eid] = {**deepcopy(old_edge), **{key: deepcopy(new_edge[key]) for key in structural_keys}}
        else:
            migration['pending'].append({**record, 'reason': 'pipeline_edge_structure_changed'})
        migration['pipeline_edges'].append(record)
    retired = {row['edge_id']: row for row in migration['retired_edges']}
    transformations = defaultdict(list)
    existing_transformations = {edge.get('transformation_id') for edge in output_edges.values()}
    for eid, row in retired.items():
        transformation = row['original_edge'].get('transformation_id')
        if transformation and transformation not in existing_transformations:
            transformations[transformation].append(eid)
    for text_id, raw in sorted((text_assets or {}).items()):
        references = []
        def visit(value, path):
            if isinstance(value, dict):
                if value.get('target_type') == 'edge' and value.get('target_id') in retired:
                    eid = value['target_id']
                    references.append({'path': path, 'original_reference': deepcopy(value),
                                       'edge_id': eid, 'pipeline_node_ids': retired[eid]['pipeline_node_ids']})
                if value.get('target_type') == 'transformation' and value.get('target_id') in transformations:
                    edge_ids = transformations[value['target_id']]
                    references.append({'path': path, 'original_reference': deepcopy(value), 'edge_ids': edge_ids,
                        'pipeline_node_ids': sorted({pid for eid in edge_ids for pid in retired[eid]['pipeline_node_ids']})})
                for key, child in value.items():
                    visit(child, [*path, key])
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, [*path, index])
        visit(raw, [])
        if references:
            # A path-level claim is narrower than its containing pipeline.
            # Keep the source intact until that scope has an explicit mapping.
            migration['pending'].append({'reason': 'locked_text_reference' if _has_lock(raw) else 'retired_edge_text_reference',
                'text_id': text_id, 'references': references, 'original_text': deepcopy(raw)})
    for domain_id, domain in sorted((metadata or {}).get('domains', {}).items()):
        edge_ids = sorted(set(domain.get('edge_ids', [])) & retired.keys()) if isinstance(domain, dict) else []
        if edge_ids:
            migration['pending'].append({'reason': 'retired_edge_domain_reference', 'domain_id': domain_id,
                'edge_ids': edge_ids, 'original_domain': deepcopy(domain),
                'pipeline_node_ids': sorted({pid for eid in edge_ids for pid in retired[eid]['pipeline_node_ids']})})
    return {"nodes": output_nodes, "edges": output_edges, "subgraphs": subgraphs, "migration": migration}


def _has_lock(value):
    if isinstance(value, dict):
        verification = value.get("verification") or {}
        if verification.get("locked", verification.get("verified_by") == "user_confirm"):
            return True
        return any(_has_lock(item) for item in value.values())
    return isinstance(value, list) and any(_has_lock(item) for item in value)


def validate_subgraph(subgraph, *, nodes=None, source_versions=None):
    if subgraph.get("schema_version") != VERSION:
        raise ValueError("Unsupported pipeline subgraph version")
    if subgraph.get("structure_fingerprint") != structural_fingerprint(subgraph):
        raise ValueError("Pipeline structure fingerprint mismatch")
    records = subgraph.get("records")
    if not isinstance(records, dict) or not records:
        raise ValueError("Pipeline requires local records")
    for key, record in records.items():
        if record.get("local_id") != key or record.get("kind") not in {"step", "table_instance"}:
            raise ValueError("Invalid pipeline local identity")
        if source_versions is not None and record.get("source_version_id") not in source_versions:
            raise ValueError("Unknown pipeline source version")
        if not record.get("source_version_id"):
            raise ValueError("Missing pipeline source version")
        fields = record.get("fields", [])
        if not isinstance(fields, list) or any(not f.get("field_id") for f in fields):
            raise ValueError("Invalid pipeline field identity")
        if len({f["field_id"] for f in fields}) != len(fields):
            raise ValueError("Duplicate pipeline field identity")
    relation_ids, links = set(), set()
    for relation in subgraph.get("relations", []):
        if relation.get("from_local_id") not in records or relation.get("to_local_id") not in records:
            raise ValueError("Unknown pipeline relation endpoint")
        identity = relation.get("relation_id")
        if not identity or identity in relation_ids:
            raise ValueError("Invalid or duplicate pipeline relation identity")
        relation_ids.add(identity)
        source, target = records[relation["from_local_id"]], records[relation["to_local_id"]]
        if source["source_version_id"] != target["source_version_id"] or relation.get("source_version_id") != source["source_version_id"]:
            raise ValueError("Pipeline relation cannot cross source versions")
        role = relation.get("role")
        expected = {"read": ("table_instance", "step"), "write": ("step", "table_instance"),
                    "retained_rows": ("table_instance", "table_instance")}
        if role not in expected or (source["kind"], target["kind"]) != expected[role]:
            raise ValueError("Invalid pipeline relation role")
        links.add((relation["from_local_id"], relation["to_local_id"], role))
    for key, record in records.items():
        if record["kind"] != "step":
            continue
        read_ids = record.get("read_local_ids", [])
        write_id = record.get("write_local_id")
        if len(set(read_ids)) != len(read_ids) or any((rid, key, "read") not in links for rid in read_ids):
            raise ValueError("Pipeline step input disagrees with relations")
        if (key, write_id, "write") not in links:
            raise ValueError("Pipeline step output disagrees with relations")
    boundary_ids = set()
    for boundary in subgraph.get("boundaries", []):
        if boundary.get("local_id") not in records or boundary.get("direction") not in {"input", "output"}:
            raise ValueError("Invalid pipeline boundary")
        if nodes is not None and boundary.get("external_node_id") not in nodes:
            raise ValueError("Unknown pipeline external node")
        bid = boundary.get("boundary_id")
        if not bid or bid in boundary_ids:
            raise ValueError("Invalid or duplicate pipeline boundary identity")
        boundary_ids.add(bid)
        local, step = records[boundary["local_id"]], records.get(boundary.get("step_id"), {})
        if local.get("external_node_id") != boundary.get("external_node_id") or local["kind"] != "table_instance":
            raise ValueError("Pipeline boundary disagrees with external instance")
        if step.get("kind") != "step" or boundary.get("source_version_id") != local["source_version_id"]:
            raise ValueError("Invalid pipeline boundary step/version")
        link = ((local["local_id"], step["local_id"], "read") if boundary["direction"] == "input"
                else (step["local_id"], local["local_id"], "write"))
        if link not in links:
            raise ValueError("Pipeline boundary lacks its step relation")


def trace_pipeline(subgraph, source_node_id, target_node_id, *, source_version_id=None):
    """Find an actual internal path; missing parsing/binding yields unknown."""
    validate_subgraph(subgraph)
    boundaries = [b for b in subgraph["boundaries"] if source_version_id is None or b["source_version_id"] == source_version_id]
    starts = {b["local_id"] for b in boundaries if b["direction"] == "input" and b["external_node_id"] == source_node_id}
    targets = {b["local_id"] for b in boundaries if b["direction"] == "output" and b["external_node_id"] == target_node_id}
    adjacency = defaultdict(list)
    for edge in subgraph["relations"]:
        if source_version_id is None or edge["source_version_id"] == source_version_id:
            adjacency[edge["from_local_id"]].append(edge)
    queue = deque((source, []) for source in sorted(starts))
    seen = set()
    while queue:
        local_id, path = queue.popleft()
        if local_id in seen:
            continue
        seen.add(local_id)
        if local_id in targets:
            refs = {canonical_hash(ref): ref for edge in path for ref in edge["evidence"]}
            path_ids = {rid for edge in path for rid in (edge["from_local_id"], edge["to_local_id"])}
            partial = [d for d in subgraph["diagnostics"] if d.get("local_id") in path_ids and d["code"] == "partial_step"]
            return {"status": "unknown" if partial else "found", "granularity": "internal", "pipeline_node_id": subgraph["pipeline_node_id"],
                    "path": path, "evidence": [refs[key] for key in sorted(refs)], "diagnostics": partial}
        queue.extend((edge["to_local_id"], [*path, edge]) for edge in adjacency[local_id])
    diagnostics = [d for d in subgraph["diagnostics"] if source_version_id is None or d.get("source_version_id") == source_version_id]
    return {"status": "unknown" if diagnostics else "not_found", "granularity": "internal",
            "pipeline_node_id": subgraph["pipeline_node_id"], "path": [], "evidence": [], "diagnostics": diagnostics}
