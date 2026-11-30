"""Phase 1 fact enrichment: statement-level read/write role recovery, long-SQL logical unit
splitting, candidate outcome anchor inventory, and read-only external reference mapping.

All functions in this module are strictly deterministic, domain-agnostic (zero hardcoded
business table or folder names), and never mutate the frozen case input directory.
External reference mappings are strictly marked for evaluation/audit use only and must
never be injected into controlled feature projections (`project_features`).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import csv
from pathlib import Path
import re
from typing import Any

from ..engine import normalize_table_identifier
from ..probes import decode_bytes_auto, extract_sql_outline
from ..processing_contracts import canonical_hash, stable_id
from ..schema_alignment import resolve_alignment
from .contracts import contained, load_case, separate, write_json
from .sql_writes import static_writes

PHASE1_SCHEMA_VERSION = "phase1-fact-enrichment-1"
FACT_ENRICHMENT_VERSION = "1.1"

_EXTRA_SQL_OP_RE = re.compile(
    r"\b(?:(truncate)\s+table"
    r"|(alter)\s+table"
    r"|(update)"
    r"|(merge)\s+into"
    r"|(analyze)(?:\s+table)?"
    r"|(load)\s+data\s+[^\n;]*?\binto\s+table)"
    r"\s+(?:if\s+exists\s+)?([a-zA-Z0-9_$.`\"'{}]+)",
    re.IGNORECASE,
)

_WRITE_OP_TYPES = frozenset({
    "CREATE_TABLE",
    "CREATE_VIEW",
    "INSERT_INTO",
    "INSERT_OVERWRITE_TABLE",
    "INSERT_OVERWRITE",
    "LOAD_DATA",
    "UPDATE",
    "MERGE_INTO",
    "DELETE",
    "TRUNCATE_TABLE",
    "ALTER_TABLE",
})
_DATA_MUTATION_OP_TYPES = frozenset({
    "DELETE",
    "INSERT_INTO",
    "INSERT_OVERWRITE_TABLE",
    "INSERT_OVERWRITE",
    "LOAD_DATA",
    "UPDATE",
    "MERGE_INTO",
})
_DDL_ONLY_OP_TYPES = frozenset({
    "CREATE_TABLE",
    "CREATE_VIEW",
    "DROP_TABLE",
    "TRUNCATE_TABLE",
    "ALTER_TABLE",
})
_ROUTINE_OP_TYPES = frozenset({
    "CREATE_FUNCTION",
    "CREATE_PROCEDURE",
})


def _schema_alias_map(schema_alignment: dict | None) -> dict[str, str]:
    resolved = resolve_alignment(schema_alignment)
    return {
        schema: group["canonical_schema"]
        for group in resolved["groups"]
        for schema in group["schemas"]
    }


def canonicalize_table_name(name: str | None, aliases: dict[str, str]) -> str | None:
    """Canonicalize a normalized table identifier under optional schema equivalence."""
    if not name:
        return None
    lowered = name.strip().casefold()
    if not lowered:
        return None
    schema, dot, table = lowered.rpartition(".")
    if not dot:
        return table
    return f"{aliases.get(schema, schema)}.{table}"


def _build_logical_table_index(case: dict, aliases: dict[str, str]) -> dict[str, Any]:
    """Map physical tables and macro temp_pipeline nodes in `case` to aligned logical identities."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    target_set = set(case.get("target_node_ids", []))
    pipe_by_id = {p["node_id"]: p for p in case.get("pipeline_nodes", [])}
    for table in case.get("tables", []):
        cname = canonicalize_table_name(table["table_name"], aliases)
        grouped[cname].append(table)

    by_canonical_name: dict[str, dict[str, Any]] = {}
    by_logical_id: dict[str, dict[str, Any]] = {}
    physical_to_logical_id: dict[str, str] = {}
    physical_name_to_logical_id: dict[str, str] = {}

    for cname, members in sorted(grouped.items()):
        natives = sorted(m["node_id"] for m in members)
        targets = sorted(m["node_id"] for m in members if m["node_id"] in target_set)
        is_pipeline = all(
            m.get("metadata", {}).get("object_kind") == "temp_pipeline" for m in members
        )
        if is_pipeline:
            logical_id = (targets or natives)[0]
        elif aliases:
            logical_id = "obj_" + canonical_hash(["logical_table", cname])[:24]
        else:
            logical_id = (targets or natives)[0]
        lifecycles = sorted({
            m.get("sql_facts", {}).get("table_lifecycle", "unknown")
            for m in members
        })
        doc_mentions = [
            mention
            for m in members
            for mention in m.get("sql_facts", {}).get("doc_mentions", [])
        ]
        fields = {
            f["field_id"]: f
            for m in members
            for f in m.get("metadata", {}).get("fields", [])
            if isinstance(f, dict) and "field_id" in f
        }
        evidence_unit_ids = sorted({
            uid for m in members for uid in m.get("evidence_unit_ids", [])
        })
        entry = {
            "logical_node_id": logical_id,
            "canonical_name": cname,
            "object_kind": "temp_pipeline" if is_pipeline else "table",
            "is_core_target": bool(targets),
            "primary_native_id": (targets or natives)[0],
            "native_ids": natives,
            "target_native_ids": targets,
            "physical_names": sorted(m["table_name"] for m in members),
            "lifecycles": lifecycles,
            "doc_mention_count": len(doc_mentions),
            "field_count": len(fields),
            "evidence_unit_ids": evidence_unit_ids,
            "pipeline_meta": pipe_by_id.get(logical_id) if is_pipeline else None,
        }
        by_canonical_name[cname] = entry
        by_logical_id[logical_id] = entry
        for m in members:
            physical_to_logical_id[m["node_id"]] = logical_id
            physical_name_to_logical_id[m["table_name"].casefold()] = logical_id

    return {
        "by_canonical_name": by_canonical_name,
        "by_logical_id": by_logical_id,
        "physical_to_logical_id": physical_to_logical_id,
        "physical_name_to_logical_id": physical_name_to_logical_id,
    }


def _family_by_unit_id(case: dict) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = defaultdict(list)
    for fam in case.get("families", []):
        fid = fam["family_id"]
        for uid in fam.get("evidence_unit_ids", []):
            mapping[uid].append(fid)
    return {uid: sorted(set(fids)) for uid, fids in mapping.items()}


