"""Browse a shard's frozen originals, then locate statements, sheets or sections."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from .clustering_lab.contracts import contained, file_hash, read_json, write_json
from .clustering_lab.sql_writes import static_writes
from .engine import normalize_table_identifier
from .probes import extract_sql_outline
from .processing_contracts import canonical_hash
from .physical_lineage import _physical


def _metrics():
    return {"units": 0, "candidate_chars": 0}


def write_material_index(folder, frozen, task):
    """Index metadata only. Count each registered unit and source version once."""
    sid = task["shard_id"]
    candidates = set(task["candidate_evidence_unit_ids"])
    owned = set(task["owned_text_ids"])
    readonly = set(task.get("readonly_text_ids", [])) - owned
    ddl_tables = defaultdict(set)
    for name, fields in frozen.index.get("fields_by_table", {}).items():
        for field in fields:
            for ref in field.get("evidence", []):
                if ref.get("unit_id") in candidates:
                    facts = frozen.units[ref['unit_id']].get('sql_structure')
                    if facts and not any(f['origin'] == 'ddl_declared' for f in facts['field_candidates']):
                        continue
                    ddl_tables[ref["unit_id"]].add(name)

    ledger_by_table = defaultdict(Counter)
    for row in frozen.index.get("code_ledger", []):
        if row.get("unit_id") not in candidates:
            continue
        if row.get("physical_target"):
            ledger_by_table[normalize_table_identifier(row["physical_target"])["canonical"]][row["action"]] += 1
        for read_table in row.get("physical_reads", []):
            ledger_by_table[normalize_table_identifier(read_table)["canonical"]][f"read_by_{row['action']}"] += 1

    nodes, pipelines = {}, {}
    for nid in sorted(set(task["owned_node_ids"]) | set(task.get("readonly_node_ids", []))):
        raw = frozen.assets.nodes[nid].raw
        if raw['object'].get('type') == 'temp_pipeline':
            records = frozen.assets.pipeline_subgraphs[nid]['records']
            pipelines[nid] = {'node_id': nid, 'title': raw.get('title'),
                              'owner': frozen.plan['ownership']['nodes'][nid],
                              'local_record_count': len(records),
                              'explanation_record_count': sum(r.get('semantic_requirement') == 'explanation' for r in records.values())}
            continue
        name = raw["object"]["fully_qualified_name"]
        node_basis = task.get("node_owner_basis", {}).get(nid, {})
        basis = node_basis.get("basis") or node_basis.get(
            "status", "core_cluster_member" if nid in task.get("core_node_ids", []) else "readonly")
        nodes[name] = {"node_id": nid, "owner": frozen.plan["ownership"]["nodes"][nid],
                       "owner_basis": basis,
                       "code_ledger_actions": dict(ledger_by_table.get(name, {})),
                       "field_ids": [f["field_id"] for f in raw.get("fields", [])]}
    by_kind, by_format = defaultdict(_metrics), defaultdict(_metrics)
    by_role = defaultdict(_metrics)
    originals = {}
    primary = task.get("primary_reasons")
    for uid, u in frozen.units.items():
        if uid not in candidates:
            continue
        source = u["source_version_id"]
        paths = u["rel_paths"]
        original = originals.setdefault(source, {"paths": {}, "bytes": frozen.sources[source]["byte_count"],
                                                "candidate_chars": 0, "units": []})
        for path in paths:
            doc = frozen.documents.get(path, {})
            original["paths"][path] = {k: doc[k] for k in ("doc_ref", "text_id") if k in doc}
        fmt = u["format"].lower()
        operation = u["title"].rsplit(": ", 1)[-1].split(" ", 1)[0] if u["kind"] == "sql_statement" else ""
        steps = [u["sql_step"]] if "sql_step" in u else u.get("sql_steps", [])
        if u["kind"] in ("sql_statement", "sql_step"):
            pure_ddl = (all(not s["mutation"] for s in steps) if steps
                        else uid in ddl_tables or operation.startswith(("CREATE_", "DROP_", "ALTER_")))
            kind = "ddl" if pure_ddl else "sql"
        elif fmt in ("csv", "tsv", "xlsx", "xls"):
            kind = "data"
        else:
            kind = "document"
        tids = set(u["text_ids"])
        has_owner, has_reader = bool(owned & tids), bool(readonly & tids)
        role = {(True, True): "shared", (True, False): "owned", (False, True): "readonly",
                (False, False): "other"}[has_owner, has_reader]
        size = u["char_count"]
        counted = 0 if primary is not None and u.get("parent_unit_id") in candidates else size
        locator = u["locator"]
        entry = {"unit_id": uid, "kind": kind, "format": fmt, "text_role": role,
                 "chars": size, "locator": locator, "paths": paths, "text_ids": u["text_ids"],
                 "table_hints": sorted(set(u.get("target_tables", [])) | ddl_tables.get(uid, set())),
                 "ddl_tables": sorted(ddl_tables.get(uid, []))}
        if primary is not None:
            entry["tier"] = "primary" if uid in primary else "on_demand"
            entry["reasons"] = primary.get(uid, [])
        if uid in task.get('required_evidence_ranges', {}):
            ranges = task['required_evidence_ranges'][uid]
            entry['required_range_count'] = len(ranges)
            if len(ranges) <= 8:
                entry['required_ranges'] = ranges
            entry['planned_chars'] = sum(hi - lo for lo, hi in ranges)
            entry['reading_supports'] = task['reading_plan'][uid]['supports']
            comparison = task['reading_plan'][uid].get('version_diff')
            if comparison:
                entry['version_diff'] = {
                    'baseline_unit_id': comparison['baseline_unit_id'],
                    'baseline_source_version_id': comparison.get('baseline_source_version_id'),
                    'variant_source_version_id': comparison.get('variant_source_version_id'),
                    'difference_count': len(comparison.get('differences', [])),
                    'shared_range_count': len(comparison.get('shared_ranges', [])),
                    'semantic_equivalence': comparison.get('semantic_equivalence'),
                    'group_mode': comparison.get('group_mode'),
                }
        if uid in task.get("equivalent_primary_steps", {}):
            entry["same_body_as_primary"] = task["equivalent_primary_steps"][uid]
        if "parent_unit_id" in u:
            entry["parent_unit_id"] = u["parent_unit_id"]
        if steps:
            entry["steps"] = [{k: s[k] for k in ("step_id", "evidence_unit_id", "op_type", "physical_target",
                                                 "physical_reads", "locator")} for s in steps]
            entry["table_hints"] = sorted(set(entry["table_hints"]) | {
                t for s in steps for t in (s["target"], *s["reads"])})
        original["candidate_chars"] += counted
        original["units"].append(entry)
        for group in (by_kind[kind], by_format[fmt], by_role[role]):
            group["units"] += 1
            group["candidate_chars"] += counted
    # Paths may be shared among many units. Keep per-unit paths only for a
    # narrower occurrence set; same bytes need not imply the same TextAsset.
    for original in originals.values():
        for u in original["units"]:
            if set(u["paths"]) == original["paths"].keys():
                del u["paths"]
    summary = {"source_versions": len(originals), "units": len(candidates),
               "unique_source_bytes": sum(o["bytes"] for o in originals.values()),
               "candidate_chars": sum(o["candidate_chars"] for o in originals.values()),
               "by_format": by_format, "by_kind": by_kind, "by_text_role": by_role}
    if primary is not None:
        budgets = []
        for src, o in originals.items():
            chars = sum(u["chars"] for u in o["units"] if u["tier"] == "primary" and u.get("parent_unit_id") not in primary)
            budgets.append({"source_version_id": src, "paths": sorted(o["paths"]), "primary_chars": chars})
        summary["primary_chars"] = sum(o["primary_chars"] for o in budgets)
        summary["on_demand_chars"] = summary["candidate_chars"] - summary["primary_chars"]
        summary["largest_primary_sources"] = sorted(budgets, key=lambda o: (-o["primary_chars"], o["source_version_id"]))[:5]
        if 'required_evidence_ranges' in task:
            summary['primary_whole_unit_chars'] = summary['primary_chars']
            summary['primary_chars'] = task['planned_range_chars']
            summary['required_range_count'] = sum(len(rs) for rs in task['required_evidence_ranges'].values())
            summary['on_demand_chars'] = summary['candidate_chars'] - summary['primary_chars']
            for budget in budgets:
                budget['primary_whole_unit_chars'] = budget['primary_chars']
                budget['primary_chars'] = sum(
                    u.get('planned_chars', 0) for u in originals[budget['source_version_id']]['units'])
            summary['largest_primary_sources'] = sorted(
                budgets, key=lambda o: (-o['primary_chars'], o['source_version_id']))[:5]
    metadata_only = frozen.index.get("metadata_only_materials", {})
    if metadata_only:
        summary["package_result_data"] = {"index": "result_samples.json", "paths": len(metadata_only),
                                          "allocated_candidate_chars": 0}
    texts = {tid: {"kind": frozen.assets.texts[tid].raw["kind"], "owner": frozen.plan["ownership"]["texts"][tid]}
             for tid in sorted(owned | readonly)}
    value = {"version": 1, "plan_id": frozen.plan["plan_id"], "shard_id": sid, "summary": summary,
             "schema_alignment": task.get("schema_alignment"), "physical_tables": nodes,
             "pipelines": pipelines,
             "text_assets": texts, "originals": originals}
    if "edge_paths" in task:
        value["edge_paths"] = task["edge_paths"]
        value["lineage_hops"] = task["lineage_hops"]
    dest = folder / "materials.json"
    write_json(dest, value)
    return file_hash(dest)


def edge_paths(index, edge_id):
    if edge_id not in index.get("edge_paths", {}):
        raise ValueError("Choose an owned lineage edge in a dispatch with a physical step index")
    return {"edge_id": edge_id, "paths": [[{"hop_id": hid, **index["lineage_hops"][hid]} for hid in chain]
                                          for chain in index["edge_paths"][edge_id]]}


def browse(index, *, path=None, table=None, text_id=None, kind=None, tier=None):
    if path is None and table is None and text_id is None and kind is None and tier is None:
        summary = index["summary"]
        return {**summary, "by_text_role": {role: summary["by_text_role"].get(role, _metrics())
                                           for role in ("owned", "readonly", "shared", "other")}}
    prefix = PurePosixPath(path.replace("\\", "/")) if path else None
    names = set()
    result = {}
    instance = None
    if table:
        query = normalize_table_identifier(table)["canonical"]
        if "{" in query and "{" not in table and re.search(r"\d", table):
            instance = _physical(table)
        names.add(query)
        alignment = index.get("schema_alignment") or {}
        groups = [g for g in alignment.get("groups", []) if query in {g["canonical_name"], *g["physical_names"]}]
        for g in groups:
            names.update(g["physical_names"])
        result["groups"] = groups
        result["physical_tables"] = {n: {"writable": v["owner"] == index["shard_id"], **v}
                                     for n, v in index["physical_tables"].items() if n in names}
        result["code_ledger_coverage_note"] = (
            "code_ledger_actions 仅统计已解析的 SQL 写入/DDL/生命周期/搬运/参数动作；"
            "独立只读 SELECT 与 Python/文档中的文件或表读写不在 code_ledger 中，需结合 originals 中的单元核对。"
        )
    if text_id:
        result["text_asset"] = index["text_assets"].get(text_id)
    hits = []
    for source, original in index["originals"].items():
        paths = {p for p in original["paths"] if prefix is None or PurePosixPath(p).is_relative_to(prefix)}
        if not paths:
            continue
        slices = []
        for u in original["units"]:
            if ((tier and u.get("tier") != tier) or (kind and u["kind"] != kind) or (table and names.isdisjoint(u["table_hints"]))
                    or (text_id and text_id not in u["text_ids"])):
                continue
            matched_steps = []
            if table:
                for step in u.get("steps", ()):
                    endpoints = [step["physical_target"], *step["physical_reads"]]
                    if instance:
                        matched = any(_physical(n) == instance for n in endpoints)
                    else:
                        matched = any(normalize_table_identifier(n)["canonical"] in names for n in endpoints)
                    if matched:
                        matched_steps.append(step)
                if instance and ("steps" in u and not matched_steps):
                    continue
            matching_paths = sorted(paths.intersection(u.get("paths", original["paths"])))
            if matching_paths:
                row = {"paths": matching_paths, **{k: u[k] for k in
                       ("unit_id", "kind", "format", "chars", "locator", "text_role", "text_ids", "ddl_tables",
                        "tier", "reasons", "parent_unit_id", "same_body_as_primary", "required_ranges",
                        "required_range_count", "planned_chars", "reading_supports", "version_diff") if k in u}}
                if table and "steps" in u:
                    row["steps"] = matched_steps
                slices.append(row)
        if slices:
            paths_with_hits = sorted({p for u in slices for p in u["paths"]})
            slice_ids = {u["unit_id"] for u in slices}
            hit = {"original_paths": paths_with_hits, "source_version_id": source, "bytes": original["bytes"],
                   "unit_count": len(slices), "candidate_chars": sum(u["chars"] for u in slices
                                                                     if u.get("parent_unit_id") not in slice_ids)}
            if tier or table or text_id or any(PurePosixPath(p) == prefix for p in paths_with_hits):
                hit["units"] = slices
            hits.append(hit)
    result["originals"] = hits
    return result


def sql_summary(catalog, uid, context):
    meta = context["evidence"].get(uid)
    if not meta or meta["kind"] not in ("sql_statement", "sql_step"):
        raise ValueError("Choose a SQL evidence unit in this shard")
    snapshot = contained(catalog, meta["snapshot_path"])
    raw = contained(catalog, meta["text_path"]).read_bytes()
    if file_hash(snapshot) != meta["sha256"] or hashlib.sha256(raw).hexdigest() != meta["text_sha256"]:
        raise ValueError(f"Frozen evidence changed: {uid}")
    locator = meta["locator"]
    result = {"unit_id": uid, "source_version_id": meta["source_version_id"],
              "original_paths": meta["rel_paths"], "locator": locator}
    if uid in context.get('reading_plan', {}):
        rp = context['reading_plan'][uid]
        summary_rp = {
            'supports': rp.get('supports'),
            'planned_chars': rp.get('planned_chars'),
            'required_range_count': len(rp.get('required_ranges', [])),
            'required_ranges': rp.get('required_ranges', [])[:8],
        }
        if rp.get('version_diff'):
            vd = rp['version_diff']
            summary_rp['version_diff'] = {
                'baseline_unit_id': vd.get('baseline_unit_id'),
                'baseline_source_version_id': vd.get('baseline_source_version_id'),
                'variant_source_version_id': vd.get('variant_source_version_id'),
                'difference_count': vd.get('difference_count', len(vd.get('differences', []))),
                'semantic_equivalence': vd.get('semantic_equivalence'),
            }
        result['frozen_reading_plan'] = summary_rp
    if 'sql_structure' in meta:
        facts = meta['sql_structure']
        result['sql_structure'] = {
            'status': facts.get('status'),
            'table_dependency_status': facts.get('table_dependency_status'),
            'field_binding_status': facts.get('field_binding_status'),
            'writes': [
                {k: w[k] for k in ('op_type', 'physical_target', 'physical_reads', 'write_role', 'char_range', 'header_range') if k in w}
                for w in facts.get('writes', [])
            ],
            'lifecycle': facts.get('lifecycle', []),
            'query_block_count': facts.get('query_block_count', len(facts.get('query_blocks', []))),
            'field_candidate_count': len(facts.get('field_candidates', [])),
            'field_mapping_count': len(facts.get('field_mappings', [])),
            'literal_group_count': len(facts.get('literal_groups', [])),
            'diagnostics': facts.get('diagnostics', [])[:20],
            'diagnostic_count': len(facts.get('diagnostics', [])),
        }
    if "sql_steps" in meta or "sql_step" in meta:
        if "sql_outline" in meta:
            result["statement"] = meta["sql_outline"]
        result["static_writes"] = [meta["sql_step"]] if "sql_step" in meta else meta["sql_steps"]
        return result
    statements = extract_sql_outline(snapshot)["statements"]
    statement = next((s for s in statements if s["stmt_index"] == locator.get("statement_index")), None)
    if statement:
        result["statement"] = {k: statement[k] for k in ("op_type", "target_raw", "target_table", "source_tables")}
    lines = locator.get("lines")
    overlaps = lines and any(s is not statement and s["start_line"] <= lines[1] and lines[0] <= s["end_line"]
                             for s in statements)
    if overlaps:
        result["range_note"] = "多条语句共用物理行，请按 statement_index 核对，省略行范围内的写入推断。"
    elif lines and re.search(rb"\$?\{[A-Za-z_][\w]*\}", raw):
        # The routine-body scanner only recognizes static SQL identifiers.
        # Its partial identifier for e.g. foo_{YYYYMM} would look like a fact.
        result["range_note"] = "原文含参数化标识；语句概要保留原始表名和规范名，过程内写入需核对替换值。"
    elif lines:
        result["static_writes"] = [
            {**step, "start_line": lines[0] + step["start_line"] - 1,
             "end_line": lines[0] + step["end_line"] - 1} for step in static_writes(raw.decode("utf-8"))]
    return result


def main():
    from .shard_task_pack import pack_input

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("shard")
    parser.add_argument("--path", help="Original directory prefix or exact original file path")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--table", help="Qualified table name including schema")
    group.add_argument("--text", help="TextAsset ID to trace back to source files and locations")
    group.add_argument("--sql", metavar="UNIT_ID", help="Show static statement hints without issuing a read receipt")
    group.add_argument("--edge", metavar="EDGE_ID", help="Locate an owned edge's physical hops and evidence IDs")
    group.add_argument('--topology', action='store_true', help='Show the authorized macro graph')
    group.add_argument('--pipeline', metavar='NODE_ID', help='Explicitly expand one authorized pipeline')
    group.add_argument('--script-dag', metavar='TEXT_ID', help='Show versioned script steps')
    group.add_argument('--skeleton', nargs='?', const='', metavar='ASSET_OR_LOCAL_ID',
                       help='Page registered slots, edge-specific sources or local step diagnostics')
    group.add_argument('--plan-sql', metavar='UNIT_ID', help='Plan exact SQL reading ranges without receipts')
    group.add_argument('--diff-sql', nargs=2, metavar=('LEFT_UNIT', 'RIGHT_UNIT'), help='Compare frozen SQL structure; no read receipts')
    group.add_argument('--metrics', action='store_true', help='Report planned and actually delivered reading ranges')
    group.add_argument('--read-required', metavar='UNIT_ID', help='Read the frozen required ranges for one unit')
    group.add_argument('--read-step', metavar='STEP_ID', help='Read the ranges supporting one SQL step')
    group.add_argument('--read-edge', metavar='EDGE_ID', help='Read evidence for an owned edge')
    group.add_argument('--read-range', nargs=3, metavar=('UNIT_ID', 'START', 'END'), help='Read one Unicode half-open interval')
    group.add_argument('--read-manifest', type=Path, help='Read JSON list of {unit_id,char_range} requests')
    parser.add_argument('--compact-text', action='store_true', help='Print only unit/range and material text for a bounded reading window')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=20, help='Navigation page size (default: 20)')
    parser.add_argument('--local-id', help='Select one pipeline record; offset/limit then page its field and semantic lists')
    parser.add_argument('--todo-only', action='store_true', help='Filter pipeline query to records requiring semantic explanation')
    parser.add_argument('--purpose', choices=('structure', 'transformation', 'literal_lookup'), default='transformation')
    parser.add_argument('--literal', help='Literal value for --plan-sql --purpose literal_lookup')
    parser.add_argument("--kind", choices=("ddl", "sql", "data", "document", "result_data"))
    parser.add_argument("--tier", choices=("primary", "on_demand"), help="Filter to required or lookup-only evidence")
    args = parser.parse_args()
    if args.compact_text and not args.read_manifest:
        parser.error('--compact-text requires --read-manifest')
    try:
        pack, manifest, bundle, plan = pack_input(args.pack)
        task = manifest["tasks"].get(args.shard)
        if not task:
            raise ValueError("Shard outside this dispatch scope")
        if (args.sql or args.edge) and (args.path or args.kind or args.tier):
            raise ValueError("--sql/--edge take one identity; use the filters separately")
        folder = contained(pack, f"tasks/{args.shard}")
        query_mode = ('topology' if args.topology else 'pipeline' if args.pipeline else
                      'script-dag' if args.script_dag else 'skeleton' if args.skeleton is not None else None)
        read_mode = 'required' if args.read_required else 'step' if args.read_step else 'edge' if args.read_edge else None
        if query_mode:
            from .shard_queries import query_task
            result = query_task(pack, args.shard, query_mode,
                                args.pipeline or args.script_dag or args.skeleton or None,
                                offset=args.offset, limit=args.limit, local_id=args.local_id,
                                todo_only=args.todo_only)
        elif args.plan_sql:
            from .shard_queries import sql_reading_plan
            result = sql_reading_plan(pack, args.shard, args.plan_sql, purpose=args.purpose, literal=args.literal)
        elif args.diff_sql:
            from .shard_queries import compare_units
            result = compare_units(pack, args.shard, *args.diff_sql)
        elif args.metrics:
            from .shard_reads import reading_metrics
            result = reading_metrics(pack, args.shard)
        elif read_mode or args.read_range or args.read_manifest:
            from .shard_queries import read_requests
            from .shard_reads import serve_ranges
            if read_mode:
                requests = read_requests(pack, args.shard, read_mode, args.read_required or args.read_step or args.read_edge)
            elif args.read_range:
                uid, start, end = args.read_range
                requests = [{'unit_id': uid, 'char_range': [int(start), int(end)]}]
            else:
                requests = read_json(args.read_manifest)
            result = serve_ranges(pack, args.shard, requests)
        elif args.kind == "result_data":
            if args.table or args.text or args.tier:
                raise ValueError("Package-level result data has no assigned table or TextAsset")
            entries = {}
            if manifest.get("result_samples_hash"):
                path = contained(pack, "result_samples.json")
                if file_hash(path) != manifest["result_samples_hash"]:
                    raise ValueError("Package result sample index changed")
                entries = read_json(path)["materials"]
            prefix = PurePosixPath((args.path or "").replace("\\", "/"))
            result = {"scope": "package_metadata_only", "materials": {p: info for p, info in entries.items()
                                                                     if PurePosixPath(p).is_relative_to(prefix)}}
        elif args.sql:
            context = read_json(contained(folder, "context.json"))
            if canonical_hash(context) != task["context_hash"]:
                raise ValueError("Task context changed")
            result = sql_summary(contained(bundle, plan["candidate_catalog"]), args.sql, context)
        else:
            source = contained(folder, "materials.json")
            if not task.get("materials_hash") or file_hash(source) != task["materials_hash"]:
                raise ValueError("Material index absent or changed; generate a new dispatch pack")
            index = read_json(source)
            result = (edge_paths(index, args.edge) if args.edge else
                      browse(index, path=args.path, table=args.table, text_id=args.text, kind=args.kind, tier=args.tier))
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    if args.compact_text:
        for item in result:
            lo, hi = item["char_range"]
            print(f"{item['unit_id']} [{lo}:{hi}]\n{item['text']}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