def recover_sql_statement_roles(
    case_root: str | Path,
    case: dict,
    *,
    schema_alignment: dict | None = None,
) -> dict[str, Any]:
    """Recover explicit statement-level read/write table roles for all SQL evidence units."""
    root = Path(case_root).resolve()
    aliases = _schema_alias_map(schema_alignment)
    table_index = _build_logical_table_index(case, aliases)
    by_cname = table_index["by_canonical_name"]
    unit_families = _family_by_unit_id(case)

    sources = {s["source_version_id"]: s for s in case.get("sources", [])}
    sql_units = [u for u in case.get("evidence_units", []) if u.get("kind") == "sql_statement"]
    units_by_source: dict[str, list[dict]] = defaultdict(list)
    for unit in sql_units:
        units_by_source[unit["source_version_id"]].append(unit)

    statement_records: dict[str, dict[str, Any]] = {}
    op_counter: Counter[str] = Counter()

    for src_id, units in sorted(units_by_source.items()):
        src_meta = sources.get(src_id)
        outline_by_idx: dict[int, dict[str, Any]] = {}
        source_lines: list[str] = []
        if src_meta and src_meta.get("snapshot_path"):
            snap_path = contained(root, src_meta["snapshot_path"])
            if snap_path.is_file():
                outline = extract_sql_outline(snap_path)
                outline_by_idx = {st["stmt_index"]: st for st in outline["statements"]}
                text, _ = decode_bytes_auto(snap_path.read_bytes())
                source_lines = text.splitlines()

        for unit in sorted(units, key=lambda u: (u.get("locator", {}).get("statement_index", 0), u["unit_id"])):
            uid = unit["unit_id"]
            loc = unit.get("locator", {})
            stmt_idx = loc.get("statement_index")
            lines_span = loc.get("lines", [1, 1])
            start_ln, end_ln = int(lines_span[0]), int(lines_span[-1])

            if source_lines and 1 <= start_ln <= end_ln <= len(source_lines):
                raw_fragment = "\n".join(source_lines[start_ln - 1 : end_ln])
            else:
                unit_path = contained(root, unit["text_path"])
                raw_fragment = unit_path.read_text(encoding="utf-8")

            clean_code = re.sub(r"/\*.*?\*/|--[^\n]*", " ", raw_fragment, flags=re.S).strip()
            st = outline_by_idx.get(stmt_idx) if stmt_idx is not None else None

            op_type = st["op_type"] if st else "SELECT_OR_OTHER"
            target_raw = st["target_table"] if st else None
            source_raw_list = list(st["source_tables"]) if st else []
            comment_summary = st.get("comment_summary", "") if st else ""

            if op_type == "SELECT_OR_OTHER" and clean_code:
                m_extra = _EXTRA_SQL_OP_RE.search(clean_code)
                if m_extra:
                    target_raw = normalize_table_identifier(m_extra.group(7))["canonical"]
                    if m_extra.group(1):
                        op_type = "TRUNCATE_TABLE"
                    elif m_extra.group(2):
                        op_type = "ALTER_TABLE"
                    elif m_extra.group(3):
                        op_type = "UPDATE"
                    elif m_extra.group(4):
                        op_type = "MERGE_INTO"
                    elif m_extra.group(5):
                        op_type = "ANALYZE_TABLE"
                    elif m_extra.group(6):
                        op_type = "LOAD_DATA"

            norm_target = target_raw.casefold() if target_raw else None
            norm_sources = [s.casefold() for s in source_raw_list if s]

            if op_type == "DELETE" and norm_target and norm_sources == [norm_target]:
                norm_sources = []

            is_routine = op_type in _ROUTINE_OP_TYPES
            is_write = op_type in _WRITE_OP_TYPES and not is_routine
            is_ddl_only = op_type in _DDL_ONLY_OP_TYPES and not (
                op_type in {"CREATE_TABLE", "CREATE_VIEW"} and bool(norm_sources)
            )

            write_tables = [norm_target] if (is_write and norm_target) else []
            c_target = canonicalize_table_name(norm_target, aliases) if norm_target else None
            c_writes = [c_target] if (is_write and c_target) else []

            read_tables = sorted({
                s for s in norm_sources
                if s and (not is_write or s != norm_target)
            })
            c_reads = sorted({
                canonicalize_table_name(s, aliases)
                for s in norm_sources
                if canonicalize_table_name(s, aliases)
                and (not is_write or canonicalize_table_name(s, aliases) != c_target)
            })
            all_c_reads = sorted({
                canonicalize_table_name(s, aliases)
                for s in norm_sources
                if canonicalize_table_name(s, aliases)
            })

            if c_target and not is_routine:
                subject_table = c_target
            elif op_type == "SELECT_OR_OTHER" and len(all_c_reads) == 1:
                subject_table = all_c_reads[0]
            else:
                subject_table = None

            write_node_ids = sorted({
                by_cname[c]["logical_node_id"] for c in c_writes if c in by_cname
            })
            read_node_ids = sorted({
                by_cname[c]["logical_node_id"] for c in c_reads if c in by_cname
            })

            op_counter[op_type] += 1
            statement_records[uid] = {
                "unit_id": uid,
                "source_version_id": src_id,
                "family_ids": unit_families.get(uid, []),
                "rel_path": unit.get("rel_path", ""),
                "rel_paths": sorted(set(unit.get("rel_paths", [unit.get("rel_path", "")]))),
                "statement_index": stmt_idx,
                "line_span": [start_ln, end_ln],
                "char_count": unit.get("char_count", len(raw_fragment)),
                "op_type": op_type,
                "is_write_op": is_write,
                "is_ddl_only_op": is_ddl_only,
                "is_routine_op": is_routine,
                "write_tables": write_tables,
                "read_tables": read_tables,
                "canonical_write_tables": c_writes,
                "canonical_read_tables": c_reads,
                "all_canonical_read_tables": all_c_reads,
                "write_node_ids": write_node_ids,
                "read_node_ids": read_node_ids,
                "subject_table": subject_table,
                "routine_name": c_target if is_routine else None,
                "comment_summary": comment_summary,
            }
            if is_routine:
                outer = statement_records[uid]
                steps = []
                for index, op in enumerate(static_writes(raw_fragment), 1):
                    name = canonicalize_table_name(op['target'], aliases)
                    reads = sorted({canonicalize_table_name(t, aliases) for t in op['reads']} - {name})
                    steps.append({**outer, 'body_index': index, 'routine_scope': stable_id('routine', [uid, op['routine_index']]),
                                  'op_type': op['op_type'],
                                  'is_routine_op': False, 'is_write_op': True, 'is_ddl_only_op': not op['mutation'],
                                  'write_tables': [op['target']], 'read_tables': op['reads'],
                                  'canonical_write_tables': [name], 'canonical_read_tables': reads,
                                  'all_canonical_read_tables': reads, 'subject_table': name,
                                  'write_node_ids': [by_cname[name]['logical_node_id']] if name in by_cname else [],
                                  'read_node_ids': [by_cname[t]['logical_node_id'] for t in reads if t in by_cname],
                                  'line_span': [start_ln + op['start_line'] - 1, start_ln + op['end_line'] - 1],
                                  'char_count': op['char_count']})
                if steps:
                    for key in ('write_tables', 'canonical_write_tables', 'write_node_ids', 'read_tables',
                                'canonical_read_tables', 'all_canonical_read_tables', 'read_node_ids'):
                        outer[key] = sorted({item for step in steps for item in step[key]})
                    outer['body_steps'] = steps

    return {
        "total_sql_statement_units": len(statement_records),
        "operation_type_counts": dict(sorted(op_counter.items())),
        "statements_with_write_tables": sum(1 for r in statement_records.values() if r["canonical_write_tables"]),
        "statements_with_read_tables": sum(1 for r in statement_records.values() if r["canonical_read_tables"]),
        "statements": statement_records,
    }


def build_sql_logical_units(
    case: dict,
    statement_roles: dict[str, Any],
    *,
    schema_alignment: dict | None = None,
) -> dict[str, Any]:
    """Group consecutive SQL statements per source snapshot into mid-granularity SQL logical units."""
    aliases = _schema_alias_map(schema_alignment)
    table_index = _build_logical_table_index(case, aliases)
    by_cname = table_index["by_canonical_name"]

    statements_map: dict[str, dict[str, Any]] = statement_roles["statements"]
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in statements_map.values():
        by_source[rec["source_version_id"]].extend(rec.get('body_steps') or [rec])

    logical_units: list[dict[str, Any]] = []
    intra_file_edges: list[dict[str, Any]] = []
    unit_type_counts: Counter[str] = Counter()

    for src_id, stmts in sorted(by_source.items()):
        ordered = sorted(stmts, key=lambda x: (x["statement_index"] or 0, x["line_span"][0], x["unit_id"]))
        groups: list[list[dict[str, Any]]] = []
        for st in ordered:
            if not groups:
                groups.append([st])
                continue
            prev_group = groups[-1]
            if st.get('routine_scope') != prev_group[-1].get('routine_scope'):
                groups.append([st])
                continue
            prev_subj = next((x["subject_table"] for x in reversed(prev_group) if x["subject_table"]), None)
            prev_all_select = all(x["op_type"] == "SELECT_OR_OTHER" and not x["is_write_op"] for x in prev_group)
            prev_reads = prev_group[-1]["all_canonical_read_tables"]

            # 1. Table-less procedural/comment fragment attaches to preceding block
            if (
                st["op_type"] == "SELECT_OR_OTHER"
                and not st["all_canonical_read_tables"]
                and not st["subject_table"]
            ):
                prev_group.append(st)
                continue

            # 2. Consecutive statements acting on the same canonical subject table
            if st["subject_table"] and prev_subj == st["subject_table"] and not st["is_routine_op"]:
                prev_group.append(st)
                continue

            # 3. Consecutive read-only SELECTs querying the exact same non-empty table set
            if (
                st["op_type"] == "SELECT_OR_OTHER"
                and prev_all_select
                and st["all_canonical_read_tables"]
                and st["all_canonical_read_tables"] == prev_reads
            ):
                prev_group.append(st)
                continue

            groups.append([st])

        file_units: list[dict[str, Any]] = []
        for idx, grp in enumerate(groups, start=1):
            stmt_ids = [x["unit_id"] for x in grp]
            parts = [(x['unit_id'], x['body_index']) if 'body_index' in x else x['unit_id'] for x in grp]
            l_id = stable_id("sqlunit", [src_id, parts])
            ops = [x["op_type"] for x in grp]
            ops_set = set(ops)
            c_writes = sorted({w for x in grp for w in x["canonical_write_tables"]})
            c_reads = sorted({
                r for x in grp for r in (
                    x["canonical_read_tables"] if x["is_write_op"] else x["all_canonical_read_tables"]
                )
                if r not in c_writes
            })
            p_writes = sorted({w for x in grp for w in x["write_tables"]})
            p_reads = sorted({r for x in grp for r in x["read_tables"] if r not in p_writes})

            if ops_set & _ROUTINE_OP_TYPES:
                u_type = "routine_definition"
            elif c_writes and (c_reads or (ops_set & _DATA_MUTATION_OP_TYPES)):
                u_type = "table_transformation"
            elif c_writes or (ops_set & _DDL_ONLY_OP_TYPES):
                u_type = "ddl_definition"
            else:
                u_type = "query_or_check"

            unit_type_counts[u_type] += 1
            subj = next((x["subject_table"] for x in grp if x["subject_table"]), None)
            comments = [x["comment_summary"] for x in grp if x.get("comment_summary")]

            lu_record = {
                "logical_unit_id": l_id,
                "routine_scope": grp[0].get('routine_scope'),
                "source_version_id": src_id,
                "unit_index_in_file": idx,
                "unit_type": u_type,
                "family_ids": sorted({fid for x in grp for fid in x["family_ids"]}),
                "rel_paths": sorted({p for x in grp for p in x["rel_paths"] if p}),
                "statement_unit_ids": stmt_ids,
                "statement_count": len(stmt_ids),
                "statement_indices": [x["statement_index"] for x in grp if x["statement_index"] is not None],
                "line_span": [grp[0]["line_span"][0], grp[-1]["line_span"][1]],
                "char_count": sum(x["char_count"] for x in grp),
                "op_types": sorted(ops_set),
                "primary_subject_table": subj,
                "write_tables": p_writes,
                "read_tables": p_reads,
                "canonical_write_tables": c_writes,
                "canonical_read_tables": c_reads,
                "write_node_ids": sorted({by_cname[c]["logical_node_id"] for c in c_writes if c in by_cname}),
                "read_node_ids": sorted({by_cname[c]["logical_node_id"] for c in c_reads if c in by_cname}),
                "comment_headers": comments[:3],
            }
            logical_units.append(lu_record)
            file_units.append(lu_record)

        # Build intra-file directed step edges between logical units in the same SQL file
        writers_by_scope = defaultdict(dict)
        for lu in file_units:
            latest_writer_for_table = writers_by_scope[lu['routine_scope']]
            for r_tbl in lu["canonical_read_tables"]:
                if r_tbl in latest_writer_for_table:
                    up_lu_id = latest_writer_for_table[r_tbl]
                    if up_lu_id != lu["logical_unit_id"]:
                        intra_file_edges.append({
                            "source_version_id": src_id,
                            "from_logical_unit_id": up_lu_id,
                            "to_logical_unit_id": lu["logical_unit_id"],
                            "via_canonical_table": r_tbl,
                            "via_logical_node_id": by_cname[r_tbl]["logical_node_id"] if r_tbl in by_cname else None,
                        })
            for w_tbl in lu["canonical_write_tables"]:
                if lu["unit_type"] == "table_transformation":
                    latest_writer_for_table[w_tbl] = lu["logical_unit_id"]

    # Bind internal transformation logical units of macro temp_pipeline nodes to their pipeline target
    # so collapsed pipeline steps do not leak onto physical tables via schema alignment or forward tracing.
    by_lid = table_index["by_logical_id"]
    p2l = table_index["physical_to_logical_id"]
    pipeline_entries = [
        info for info in by_lid.values() if info.get("object_kind") == "temp_pipeline"
    ]
    if pipeline_entries:
        by_u = {u["unit_id"]: u for u in case.get("evidence_units", [])}
        routine_uids = {
            uid for uid, r in statements_map.items() if r.get("is_routine_op")
        }
        for p_entry in pipeline_entries:
            pipe_lid = p_entry["logical_node_id"]
            pipe_cname = p_entry["canonical_name"]
            pm = p_entry.get("pipeline_meta") or {}
            out_lids = {
                p2l[nid] for nid in pm.get("output_node_ids", []) if nid in p2l
            }
            raw_eids = set(p_entry.get("evidence_unit_ids", []))
            non_routine_eids = raw_eids - routine_uids
            spans_by_src: dict[str, list[list[int]]] = defaultdict(list)
            for uid in raw_eids:
                if uid in routine_uids:
                    continue
                u = by_u.get(uid)
                if u and u.get("locator", {}).get("lines"):
                    spans_by_src[u["source_version_id"]].append(u["locator"]["lines"])
            for lu in logical_units:
                if lu["unit_type"] != "table_transformation":
                    continue
                if set(lu["write_node_ids"]) & out_lids:
                    continue
                ls, le = lu["line_span"]
                matched_stmt = bool(set(lu["statement_unit_ids"]) & non_routine_eids)
                matched_span = lu["source_version_id"] in spans_by_src and any(
                    max(ls, s[0]) <= min(le, s[-1])
                    for s in spans_by_src[lu["source_version_id"]]
                )
                if matched_stmt or matched_span:
                    lu["canonical_write_tables"] = [pipe_cname]
                    lu["write_node_ids"] = [pipe_lid]
                    lu["primary_subject_table"] = pipe_cname

    # Trace forward along table transformations so ephemeral/intermediate steps bind to their downstream core targets
    forward_table_adj: dict[str, set[str]] = defaultdict(set)
    for lu in logical_units:
        if lu["unit_type"] == "table_transformation":
            for w_tbl in lu["canonical_write_tables"]:
                for r_tbl in lu["canonical_read_tables"]:
                    if r_tbl and r_tbl != w_tbl:
                        forward_table_adj[r_tbl].add(w_tbl)

    for lu in logical_units:
        if lu["write_node_ids"]:
            lu["downstream_target_node_ids"] = list(lu["write_node_ids"])
            lu["effective_target_node_ids"] = list(lu["write_node_ids"])
            continue
        visited_tbls: set[str] = set()
        stack_tbls = list(lu["canonical_write_tables"])
        reached_lids: set[str] = set()
        while stack_tbls:
            curr_t = stack_tbls.pop()
            if curr_t in visited_tbls:
                continue
            visited_tbls.add(curr_t)
            if curr_t in by_cname:
                reached_lids.add(by_cname[curr_t]["logical_node_id"])
            else:
                stack_tbls.extend(forward_table_adj.get(curr_t, ()))
        lu["downstream_target_node_ids"] = sorted(reached_lids)
        lu["effective_target_node_ids"] = sorted(reached_lids)

    return {
        "total_sql_logical_units": len(logical_units),
        "source_version_count": len(by_source),
        "compression_ratio_from_statements": round(
            len(statements_map) / max(1, len(logical_units)), 4
        ),
        "unit_type_counts": dict(sorted(unit_type_counts.items())),
        "intra_file_step_edge_count": len(intra_file_edges),
        "logical_units": logical_units,
        "intra_file_step_edges": intra_file_edges,
    }


def extract_candidate_outcome_anchors(
    case: dict,
    statement_roles: dict[str, Any],
    sql_logical_units: dict[str, Any],
    *,
    schema_alignment: dict | None = None,
) -> dict[str, Any]:
    """Identify candidate outcome anchors and structural role tiers across aligned logical tables."""
    aliases = _schema_alias_map(schema_alignment)
    table_index = _build_logical_table_index(case, aliases)
    by_cname = table_index["by_canonical_name"]
    by_lid = table_index["by_logical_id"]

    core_lids = {lid for lid, info in by_lid.items() if info["is_core_target"]}

    # Track statement & logical unit associations per canonical table name
    raw_upstreams: dict[str, set[str]] = defaultdict(set)
    raw_downstreams: dict[str, set[str]] = defaultdict(set)
    write_ops_by_cname: dict[str, set[str]] = defaultdict(set)
    transform_lu_by_cname: dict[str, list[str]] = defaultdict(list)
    ddl_lu_by_cname: dict[str, list[str]] = defaultdict(list)
    read_lu_by_cname: dict[str, list[str]] = defaultdict(list)
    query_check_lu_by_cname: dict[str, list[str]] = defaultdict(list)

    for st in (step for record in statement_roles["statements"].values()
               for step in record.get('body_steps') or [record]):
        if not st["is_write_op"]:
            continue
        for w in st["canonical_write_tables"]:
            write_ops_by_cname[w].add(st["op_type"])
            for r in st["canonical_read_tables"]:
                if r and r != w:
                    raw_upstreams[w].add(r)
                    raw_downstreams[r].add(w)

    for edge in case.get("sql_view", {}).get("compressed_lineage_edges", []):
        u = canonicalize_table_name(edge.get("from_table"), aliases)
        v = canonicalize_table_name(edge.get("to_table"), aliases)
        if u and v and u != v:
            raw_upstreams[v].add(u)
            raw_downstreams[u].add(v)

    for lu in sql_logical_units["logical_units"]:
        lid = lu["logical_unit_id"]
        utype = lu["unit_type"]
        if utype == "table_transformation":
            for w in lu["canonical_write_tables"]:
                transform_lu_by_cname[w].append(lid)
            for r in lu["canonical_read_tables"]:
                read_lu_by_cname[r].append(lid)
        elif utype == "ddl_definition":
            for w in lu["canonical_write_tables"]:
                ddl_lu_by_cname[w].append(lid)
        elif utype == "query_or_check":
            for r in lu["canonical_read_tables"]:
                query_check_lu_by_cname[r].append(lid)
            if lu["primary_subject_table"]:
                query_check_lu_by_cname[lu["primary_subject_table"]].append(lid)

    # Compress paths through unrepresented intermediate/ephemeral tables to represented logical tables
    # For macro_case (when `macro_graph` is present), use the sealed macro_graph lineage edges
    # directly so collapsed pipeline steps never leak back through schema alignment or temp tables.
    rep_upstreams: dict[str, set[str]] = defaultdict(set)
    rep_downstreams: dict[str, set[str]] = defaultdict(set)
    p2l = table_index["physical_to_logical_id"]
    if case.get("macro_graph") and case["macro_graph"].get("edges"):
        for edge in case["macro_graph"]["edges"]:
            if edge.get("kind") != "lineage":
                continue
            u_lid = p2l.get(edge.get("from_node_id"))
            v_lid = p2l.get(edge.get("to_node_id"))
            if u_lid and v_lid and u_lid != v_lid:
                rep_upstreams[v_lid].add(u_lid)
                rep_downstreams[u_lid].add(v_lid)
    else:
        for cname, info in by_cname.items():
            target_lid = info["logical_node_id"]
            visited: set[str] = set()
            stack = list(raw_upstreams.get(cname, ()))
            while stack:
                curr = stack.pop()
                if curr in visited or curr == cname:
                    continue
                visited.add(curr)
                if curr in by_cname:
                    src_lid = by_cname[curr]["logical_node_id"]
                    if src_lid != target_lid:
                        rep_upstreams[target_lid].add(src_lid)
                        rep_downstreams[src_lid].add(target_lid)
                else:
                    stack.extend(raw_upstreams.get(curr, ()))

    # Family read/write mapping on aligned logical tables
    written_by_fams: dict[str, set[str]] = defaultdict(set)
    read_by_fams: dict[str, set[str]] = defaultdict(set)
    for fam in case.get("families", []):
        fid = fam["family_id"]
        meta = fam.get("metadata", {})
        for r_name in meta.get("read_tables", []):
            c_r = canonicalize_table_name(r_name, aliases)
            if c_r in by_cname:
                read_by_fams[by_cname[c_r]["logical_node_id"]].add(fid)
        for w_name in meta.get("written_tables", []):
            c_w = canonicalize_table_name(w_name, aliases)
            if c_w in by_cname:
                written_by_fams[by_cname[c_w]["logical_node_id"]].add(fid)

    # Wire explicit macro_graph / pipeline_meta edges and family sets for temp_pipeline nodes
    p2l = table_index["physical_to_logical_id"]
    unit_families = _family_by_unit_id(case)
    lu_by_id = {lu["logical_unit_id"]: lu for lu in sql_logical_units["logical_units"]}
    for edge in case.get("macro_graph", {}).get("edges", []):
        if edge.get("kind") != "lineage":
            continue
        u_lid = p2l.get(edge.get("from_node_id"))
        v_lid = p2l.get(edge.get("to_node_id"))
        if u_lid and v_lid and u_lid != v_lid:
            rep_upstreams[v_lid].add(u_lid)
            rep_downstreams[u_lid].add(v_lid)

    for lid, info in by_lid.items():
        if info.get("object_kind") != "temp_pipeline":
            continue
        cname = info["canonical_name"]
        pm = info.get("pipeline_meta") or {}
        for in_nid in pm.get("input_node_ids", []):
            in_lid = p2l.get(in_nid)
            if in_lid and in_lid != lid:
                rep_upstreams[lid].add(in_lid)
                rep_downstreams[in_lid].add(lid)
        for out_nid in pm.get("output_node_ids", []):
            out_lid = p2l.get(out_nid)
            if out_lid and out_lid != lid:
                rep_downstreams[lid].add(out_lid)
                rep_upstreams[out_lid].add(lid)
        for uid in info.get("evidence_unit_ids", []):
            written_by_fams[lid].update(unit_families.get(uid, ()))
        for luid in transform_lu_by_cname.get(cname, ()):
            if luid in lu_by_id:
                written_by_fams[lid].update(lu_by_id[luid].get("family_ids", ()))
        for down_lid in rep_downstreams.get(lid, ()):
            read_by_fams[lid].update(written_by_fams.get(down_lid, ()))
        for in_lid in rep_upstreams.get(lid, ()):
            read_by_fams[in_lid].update(written_by_fams[lid])

    has_macro_graph = bool(case.get("macro_graph") and case["macro_graph"].get("edges"))
    core_tier_counts: Counter[str] = Counter()
    all_tier_counts: Counter[str] = Counter()
    signal_counts: Counter[str] = Counter()
    table_profiles: list[dict[str, Any]] = []

    for lid, info in sorted(by_lid.items(), key=lambda item: item[1]["canonical_name"]):
        cname = info["canonical_name"]
        is_core = info["is_core_target"]
        is_pipe = info.get("object_kind") == "temp_pipeline"
        w_fams = written_by_fams[lid]
        r_fams = read_by_fams[lid]
        ext_r_fams = r_fams - w_fams

        rep_in = rep_upstreams[lid]
        rep_out = rep_downstreams[lid]
        core_in = rep_in & core_lids
        core_out = rep_out & core_lids
        raw_in = raw_upstreams[cname]
        raw_out = raw_downstreams[cname]

        w_ops = sorted(write_ops_by_cname[cname])
        has_data_mutation = (
            is_pipe
            or bool(set(w_ops) & _DATA_MUTATION_OP_TYPES)
            or bool(rep_in)
            or (not has_macro_graph and bool(raw_in))
        )
        doc_cnt = info["doc_mention_count"]
        q_check_ids = sorted(set(query_check_lu_by_cname[cname]))

        signals: list[str] = []
        if is_core:
            if len(core_out) == 0 and has_data_mutation:
                signals.append("terminal_sink")
            if len(rep_in) >= 2 or len(raw_in) >= 2:
                signals.append("multi_source_convergence")
            if doc_cnt > 0:
                signals.append("documented_target")
            if len(ext_r_fams) >= 1:
                signals.append("cross_family_interface")
            if q_check_ids:
                signals.append("exported_by_query")
            if is_pipe:
                signals.append("macro_temp_pipeline")
            for s in signals:
                signal_counts[s] += 1

            if is_pipe:
                if len(core_out) == 0 and len(ext_r_fams) == 0:
                    role_tier = "primary_outcome_anchor"
                elif len(core_out) == 0 and len(ext_r_fams) >= 1:
                    role_tier = "shared_outcome_or_mart_anchor"
                else:
                    role_tier = "stage_interface_anchor"
            elif not has_data_mutation and len(core_out) == 0 and len(ext_r_fams) == 0:
                role_tier = "ddl_or_config_only"
            elif len(core_out) == 0 and len(ext_r_fams) == 0:
                role_tier = "primary_outcome_anchor"
            elif len(core_out) == 0 and len(ext_r_fams) >= 1:
                role_tier = "shared_outcome_or_mart_anchor"
            elif len(ext_r_fams) >= 1 or doc_cnt > 0 or len(core_in) >= 2:
                role_tier = "stage_interface_anchor"
            else:
                role_tier = "internal_chain_node"
            core_tier_counts[role_tier] += 1
        else:
            lc_set = set(info["lifecycles"])
            if "global_super_hub_upstreams" in lc_set:
                role_tier = "global_hub_upstream"
            elif "domain_specific_upstreams" in lc_set:
                role_tier = "domain_specific_upstream"
            else:
                role_tier = "ephemeral_or_shared_tmp"

        all_tier_counts[role_tier] += 1
        is_outcome_anchor_candidate = role_tier in {
            "primary_outcome_anchor",
            "shared_outcome_or_mart_anchor",
            "stage_interface_anchor",
        }
        requires_unique_shard = role_tier in {
            "primary_outcome_anchor",
            "internal_chain_node",
        }
        can_share_across_shards = role_tier in {
            "shared_outcome_or_mart_anchor",
            "stage_interface_anchor",
            "global_hub_upstream",
            "domain_specific_upstream",
            "ephemeral_or_shared_tmp",
            "ddl_or_config_only",
        }

        table_profiles.append({
            **info,
            "role_tier": role_tier,
            "is_outcome_anchor_candidate": is_outcome_anchor_candidate,
            "requires_unique_shard": requires_unique_shard,
            "can_share_across_shards": can_share_across_shards,
            "optional_or_deferred_candidate": role_tier == "ddl_or_config_only",
            "anchor_signals": signals,
            "write_ops": w_ops,
            "written_by_family_ids": sorted(w_fams),
            "read_by_family_ids": sorted(r_fams),
            "external_reader_family_ids": sorted(ext_r_fams),
            "raw_upstream_count": len(raw_in),
            "raw_downstream_count": len(raw_out),
            "represented_upstream_node_ids": sorted(rep_in),
            "represented_downstream_node_ids": sorted(rep_out),
            "core_upstream_node_ids": sorted(core_in),
            "core_downstream_node_ids": sorted(core_out),
            "transformation_logical_unit_ids": sorted(set(transform_lu_by_cname[cname])),
            "ddl_logical_unit_ids": sorted(set(ddl_lu_by_cname[cname])),
            "read_logical_unit_ids": sorted(set(read_lu_by_cname[cname])),
            "query_check_logical_unit_ids": q_check_ids,
        })

    directed_lineage_edges = [
        {"from_logical_node_id": u, "to_logical_node_id": v, "is_core_to_core": (u in core_lids and v in core_lids)}
        for v, up_set in sorted(rep_upstreams.items())
        for u in sorted(up_set)
    ]

    return {
        "total_logical_tables": len(table_profiles),
        "total_core_logical_tables": len(core_lids),
        "core_role_tier_counts": dict(sorted(core_tier_counts.items())),
        "all_role_tier_counts": dict(sorted(all_tier_counts.items())),
        "anchor_signal_counts": dict(sorted(signal_counts.items())),
        "candidate_outcome_anchor_count": sum(1 for p in table_profiles if p["is_outcome_anchor_candidate"]),
        "optional_or_deferred_core_table_count": sum(
            1 for p in table_profiles if p["is_core_target"] and p["optional_or_deferred_candidate"]
        ),
        "directed_lineage_edge_count": len(directed_lineage_edges),
        "directed_lineage_edges": directed_lineage_edges,
        "table_profiles": table_profiles,
    }


def _extract_prefix_code(label: str) -> str:
    m = re.match(r"^(\d{1,3})(?:[_.\-\s]|$)", label.strip())
    return m.group(1).zfill(2) if m else label.strip()[:16]


def map_external_reference(
    case: dict,
    reference_csv_path: str | Path,
    *,
    sql_logical_units: dict[str, Any] | None = None,
    anchor_inventory: dict[str, Any] | None = None,
    specific_dim1_codes: set[str] | list[str] | None = None,
    core_dim2_codes: set[str] | list[str] | None = None,
) -> dict[str, Any]:
    """Read-only adapter mapping an external reference CSV to case files, families, units, and tables.

    Supports both:
    - 6-column long format: `[dimension, code, category, organized_path, orig_rel_path, role]`
    - wide format with file path column and semicolon-separated category columns.
    """
    csv_path = Path(reference_csv_path).resolve()
    if not csv_path.is_file():
        raise ValueError(f"External reference CSV not found: {csv_path}")

    spec_dim1 = set(
        specific_dim1_codes
        if specific_dim1_codes is not None
        else {f"{i:02d}" for i in range(5, 19)}
    )
    core_dim2 = set(
        core_dim2_codes
        if core_dim2_codes is not None
        else {f"{i:02d}" for i in range(1, 14)}
    )

    raw_bytes = csv_path.read_bytes()
    text, _ = decode_bytes_auto(raw_bytes)
    rows = list(csv.reader(text.splitlines()))
    if len(rows) < 2:
        raise ValueError("External reference CSV must contain a header and at least one data row")

    headers = [h.strip() for h in rows[0]]
    data_rows = [r for r in rows[1:] if any(cell.strip() for cell in r)]

    file_records: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: {
            "dim1_all": set(),
            "dim1_specific": set(),
            "dim2_all": set(),
            "dim2_core": set(),
            "roles": set(),
        }
    )
    dimension_labels: list[str] = []

    # Detect 6-column long table vs wide table
    is_long_format = (
        len(headers) == 6
        and len({r[0].strip() for r in data_rows if len(r) >= 6}) <= 4
        and any(
            "/" in r[3] or "\\" in r[3] or "/" in r[4] or "\\" in r[4] or "." in r[4]
            for r in data_rows[:10]
            if len(r) >= 6
        )
    )

    if is_long_format:
        for r in data_rows:
            if len(r) < 6:
                continue
            dim, code_raw, cat_name, _org_path, orig_rel, role = [c.strip() for c in r[:6]]
            if dim not in dimension_labels:
                dimension_labels.append(dim)
            rel = orig_rel.replace("\\", "/")
            code = _extract_prefix_code(code_raw or cat_name)
            rec = file_records[rel]
            if dim == dimension_labels[0]:
                rec["dim1_all"].add(code)
                if code in spec_dim1:
                    rec["dim1_specific"].add(code)
            else:
                rec["dim2_all"].add(code)
                if code in core_dim2:
                    rec["dim2_core"].add(code)
            if role:
                rec["roles"].add(role)
    else:
        for r in data_rows:
            if not r:
                continue
            rel = r[0].strip().replace("\\", "/")
            rec = file_records[rel]
            if len(r) > 1:
                for item in r[1].split(";"):
                    if item.strip():
                        code = _extract_prefix_code(item)
                        rec["dim1_all"].add(code)
                        if code in spec_dim1:
                            rec["dim1_specific"].add(code)
            if len(r) > 2:
                for item in r[2].split(";"):
                    if item.strip():
                        code = _extract_prefix_code(item)
                        rec["dim2_all"].add(code)
                        if code in core_dim2:
                            rec["dim2_core"].add(code)

    case_files = set(case.get("source_files", {}).keys())
    matched_files = sorted(case_files & file_records.keys())
    unmatched_case_files = sorted(case_files - file_records.keys())
    extra_csv_files = sorted(file_records.keys() - case_files)

    serialized_files = {
        rel: {
            "in_frozen_case": rel in case_files,
            "dim1_all": sorted(info["dim1_all"]),
            "dim1_specific": sorted(info["dim1_specific"]),
            "dim2_all": sorted(info["dim2_all"]),
            "dim2_core": sorted(info["dim2_core"]),
            "roles": sorted(info["roles"]),
        }
        for rel, info in sorted(file_records.items())
    }

    family_mappings: dict[str, dict[str, Any]] = {}
    for fam in case.get("families", []):
        fid = fam["family_id"]
        f_paths = fam.get("metadata", {}).get("files", [])
        d1_all = sorted({c for p in f_paths for c in file_records.get(p, {}).get("dim1_all", ())})
        d1_spec = sorted({c for p in f_paths for c in file_records.get(p, {}).get("dim1_specific", ())})
        d2_all = sorted({c for p in f_paths for c in file_records.get(p, {}).get("dim2_all", ())})
        d2_core = sorted({c for p in f_paths for c in file_records.get(p, {}).get("dim2_core", ())})
        family_mappings[fid] = {
            "family_id": fid,
            "dim1_all": d1_all,
            "dim1_specific": d1_spec,
            "dim2_all": d2_all,
            "dim2_core": d2_core,
            "is_cross_cutting_only": len(d1_spec) == 0,
            "is_multi_scenario_shared": len(d1_spec) > 1,
        }

    document_mappings: dict[str, dict[str, Any]] = {}
    for doc in case.get("documents", []):
        did = doc["document_id"]
        d_paths = doc.get("rel_paths", [])
        d1_all = sorted({c for p in d_paths for c in file_records.get(p, {}).get("dim1_all", ())})
        d1_spec = sorted({c for p in d_paths for c in file_records.get(p, {}).get("dim1_specific", ())})
        d2_all = sorted({c for p in d_paths for c in file_records.get(p, {}).get("dim2_all", ())})
        d2_core = sorted({c for p in d_paths for c in file_records.get(p, {}).get("dim2_core", ())})
        document_mappings[did] = {
            "document_id": did,
            "dim1_all": d1_all,
            "dim1_specific": d1_spec,
            "dim2_all": d2_all,
            "dim2_core": d2_core,
            "is_global_or_cross_cutting_doc": len(d1_spec) == 0 or len(d1_spec) >= 3,
        }

    logical_unit_mappings: dict[str, dict[str, Any]] = {}
    if sql_logical_units:
        for lu in sql_logical_units.get("logical_units", []):
            luid = lu["logical_unit_id"]
            l_paths = lu.get("rel_paths", [])
            d1_spec = sorted({c for p in l_paths for c in file_records.get(p, {}).get("dim1_specific", ())})
            d2_core = sorted({c for p in l_paths for c in file_records.get(p, {}).get("dim2_core", ())})
            logical_unit_mappings[luid] = {
                "logical_unit_id": luid,
                "dim1_specific": d1_spec,
                "dim2_core": d2_core,
            }

    table_mappings: dict[str, dict[str, Any]] = {}
    if anchor_inventory:
        for prof in anchor_inventory.get("table_profiles", []):
            lid = prof["logical_node_id"]
            # Prefer writing families for core produced tables; fall back to reading families
            fids = prof["written_by_family_ids"] or prof["read_by_family_ids"]
            d1_spec = sorted({
                c for fid in fids for c in family_mappings.get(fid, {}).get("dim1_specific", ())
            })
            d2_core = sorted({
                c for fid in fids for c in family_mappings.get(fid, {}).get("dim2_core", ())
            })
            table_mappings[lid] = {
                "logical_node_id": lid,
                "canonical_name": prof["canonical_name"],
                "is_core_target": prof["is_core_target"],
                "role_tier": prof["role_tier"],
                "dim1_specific": d1_spec,
                "dim2_core": d2_core,
                "is_multi_scenario_table": len(d1_spec) > 1,
            }

    return {
        "usage_boundary": "evaluation_and_audit_only_never_feature_projection",
        "reference_csv_sha256": canonical_hash(raw_bytes.decode("utf-8", errors="ignore")),
        "case_file_count": len(case_files),
        "matched_case_file_count": len(matched_files),
        "unmatched_case_file_count": len(unmatched_case_files),
        "extra_csv_file_count": len(extra_csv_files),
        "family_specific_scenario_arity": dict(sorted(Counter(
            len(m["dim1_specific"]) for m in family_mappings.values()
        ).items())),
        "document_specific_scenario_arity": dict(sorted(Counter(
            len(m["dim1_specific"]) for m in document_mappings.values()
        ).items())),
        "files": serialized_files,
        "families": family_mappings,
        "documents": document_mappings,
        "sql_logical_units": logical_unit_mappings,
        "logical_tables": table_mappings,
    }


def render_phase1_markdown_report(summary: dict[str, Any]) -> str:
    """Render an engineering verification summary report for Phase 1 fact enrichment."""
    st = summary["statement_roles_summary"]
    lu = summary["sql_logical_units_summary"]
    anc = summary["outcome_anchors_summary"]
    ref = summary.get("external_reference_summary")

    lines = [
        "# Phase 1 事实增强与多粒度预处理校验报告",
        "",
        f"- **Case ID**: `{summary['case_id']}`",
        f"- **Schema Version**: `{summary['schema_version']}`",
        f"- **Schema Alignment Applied**: `{summary['schema_alignment_applied']}`",
        "",
        "## 1. 语句级读写角色恢复与长 SQL 加工逻辑单元 (`sql_logical_units`)",
        "",
        f"- 冻结 SQL 语句证据单元总数：`{st['total_sql_statement_units']}`",
        f"- 恢复显式写入表 (`canonical_write_tables`) 的语句数：`{st['statements_with_write_tables']}`",
        f"- 恢复显式读取表 (`canonical_read_tables`) 的语句数：`{st['statements_with_read_tables']}`",
        f"- 聚合生成的 **SQL 加工逻辑单元 (`sql_logical_unit`)** 总数：`{lu['total_sql_logical_units']}`"
        f"（语句压缩比 `{lu['compression_ratio_from_statements']}x`）",
        f"- 文件内逻辑单元级有向步骤边 (`intra_file_step_edges`)：`{lu['intra_file_step_edge_count']}`",
        "",
        "| 加工逻辑单元类型 (`unit_type`) | 数量 | 说明 |",
        "| --- | ---: | --- |",
    ]
    type_notes = {
        "table_transformation": "含上游读取或数据写入 (`INSERT`/`CTAS`/`UPDATE`/`MERGE`/`LOAD`) 的目标表加工步骤块",
        "ddl_definition": "纯表结构定义块 (`DROP` + `CREATE TABLE`/`ALTER`/`TRUNCATE`，无上游查询读取)",
        "query_or_check": "独立查询、统计导出或结果抽检语句块 (`SELECT`)",
        "routine_definition": "函数或存储过程定义块 (`CREATE FUNCTION` / `CREATE PROCEDURE`)",
    }
    for utype, cnt in sorted(lu["unit_type_counts"].items()):
        lines.append(f"| `{utype}` | {cnt} | {type_notes.get(utype, '')} |")

    lines += [
        "",
        "## 2. 对齐后逻辑表分层与候选成果锚点清单 (`outcome_anchors`)",
        "",
        f"- 对齐后逻辑表总数：`{anc['total_logical_tables']}`（其中逻辑核心产物表 `{anc['total_core_logical_tables']}` 张）",
        f"- 候选成果/阶段接口锚点表总数 (`is_outcome_anchor_candidate`)：`{anc['candidate_outcome_anchor_count']}`",
        f"- 纯 DDL/配置/日志类可延后或免强制单分片核心表 (`optional_or_deferred_core_table_count`)：`{anc['optional_or_deferred_core_table_count']}`",
        f"- 语句级+压缩路径真实有向血缘边数 (`directed_lineage_edge_count`)：`{anc['directed_lineage_edge_count']}`",
        "",
        "| 逻辑核心表角色分层 (`role_tier`) | 数量 | 唯一归属约束 (`requires_unique_shard`) | 允许跨分片共享 (`can_share_across_shards`) |",
        "| --- | ---: | --- | --- |",
    ]
    tier_policy = {
        "primary_outcome_anchor": ("是（核心终端成果锚点）", "否（作为主归属锚点）"),
        "shared_outcome_or_mart_anchor": ("否（可主归属并作为他片只读输入）", "是（跨脚本族复用成果/宽表）"),
        "stage_interface_anchor": ("否（阶段接口锚点，允许上下游分片衔接）", "是（阶段边界接口表）"),
        "internal_chain_node": ("是（跟随所属链路归属）", "否（脚本族内部中间表）"),
        "ddl_or_config_only": ("否（允许 `unassigned/deferred` 或随 DDL 归档）", "是（无数据流向孤立/配置表）"),
    }
    for tier, cnt in sorted(anc["core_role_tier_counts"].items()):
        req, share = tier_policy.get(tier, ("—", "—"))
        lines.append(f"| `{tier}` | {cnt} | {req} | {share} |")

    if ref is not None:
        lines += [
            "",
            "## 3. 外部参考索引只读映射校验 (`external_reference_map`)",
            "",
            f"- **使用边界**：`{ref['usage_boundary']}`",
            f"- 冻结 Case 原始文件匹配率：`{ref['matched_case_file_count']} / {ref['case_file_count']}`",
            f"- 脚本族 (`families`) 跨具体业务专题分布 (`dim1_specific` 专题数 -> 脚本族数)：`{ref['family_specific_scenario_arity']}`",
            f"- 文档 (`documents`) 跨具体业务专题分布 (`dim1_specific` 专题数 -> 文档数)：`{ref['document_specific_scenario_arity']}`",
        ]
    return "\n".join(lines) + "\n"


def build_phase1_enrichment_bundle(
    case_root: str | Path,
    *,
    case_data: dict[str, Any] | None = None,
    schema_alignment: dict | None = None,
    reference_csv_path: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run Phase 1A, 1B, and 1C on a frozen case (or macro_case) without mutating input files."""
    root = Path(case_root).resolve()
    if output_dir is not None:
        out_path = separate(output_dir, root)
    else:
        out_path = None

    disk_case = load_case(root)
    before_case_id = disk_case["case_id"]
    case = deepcopy(case_data) if case_data is not None else disk_case

    statement_roles = recover_sql_statement_roles(root, case, schema_alignment=schema_alignment)
    sql_logical_units = build_sql_logical_units(case, statement_roles, schema_alignment=schema_alignment)
    outcome_anchors = extract_candidate_outcome_anchors(
        case, statement_roles, sql_logical_units, schema_alignment=schema_alignment
    )
    external_reference = (
        map_external_reference(
            case,
            reference_csv_path,
            sql_logical_units=sql_logical_units,
            anchor_inventory=outcome_anchors,
        )
        if reference_csv_path is not None
        else None
    )

    if load_case(root)["case_id"] != before_case_id:
        raise ValueError("Frozen case mutated during Phase 1 enrichment")

    summary = {
        "schema_version": PHASE1_SCHEMA_VERSION,
        "fact_enrichment_version": FACT_ENRICHMENT_VERSION,
        "case_id": case["case_id"],
        "schema_alignment_applied": bool(schema_alignment and schema_alignment.get("groups")),
        "statement_roles_summary": {
            k: statement_roles[k]
            for k in (
                "total_sql_statement_units",
                "operation_type_counts",
                "statements_with_write_tables",
                "statements_with_read_tables",
            )
        },
        "sql_logical_units_summary": {
            k: sql_logical_units[k]
            for k in (
                "total_sql_logical_units",
                "source_version_count",
                "compression_ratio_from_statements",
                "unit_type_counts",
                "intra_file_step_edge_count",
            )
        },
        "outcome_anchors_summary": {
            k: outcome_anchors[k]
            for k in (
                "total_logical_tables",
                "total_core_logical_tables",
                "core_role_tier_counts",
                "all_role_tier_counts",
                "anchor_signal_counts",
                "candidate_outcome_anchor_count",
                "optional_or_deferred_core_table_count",
                "directed_lineage_edge_count",
            )
        },
        "external_reference_summary": (
            {
                k: external_reference[k]
                for k in (
                    "usage_boundary",
                    "reference_csv_sha256",
                    "case_file_count",
                    "matched_case_file_count",
                    "unmatched_case_file_count",
                    "extra_csv_file_count",
                    "family_specific_scenario_arity",
                    "document_specific_scenario_arity",
                )
            }
            if external_reference is not None
            else None
        ),
    }
    summary["bundle_fingerprint"] = canonical_hash(summary)

    bundle = {
        "summary": summary,
        "statement_roles": statement_roles,
        "sql_logical_units": sql_logical_units,
        "outcome_anchors": outcome_anchors,
        "external_reference": external_reference,
    }

    if out_path is not None:
        out_path.mkdir(parents=True, exist_ok=True)
        write_json(out_path / "summary.json", summary)
        write_json(out_path / "statement_roles.json", statement_roles)
        write_json(out_path / "sql_logical_units.json", sql_logical_units)
        write_json(out_path / "outcome_anchors.json", outcome_anchors)
        if external_reference is not None:
            write_json(out_path / "external_reference_map.json", external_reference)
        report_md = render_phase1_markdown_report(summary)
        (out_path / "report.md").write_text(report_md, encoding="utf-8")

    return bundle
