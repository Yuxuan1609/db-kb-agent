"""Domain-agnostic, stress-resilient source probes for messy SQL/doc corpora.

Capabilities:
1. `probe_source_directory`: Inventory files, auto-detect UTF-8/GB18030 encodings,
   filter out Office lock files (`~$`), and cluster dated/copy-pasted script families
   into Canonical vs Historical Snapshots.
2. `extract_sql_outline`: Parse large multi-step SQL scripts (standard SQL, Hive/Spark,
   Trino/Presto, GaussDB/Greenplum/Oracle) into a compact statement-level DAG outline
   with line numbers, target tables, upstream tables, and 3-tier table role classification
   (`core` / `external_upstream` / `ephemeral_tmp`).
3. `read_source_document`: Unified multi-format reader supporting `.sql`/`.txt`/`.py`
   (auto encoding + line slicing), `.docx` (paragraphs + tables to Markdown),
   `.csv` and `.xlsx` (headers + bounded sample rows).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterator

from plugins.db_kb.engine import normalize_table_identifier
from .material_sources import DOCUMENT_FORMATS, SQL_FORMATS, decode_bytes_auto, dispatch_text, embedded_reads, material_format, notebook_cells

_DATE_NORM_RE = re.compile(
    r"20\d{2}[-_年/]?[01]\d[-_月/]?[0-3]\d日?|20\d{2}[-_年]?[01]\d月?|[01]?\d月"
)
_SQL_COMMENT_LINE_RE = re.compile(r"^\s*--(.*)$")
_CREATE_OR_INSERT_RE = re.compile(
    r"\b(?:(create)\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(table|view|function|procedure)"
    r"|(insert)\s+(overwrite\s+table|into\s+table|into|overwrite)"
    r"|(delete)\s+from"
    r"|(drop)\s+table)\s+(?:if\s+(?:not\s+)?exists\s+)?([a-zA-Z0-9_$.`\"'{}]+)",
    re.IGNORECASE,
)
_FROM_JOIN_RE = re.compile(
    r"\b(?:from|join)\s+([a-zA-Z0-9_$.`\"'{}]+)",
    re.IGNORECASE,
)
_SQL_KEYWORDS = {
    "select", "where", "group", "order", "limit", "having", "union", "all",
    "unnest", "lateral", "values", "dual", "table", "set", "as", "on", "using",
}


def _normalize_family_key(rel_path: Path) -> str:
    """Normalize dates and version suffixes in file path to group copy-pasted script families."""
    name = rel_path.stem.lower()
    name = _DATE_NORM_RE.sub("{DATE}", name)
    name = re.sub(r"(?<![a-z0-9])(new|v\d+(\.\d+)?|copy|副本|修改版|终版)(?![a-z0-9])", "", name)
    name = re.sub(r"[\s_-]+", "_", name).strip("_")
    ext = rel_path.suffix.lower()
    if ext in {".txt", ".sql"}:
        ext = ".sql_or_txt"
    parents: list[str] = []
    for part in rel_path.parent.parts:
        normalized = _DATE_NORM_RE.sub("{PERIOD}", part.lower()).strip()
        if normalized and (not parents or normalized != parents[-1]):
            parents.append(normalized)
    parent_ctx = "/".join(parents[-2:]) or "root"
    return f"{parent_ctx}::{name}{ext}"


def _content_skeleton_hash(text: str) -> str:
    """Compute a date-agnostic content hash to detect near-identical dated scripts."""
    norm = _DATE_NORM_RE.sub("{DATE}", text)
    norm = re.sub(r"\s+", " ", norm).strip()
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _serialized_chars(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def probe_source_directory(source_dir: str | Path, max_files: int = 500, *, offset: int = 0,
                           page_size: int | None = None,
                           max_output_chars: int | None = None) -> dict[str, Any]:
    """Scan a raw material directory, classify files, and group duplicate/dated script families."""
    root = Path(source_dir).resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Source directory does not exist: {root}")
    if (type(max_files) is not int or max_files < 1 or type(offset) is not int or offset < 0
            or (page_size is not None and (type(page_size) is not int or page_size < 1))
            or (max_output_chars is not None and (type(max_output_chars) is not int or max_output_chars < 1))):
        raise ValueError("Invalid inventory scan limit or pagination")

    all_files = sorted(p for p in root.rglob("*") if p.is_file())
    ignored_lock_files: list[str] = []
    excluded_backups: list[str] = []
    ext_counts: Counter[str] = Counter()
    encoding_counts: Counter[str] = Counter()
    families: dict[str, list[dict[str, Any]]] = {}

    for fpath in all_files[:max_files]:
        rel = fpath.relative_to(root)
        if fpath.is_symlink() or any(part.startswith(("~$", ".")) for part in rel.parts):
            ignored_lock_files.append(str(rel))
            continue
        if fpath.suffix.lower() == ".bak":
            excluded_backups.append(rel.as_posix())
            continue

        ext = fpath.suffix.lower() or "(no_ext)"
        ext_counts[ext] += 1
        size = fpath.stat().st_size
        mtime = fpath.stat().st_mtime

        entry: dict[str, Any] = {
            "rel_path": str(rel),
            "size_bytes": size,
            "mtime": round(mtime, 1),
            "ext": ext,
        }

        if ext in {".sql", ".txt", ".py", ".md"} or (ext == "(no_ext)" and size < 2_000_000):
            try:
                raw = fpath.read_bytes()
                text, enc = decode_bytes_auto(raw)
                encoding_counts[enc] += 1
                entry["encoding"] = enc
                entry["lines"] = len(text.splitlines())
                entry["skeleton_hash"] = _content_skeleton_hash(text[:50000])
            except OSError:
                pass

        fam_key = _normalize_family_key(rel)
        families.setdefault(fam_key, []).append(entry)

    # Identify canonical latest vs historical snapshots in multi-file families
    duplicate_families: list[dict[str, Any]] = []
    canonical_files: list[dict[str, Any]] = []

    for fam_key, items in sorted(families.items()):
        # Sort by mtime descending, then path descending (so latest date strings come first)
        sorted_items = sorted(
            items,
            key=lambda x: (
                "历史" not in x["rel_path"],
                x["rel_path"],
                x["mtime"],
            ),
            reverse=True,
        )
        canonical = sorted_items[0]
        canonical_files.append(canonical)
        if len(sorted_items) > 1:
            duplicate_families.append({
                "family_key": fam_key,
                "canonical": canonical["rel_path"],
                "total_variants": len(sorted_items),
                "historical_or_duplicate_variants": [x["rel_path"] for x in sorted_items[1:]],
            })

    total_window = max(len(canonical_files), len(duplicate_families))
    end = min(total_window, offset + page_size) if page_size is not None else total_window
    dups_page = duplicate_families[offset:end]
    canon_page = canonical_files[offset:end]
    backups_out = list(excluded_backups)
    budget_truncated = False

    def _build_probe_payload(cur_dups: list[dict[str, Any]], cur_canon: list[dict[str, Any]],
                             cur_backups: list[str], cur_end: int) -> dict[str, Any]:
        has_more = cur_end < total_window
        return {
            "source_root": str(root),
            "total_files_scanned": len(all_files[:max_files]),
            "total_files_found": len(all_files),
            "scan_truncated": len(all_files) > max_files,
            "excluded_backup_files": cur_backups,
            "ignored_temp_or_lock_files_count": len(ignored_lock_files),
            "extension_summary": dict(ext_counts.most_common()),
            "encoding_summary": dict(encoding_counts.most_common()),
            "canonical_file_count": len(canonical_files),
            "duplicate_family_count": len(duplicate_families),
            "offset": offset,
            "next_offset": cur_end if has_more else None,
            "truncated": bool(len(all_files) > max_files or has_more or budget_truncated),
            "duplicate_families": cur_dups,
            "canonical_files": cur_canon,
        }

    result = _build_probe_payload(dups_page, canon_page, backups_out, end)
    if max_output_chars is not None and _serialized_chars(result) > max_output_chars:
        budget_truncated = True
        cur_end = end
        # Shrink synchronized page window down until within budget
        while cur_end > offset and _serialized_chars(result) > max_output_chars:
            cur_end -= 1
            dups_page = duplicate_families[offset:cur_end]
            canon_page = canonical_files[offset:cur_end]
            result = _build_probe_payload(dups_page, canon_page, backups_out, cur_end)
        while backups_out and _serialized_chars(result) > max_output_chars:
            backups_out.pop()
            result = _build_probe_payload(dups_page, canon_page, backups_out, cur_end)
    return result


def extract_sql_outline(
    file_path: str | Path,
    *,
    offset: int = 0,
    limit: int | None = None,
    max_output_chars: int | None = None,
) -> dict[str, Any]:
    """Extract a statement-level DAG outline and 3-tier table inventory from a SQL script."""
    if (type(offset) is not int or offset < 0
            or (limit is not None and (type(limit) is not int or limit < 1))
            or (max_output_chars is not None and (type(max_output_chars) is not int or max_output_chars < 1))):
        raise ValueError("Invalid SQL outline pagination")
    path = Path(file_path).resolve()
    if not path.exists() or not path.is_file():
        raise ValueError(f"SQL file not found: {path}")

    raw = path.read_bytes()
    text, enc = decode_bytes_auto(raw)
    lines = text.splitlines()

    # Split into statement chunks by `;` outside simple single-line comments, tracking line numbers
    statements: list[dict[str, Any]] = []
    chunk_lines: list[tuple[int, str]] = []
    pending_comments: list[str] = []

    start_column = 0   # Zero-based offset in the first physical line.

    def _flush_statement(stmt_lines: list[tuple[int, str]], comments: list[str], end_column: int) -> None:
        nonlocal statements
        code_lines = [
            (ln_no, ln)
            for ln_no, ln in stmt_lines
            if ln.strip() and not ln.strip().startswith("--")
        ]
        if not code_lines:
            return
        start_ln = stmt_lines[0][0]
        end_ln = stmt_lines[-1][0]
        code_text = "\n".join(ln for _, ln in code_lines)

        op_type = "SELECT_OR_OTHER"
        target_raw = ""
        from .clustering_lab.sql_writes import outline_read_names, statement_header
        m_op = _CREATE_OR_INSERT_RE.search(statement_header(code_text))
        if m_op:
            if m_op.group(1):
                kind = (m_op.group(2) or "TABLE").upper()
                op_type = f"CREATE_{kind}"
            elif m_op.group(3):
                mode = (m_op.group(4) or "INTO").upper().replace(" ", "_")
                op_type = f"INSERT_{mode}"
            elif m_op.group(5):
                op_type = "DELETE"
            elif m_op.group(6):
                op_type = "DROP_TABLE"
            target_raw = m_op.group(7) or ""

        target_info = normalize_table_identifier(target_raw) if target_raw else None

        # Find upstream tables in FROM / JOIN clauses
        sources_canonical: list[str] = []
        sources_roles: dict[str, str] = {}
        for cand in outline_read_names(code_text):
            if not cand or cand.lower() in _SQL_KEYWORDS or cand.startswith("("):
                continue
            # Usually table references have a dot `schema.table` or are non-trivial identifiers
            if "." in cand or "_" in cand:
                info = normalize_table_identifier(cand)
                if target_info and info["canonical"] == target_info["canonical"] and op_type.startswith("CREATE"):
                    continue
                if info["canonical"] not in sources_canonical:
                    sources_canonical.append(info["canonical"])
                    sources_roles[info["canonical"]] = info["role_hint"]

        statements.append({
            "stmt_index": len(statements) + 1,
            "start_line": start_ln,
            "end_line": end_ln,
            "columns": [start_column, end_column],
            "op_type": op_type,
            "target_table": target_info["canonical"] if target_info else None,
            "target_raw": target_raw or None,
            "target_role": target_info["role_hint"] if target_info else None,
            "source_tables": sources_canonical,
            "comment_summary": " | ".join(comments[-3:])[:200] if comments else "",
        })

    quote = ""
    dollar_quote = ""
    in_block_comment = False
    for idx, line in enumerate(lines, start=1):
        if not chunk_lines:
            start_column = 0
        m_comment = _SQL_COMMENT_LINE_RE.match(line) if not (quote or dollar_quote or in_block_comment) else None
        if m_comment:
            c_text = m_comment.group(1).strip().strip("-=* ")
            if c_text:
                pending_comments.append(c_text)
            chunk_lines.append((idx, line))
            continue

        # Split every statement, including multiple statements on one line. Quoted
        # values, dollar-quoted routine bodies and comments do not terminate chunks.
        segment: list[str] = []
        col_offset = 0
        while col_offset < len(line):
            char = line[col_offset]
            if in_block_comment:
                if line.startswith("*/", col_offset):
                    in_block_comment = False
                    col_offset += 2
                else:
                    col_offset += 1
                continue
            if dollar_quote:
                if line.startswith(dollar_quote, col_offset):
                    segment.append(dollar_quote)
                    col_offset += len(dollar_quote)
                    dollar_quote = ""
                else:
                    segment.append(char)
                    col_offset += 1
                continue
            if quote:
                segment.append(char)
                col_offset += 1
                if char == quote:
                    if col_offset < len(line) and line[col_offset] == quote:
                        segment.append(line[col_offset])
                        col_offset += 1
                    else:
                        quote = ""
                elif char == "\\" and col_offset < len(line):
                    segment.append(line[col_offset])
                    col_offset += 1
                continue
            if line.startswith("--", col_offset):
                break
            if line.startswith("/*", col_offset):
                in_block_comment = True
                segment.append(" ")
                col_offset += 2
                continue
            if char in "'\"`":
                quote = char
            elif char == "$":
                match = re.match(r"\$(?:[a-zA-Z_][a-zA-Z0-9_]*)?\$", line[col_offset:])
                if match:
                    dollar_quote = match[0]
                    segment.append(dollar_quote)
                    col_offset += len(dollar_quote)
                    continue
            segment.append(char)
            col_offset += 1
            if char == ";":
                chunk_lines.append((idx, "".join(segment)))
                _flush_statement(chunk_lines, pending_comments, col_offset)
                chunk_lines = []
                pending_comments = []
                segment = []
                start_column = col_offset
        if "".join(segment).strip():
            chunk_lines.append((idx, "".join(segment)))

    if chunk_lines:
        _flush_statement(chunk_lines, pending_comments, len(lines[chunk_lines[-1][0] - 1]))

    # Aggregate 3-tier table roles across the entire file
    produced_tables: set[str] = set()
    ephemeral_tables: set[str] = set()
    all_sources: set[str] = set()
    routines_set = {
        st["target_table"] for st in statements
        if st["op_type"] in {"CREATE_FUNCTION", "CREATE_PROCEDURE"} and st["target_table"]
    }

    for st in statements:
        if st["op_type"] == "DROP_TABLE":
            continue
        tgt = st["target_table"]
        if tgt and tgt not in routines_set:
            if st["target_role"] == "ephemeral_tmp":
                ephemeral_tables.add(tgt)
            else:
                produced_tables.add(tgt)
        for src in st["source_tables"]:
            if src not in routines_set:
                all_sources.add(src)

    external_upstream = sorted(
        t for t in all_sources
        if t not in produced_tables and t not in ephemeral_tables
        and normalize_table_identifier(t)["role_hint"] != "ephemeral_tmp"
    )
    ephemeral_all = sorted(
        ephemeral_tables | {
            t for t in all_sources
            if normalize_table_identifier(t)["role_hint"] == "ephemeral_tmp"
        }
    )

    end = min(len(statements), offset + limit) if limit is not None else len(statements)
    paged_statements = list(statements[offset:end])
    core_targets = sorted(produced_tables)
    routines_sorted = sorted(routines_set)

    def _build_outline_payload(cur_stmts: list[dict[str, Any]], cur_end: int) -> dict[str, Any]:
        has_more = cur_end < len(statements)
        return {
            "file_path": str(path),
            "encoding": enc,
            "total_lines": len(lines),
            "statement_count": len(statements),
            "offset": offset,
            "returned_statements": len(cur_stmts),
            "next_offset": cur_end if has_more else None,
            "truncated": has_more,
            "routines": routines_sorted,
            "table_roles_summary": {
                "core_target_tables": core_targets,
                "external_upstream_tables": external_upstream,
                "ephemeral_tmp_tables": ephemeral_all,
            },
            "statements": cur_stmts,
        }

    outline = _build_outline_payload(paged_statements, offset + len(paged_statements))
    if max_output_chars is not None and _serialized_chars(outline) > max_output_chars:
        while paged_statements and _serialized_chars(outline) > max_output_chars:
            paged_statements.pop()
            outline = _build_outline_payload(paged_statements, offset + len(paged_statements))
        outline["truncated"] = True
    return outline


def _corpus_document_sections(path: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    """Read complete text for explicit mentions, without preview limits or OCR calls."""
    ext = material_format(path)
    if ext == ".xlsx":
        for sheet in _read_xlsx_preview(path, max_rows=None)["sheets"]:
            text = sheet["sheet_name"] + "\n" + "\n".join(" ".join(row) for row in sheet["sample_rows"])
            yield text, {"sheet_name": sheet["sheet_name"]}
    elif ext in {".pdf", ".docx"}:
        from .processing_evidence import _document_units
        units, _ = _document_units(path, ext)
        for body, locator, _ in units:
            yield body, {"locator": locator}
    else:
        text, _ = decode_bytes_auto(path.read_bytes())
        if ext == ".ipynb":
            for body, locator, _ in notebook_cells(text):
                yield body, locator
            return
        for line_number, line in enumerate(dispatch_text(text).splitlines(), 1):
            yield line, {"line": line_number}


def _cluster_core_tables(
    lifecycle: dict[str, list[str]],
    tables: dict[str, dict[str, Any]],
    families: dict[str, dict[str, Any]],
    similarity_threshold: float,
    compressed_upstreams: dict[str, list[str]] | None = None,
) -> tuple[list[list[str]], list[str]]:
    """Build sparse deterministic features, then require pairwise cosine cohesion."""
    core = lifecycle["core_produced"]
    core_set = set(core)
    # A corpus-wide orchestration script must not become an alternative hub feature.
    broad = {
        family for family, data in families.items()
        if len((data["written_tables"] | data["read_tables"]) & core_set) > max(3, len(core) // 2)
    }
    related = {
        table: (tables[table]["written_by_families"] | tables[table]["read_by_families"]) - broad
        for table in core
    }
    contexts = {
        table: {
            families[family]["parent_context"] for family in related[table]
            if families[family]["parent_context"] not in {"root", "{PERIOD}"}
        }
        for table in core
    }
    tokens = {
        table: set(re.findall(r"[a-z]+", re.sub(r"\{[^}]+\}", "", table.rsplit(".", 1)[-1])))
        for table in core
    }
    context_df = Counter(context for values in contexts.values() for context in values)
    token_df = Counter(token for values in tokens.values() for token in values)
    non_hub_upstreams = set(lifecycle["domain_specific_upstreams"] + lifecycle["cross_family_shared_tmp"])
    vectors: dict[str, dict[str, float]] = {}
    for table in core:
        vector = {f"family:{family}": 1.5 for family in sorted(related[table])}
        vector.update({
            f"directory:{context}": 1.5 for context in sorted(contexts[table])
            if context_df[context] < len(core)
        })
        upstreams = {
            upstream for family in related[table] for upstream in families[family]["read_tables"]
            if upstream in non_hub_upstreams
        }
        if compressed_upstreams and table in compressed_upstreams:
            for up in compressed_upstreams[table]:
                if up in non_hub_upstreams:
                    upstreams.add(up)
                elif up in core_set and up != table:
                    vector[f"lineage_peer:{up}"] = 1.2
        vector.update({
            f"upstream:{upstream}": 1 / math.log2(1 + max(1, len(tables[upstream]["read_by_families"])))
            for upstream in sorted(upstreams)
        })
        vector.update({
            f"token:{token}": 0.5 / math.log2(1 + token_df[token]) for token in sorted(tokens[table])
            if token_df[token] < len(core)
        })
        norm = math.sqrt(sum(value * value for value in vector.values()))
        vectors[table] = {key: value / norm for key, value in vector.items()} if norm else {}

    def cosine(left: str, right: str) -> float:
        return sum(value * vectors[right].get(key, 0.0) for key, value in vectors[left].items())

    # Sorted, greedy complete-link assignment avoids weak transitive similarity bridges.
    groups: list[list[str]] = []
    for table in core:
        candidates = []
        for index, group in enumerate(groups):
            scores = [cosine(table, member) for member in group]
            if min(scores) >= similarity_threshold:
                candidates.append((sum(scores) / len(scores), -index))
        if candidates:
            _, negative_index = max(candidates)
            groups[-negative_index].append(table)
        else:
            groups.append([table])
    return groups, sorted(broad)


def build_table_first_corpus_plan(
    source_dir: str | Path,
    *,
    hub_family_ratio: float = 0.15,
    min_hub_families: int = 5,
    max_visible_tables: int = 100,
    max_backend_tables: int = 500,
    target_clusters: int = 20,
    max_clusters: int = 50,
    embedding_adapter: Any = None,
    consolidate_clusters: bool = True,
    metadata_only_paths: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Plan table lifecycles, 100+500 capacity tiers, 3-layer doc routing, and orthogonal shards.

    Script snapshots contribute once per normalized family. Explicit document mentions
    match known SQL tables (unqualified names only when unambiguous). This is a read-only
    candidate plan, not a persisted knowledge graph or an inferred business-domain verdict.
    """
    from plugins.db_kb.corpus_organizer import (
        build_capacity_and_shard_plan,
        compress_lineage_paths,
        consolidate_table_clusters,
        extract_family_logic_diffs,
        extract_sql_chinese_and_columns,
        extract_whole_document_units,
        route_whole_documents,
    )

    root = Path(source_dir).resolve()
    if not root.is_dir():
        raise ValueError(f"Source directory does not exist: {root}")
    if not math.isfinite(hub_family_ratio) or not 0 <= hub_family_ratio <= 1:
        raise ValueError("hub_family_ratio must be between 0 and 1")
    if isinstance(min_hub_families, bool) or not isinstance(min_hub_families, int) or min_hub_families < 1:
        raise ValueError("min_hub_families must be a positive integer")

    families: dict[str, dict[str, Any]] = {}
    tables: dict[str, dict[str, Any]] = {}
    sql_file_records: list[tuple[Path, Path, str]] = []
    documents: list[Path] = []
    diagnostics: list[dict[str, str]] = []
    routines: set[str] = set()
    direct_upstreams: dict[str, set[str]] = {}
    physical_hops = {}
    overwrites = defaultdict(set)
    direct_downstreams: dict[str, set[str]] = {}
    explicitly_dropped: set[str] = set()

    def table_entry(table: str) -> dict[str, Any]:
        return tables.setdefault(table, {
            "canonical": table,
            "role_hint": normalize_table_identifier(table)["role_hint"],
            "written_by_families": set(),
            "read_by_families": set(),
            "doc_mentions": [],
        })

    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if (rel.as_posix() in metadata_only_paths or not path.is_file() or path.is_symlink()
                or path.suffix.lower() == ".bak" or any(part.startswith(("~$", ".")) for part in rel.parts)):
            continue
        try:
            ext = material_format(path)
            if ext not in SQL_FORMATS | DOCUMENT_FORMATS:
                continue
            if ext in SQL_FORMATS or ext == ".txt":
                outline = extract_sql_outline(path)
                # Plain .txt handover notes are documents rather than empty SQL families.
                if ext == ".txt" and not any(
                    st["target_table"] or st["source_tables"] for st in outline["statements"]
                ):
                    documents.append(path)
                    continue
                family_key = _normalize_family_key(rel)
                family = families.setdefault(family_key, {
                    "files": [], "parent_context": family_key.split("::", 1)[0],
                    "written_tables": set(), "read_tables": set(),
                    "chinese_terms": [], "column_tokens": set(),
                })
                family["files"].append(rel.as_posix())
                sql_file_records.append((path, rel, family_key))
                routines.update(outline["routines"])
                for statement in outline["statements"]:
                    target = statement["target_table"]
                    if statement["op_type"] == "DROP_TABLE":
                        if target:
                            explicitly_dropped.add(target)
                        continue
                    if target and statement["op_type"] not in {"CREATE_FUNCTION", "CREATE_PROCEDURE"}:
                        family["written_tables"].add(target)
                        table_entry(target)["written_by_families"].add(family_key)
                    for source in statement["source_tables"]:
                        family["read_tables"].add(source)
                        table_entry(source)["read_by_families"].add(family_key)
                        if target and target != source and statement["op_type"] not in {"CREATE_FUNCTION", "CREATE_PROCEDURE"}:
                            direct_upstreams.setdefault(target, set()).add(source)
                            direct_downstreams.setdefault(source, set()).add(target)
            else:
                documents.append(path)
                if ext in {".py", ".ipynb"}:
                    text, _ = decode_bytes_auto(path.read_bytes())
                    fragments = notebook_cells(text) if ext == ".ipynb" else [(text, {}, "")]
                    for fragment, locator, _ in fragments:
                        if locator.get("cell_type", "code") != "code":
                            continue
                        for table, lines in embedded_reads(fragment).items():
                            for line in lines:
                                table_entry(table)["doc_mentions"].append({
                                    "rel_path": rel.as_posix(), **locator, "line": line, "kind": "embedded_query_read"})
        except (OSError, ValueError) as exc:
            diagnostics.append({"rel_path": rel.as_posix(), "error": str(exc)})

    # A routine may be referenced in a different script; keep it out of physical tables globally.
    for routine in routines:
        tables.pop(routine, None)
        direct_upstreams.pop(routine, None)
        direct_downstreams.pop(routine, None)
    for deps in direct_upstreams.values():
        deps.difference_update(routines)
    for deps in direct_downstreams.values():
        deps.difference_update(routines)
    for family in families.values():
        family["written_tables"].difference_update(routines)
        family["read_tables"].difference_update(routines)

    known_table_set = set(tables.keys())
    from .physical_lineage import record_writes, trace_paths
    for path, rel, family_key in sql_file_records:
        try:
            raw = path.read_bytes()
            sql_text, _ = decode_bytes_auto(raw)
            record_writes(physical_hops, overwrites, rel.as_posix(), raw, sql_text)
            cjk_terms, col_tokens = extract_sql_chinese_and_columns(sql_text, rel, known_table_set)
            fam = families[family_key]
            existing_cjk = set(fam["chinese_terms"])
            for term in cjk_terms:
                if term not in existing_cjk:
                    existing_cjk.add(term)
                    fam["chinese_terms"].append(term)
            fam["column_tokens"].update(col_tokens)
        except OSError:
            pass

    for fam_data in families.values():
        fam_data["version_digest"] = extract_family_logic_diffs(root, fam_data["files"])

    aliases: dict[str, set[str]] = {}
    for table in tables:
        aliases.setdefault(table.rsplit(".", 1)[-1], set()).add(table)
    identifier_re = re.compile(r"(?<![\w.])[a-zA-Z_][a-zA-Z0-9_$.{}]*(?![\w.])")
    whole_doc_units: list[dict[str, Any]] = []
    for path in documents:
        rel_path = path.relative_to(root).as_posix()
        try:
            for text, locator in _corpus_document_sections(path):
                matches: set[str] = set()
                for token in identifier_re.findall(text.replace("`", "").replace('"', "")):
                    canonical = normalize_table_identifier(token.rstrip("."))["canonical"]
                    if canonical in tables:
                        matches.add(canonical)
                    elif "." not in canonical and len(aliases.get(canonical, set())) == 1:
                        matches.update(aliases[canonical])
                for table in sorted(matches):
                    mention = {"rel_path": rel_path, **locator}
                    if mention not in tables[table]["doc_mentions"]:
                        tables[table]["doc_mentions"].append(mention)
            whole_doc_units.extend(extract_whole_document_units(path, rel_path))
        except (OSError, ValueError, ImportError, zipfile.BadZipFile, ET.ParseError) as exc:
            diagnostics.append({"rel_path": rel_path, "error": str(exc)})

    hub_threshold = max(min_hub_families, int(len(families) * hub_family_ratio))
    lifecycle: dict[str, list[str]] = {name: [] for name in (
        "core_produced", "global_super_hub_upstreams", "domain_specific_upstreams",
        "cross_family_shared_tmp", "single_family_ephemeral_tmp",
    )}
    internal_step_tables: list[str] = []
    for table, data in sorted(tables.items()):
        related_families = data["written_by_families"] | data["read_by_families"]
        w_fams = data["written_by_families"]
        r_fams = data["read_by_families"]
        down_tables = direct_downstreams.get(table, set()) - {table}
        is_strictly_internal_step = (
            data["role_hint"] != "ephemeral_tmp"
            and len(w_fams) == 1
            and r_fams == w_fams
            and bool(down_tables)
            and not data["doc_mentions"]
        )
        if data["role_hint"] == "ephemeral_tmp":
            category = "cross_family_shared_tmp" if len(related_families) >= 2 or data["doc_mentions"] else "single_family_ephemeral_tmp"
        elif is_strictly_internal_step:
            internal_step_tables.append(table)
            data["table_lifecycle"] = "single_family_internal_step"
            continue
        elif w_fams:
            category = "core_produced"
        elif len(r_fams) >= hub_threshold:
            category = "global_super_hub_upstreams"
        else:
            category = "domain_specific_upstreams"
        lifecycle[category].append(table)
        data["table_lifecycle"] = category

    pruned_non_node_set = (
        set(lifecycle["single_family_ephemeral_tmp"])
        | set(lifecycle["cross_family_shared_tmp"])
        | set(internal_step_tables)
        | (explicitly_dropped - set(lifecycle["core_produced"]))
    )
    _, folded_edges = compress_lineage_paths(
        lifecycle["core_produced"], pruned_non_node_set, direct_upstreams
    )
    compressed_upstreams, compressed_edges, physical_lineage = trace_paths(
        physical_hops, lifecycle["core_produced"], pruned_non_node_set, tables, folded_edges, overwrites
    )

    similarity_threshold = 0.40
    groups, broad_families = _cluster_core_tables(
        lifecycle, tables, families, similarity_threshold, compressed_upstreams
    )
    if consolidate_clusters:
        groups = consolidate_table_clusters(
            groups,
            tables,
            families,
            broad_families,
            target_clusters=target_clusters,
            max_clusters=max_clusters,
        )
    clusters = []
    internal_step_set = set(internal_step_tables)
    for index, core_tables in enumerate(groups, 1):
        cluster_families = {
            family for table in core_tables
            for family in tables[table]["written_by_families"] | tables[table]["read_by_families"]
        }
        associated = set(core_tables) | {
            table for family in cluster_families
            for table in families[family]["written_tables"] | families[family]["read_tables"]
            if table not in lifecycle["core_produced"]
        }
        cluster_cjk: list[str] = []
        seen_cluster_cjk: set[str] = set()
        cluster_cols: set[str] = set()
        for fam_key in sorted(cluster_families - set(broad_families)):
            for term in families[fam_key]["chinese_terms"]:
                if term not in seen_cluster_cjk:
                    seen_cluster_cjk.add(term)
                    cluster_cjk.append(term)
            cluster_cols.update(families[fam_key]["column_tokens"])

        clusters.append({
            "cluster_id": f"cluster_{index:03d}",
            "core_produced_tables": core_tables,
            "domain_upstream_tables": sorted(associated & set(lifecycle["domain_specific_upstreams"])),
            "global_hub_upstreams": sorted(associated & set(lifecycle["global_super_hub_upstreams"])),
            "ephemeral_tmp_tables": sorted(associated & set(lifecycle["single_family_ephemeral_tmp"])),
            "shared_tmp_tables": sorted(associated & set(lifecycle["cross_family_shared_tmp"])),
            "internal_step_tables": sorted(associated & internal_step_set),
            "script_families": sorted(cluster_families),
            "family_logic_diffs": [
                {"family_key": fk, **families[fk]["version_digest"]}
                for fk in sorted(cluster_families)
                if families[fk]["version_digest"]["logic_diff_hunks"]
            ],
            "chinese_proxy_text": " ".join(cluster_cjk[:80]),
            "column_fingerprint": sorted(cluster_cols),
            "explicit_doc_mentions": [
                {"table": table, **mention} for table in sorted(associated)
                for mention in tables[table]["doc_mentions"]
            ],
        })

    document_routing, standalone_text_assets = route_whole_documents(
        whole_doc_units, clusters, families, broad_families, embedding_adapter
    )
    data_node_plan, subagent_shards = build_capacity_and_shard_plan(
        lifecycle=lifecycle,
        internal_step_tables=internal_step_tables,
        explicitly_dropped=explicitly_dropped,
        tables=tables,
        clusters=clusters,
        compressed_edges=compressed_edges,
        document_routing=document_routing,
        max_visible_tables=max_visible_tables,
        max_backend_tables=max_backend_tables,
    )
    if data_node_plan.get("requires_catalog_split"):
        total_candidates = len(
            lifecycle["core_produced"]
            + lifecycle["global_super_hub_upstreams"]
            + lifecycle["domain_specific_upstreams"]
        )
        diagnostics.append({
            "code": "requires_catalog_split",
            "severity": "warning",
            "message": (
                f"Candidate physical tables ({total_candidates}) exceed single-catalog capacity "
                f"({data_node_plan['max_visible_tables']} visible + {data_node_plan['max_backend_tables']} backend). "
                "Please split materials into multiple business catalogs; excess tables beyond the cap are truncated."
            ),
        })

    return {
        "source_root": str(root),
        "total_sql_families": len(families),
        "hub_family_threshold": hub_threshold,
        "parameters": {
            "hub_family_ratio": hub_family_ratio, "min_hub_families": min_hub_families,
            "similarity_threshold": similarity_threshold,
            "target_clusters": target_clusters,
            "max_clusters": max_clusters,
            "consolidate_clusters": consolidate_clusters,
        },
        "broad_script_families": broad_families,
        "script_families": {
            key: {
                "files": data["files"],
                "parent_context": data["parent_context"],
                "written_tables": sorted(data["written_tables"]),
                "read_tables": sorted(data["read_tables"]),
                "version_digest": data["version_digest"],
            }
            for key, data in sorted(families.items())
        },
        "tables": {
            key: {**data, "written_by_families": sorted(data["written_by_families"]), "read_by_families": sorted(data["read_by_families"])}
            for key, data in sorted(tables.items())
        },
        "routines": sorted(routines),
        "internal_step_tables": internal_step_tables,
        "compressed_lineage_edges": compressed_edges,
        "physical_lineage": physical_lineage,
        "table_lifecycle": lifecycle,
        "data_node_plan": data_node_plan,
        "table_clusters": clusters,
        "document_routing": document_routing,
        "standalone_text_assets": standalone_text_assets,
        "subagent_shards": subagent_shards,
        "diagnostics": diagnostics,
    }


def _read_docx_as_markdown(path: Path, max_paragraphs: int | None = 300) -> dict[str, Any]:
    """Extract paragraphs and tables from a `.docx` file into clean Markdown without external deps."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find("w:body", ns)
    if body is None:
        return {"format": "docx", "content": ""}

    blocks: list[str] = []
    for child in body:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            texts = [t.text for t in child.iter(f"{{{ns['w']}}}t") if t.text]
            line = "".join(texts).strip()
            if line:
                blocks.append(line)
        elif tag == "tbl":
            rows_md: list[str] = []
            for r_idx, tr in enumerate(child.findall("w:tr", ns)):
                cells: list[str] = []
                for tc in tr.findall("w:tc", ns):
                    cell_texts = [t.text for t in tc.iter(f"{{{ns['w']}}}t") if t.text]
                    cells.append(" ".join("".join(cell_texts).split()).replace("|", "\\|"))
                if any(cells):
                    rows_md.append("| " + " | ".join(cells) + " |")
                    if r_idx == 0:
                        rows_md.append("| " + " | ".join("---" for _ in cells) + " |")
            if rows_md:
                blocks.append("\n".join(rows_md))
        if max_paragraphs is not None and len(blocks) >= max_paragraphs:
            blocks.append(f"... (截断：共超过 {max_paragraphs} 个段落/表格块)")
            break

    return {
        "file_path": str(path),
        "format": "docx",
        "block_count": len(blocks),
        "content": "\n\n".join(blocks),
    }


def _read_xlsx_preview(path: Path, max_rows: int | None = 20,
                       max_sheets: int | None = None) -> dict[str, Any]:
    """Extract sheet names, headers, and sample rows from `.xlsx` using stdlib XML parsing."""
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path) as zf:
        members = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{ns_main}}}si"):
                texts = [t.text or "" for t in si.iter(f"{{{ns_main}}}t")]
                shared_strings.append("".join(texts))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        relationships: dict[str, str | None] = {}
        if "xl/_rels/workbook.xml.rels" in members:
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                target = rel.get("Target", "").replace("\\", "/")
                target = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
                rel_type = rel.get("Type", "")
                valid = (
                    rel.get("TargetMode", "").lower() != "external"
                    and (not rel_type or rel_type.endswith("/worksheet"))
                    and target.startswith("xl/worksheets/") and target in members
                )
                relationships[rel.get("Id", "")] = target if valid else None

        sheets_preview: list[dict[str, Any]] = []
        total_sheets = 0
        sheet_files = sorted(
            (name for name in members if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)),
            key=lambda name: (int(re.search(r"sheet(\d+)\.xml$", name)[1]), name),
        )
        for idx, sheet in enumerate(wb_root.iter(f"{{{ns_main}}}sheet")):
            rid = sheet.get(f"{{{ns_rel}}}id")
            sf = relationships.get(rid) if rid in relationships else (
                sheet_files[idx] if idx < len(sheet_files) else None
            )
            if sf is None:
                continue
            ws_root = ET.fromstring(zf.read(sf))
            if ws_root.tag != f"{{{ns_main}}}worksheet":
                continue
            total_sheets += 1
            if max_sheets is not None and len(sheets_preview) >= max_sheets:
                continue
            sname = sheet.get("name", f"Sheet{idx + 1}")
            rows_out: list[list[str]] = []
            total_rows = 0
            for row_el in ws_root.iter(f"{{{ns_main}}}row"):
                total_rows += 1
                if max_rows is not None and len(rows_out) >= max_rows:
                    continue
                vals: list[str] = []
                for c_el in row_el.findall(f"{{{ns_main}}}c"):
                    c_type = c_el.attrib.get("t", "")
                    v_el = c_el.find(f"{{{ns_main}}}v")
                    is_el = c_el.find(f"{{{ns_main}}}is")
                    if v_el is not None and v_el.text is not None:
                        raw_v = v_el.text
                        if c_type == "s" and raw_v.isdigit() and int(raw_v) < len(shared_strings):
                            vals.append(shared_strings[int(raw_v)])
                        else:
                            vals.append(raw_v)
                    elif is_el is not None:
                        texts = [t.text or "" for t in is_el.iter(f"{{{ns_main}}}t")]
                        vals.append("".join(texts))
                    else:
                        vals.append("")
                if any(v.strip() for v in vals):
                    rows_out.append(vals)
            sheets_preview.append({
                "sheet_name": sname,
                "total_rows": total_rows,
                "sample_rows": rows_out,
            })

    return {
        "file_path": str(path),
        "format": "xlsx",
        "total_sheets": total_sheets,
        "truncated": len(sheets_preview) < total_sheets or any(
            len(s["sample_rows"]) < s["total_rows"] for s in sheets_preview
        ),
        "sheets": sheets_preview,
    }


def _clip_structured_rows(payload: dict[str, Any], list_key: str, max_chars: int) -> None:
    if _serialized_chars(payload) <= max_chars:
        return
    items = payload.get(list_key)
    while isinstance(items, list) and items and _serialized_chars(payload) > max_chars:
        items.pop()
    payload["truncated"] = True


def read_source_document(
    file_path: str | Path,
    *,
    start_line: int = 1,
    end_line: int = 250,
    max_rows: int = 25,
    max_chars: int | None = None,
    max_sheets: int | None = None,
) -> dict[str, Any]:
    """Read any source document (`.sql`, `.txt`, `.py`, `.docx`, `.csv`, `.xlsx`) safely."""
    if (type(start_line) is not int or start_line < 1
            or type(end_line) is not int or end_line < 1
            or type(max_rows) is not int or max_rows < 1
            or (max_chars is not None and (type(max_chars) is not int or max_chars < 1))
            or (max_sheets is not None and (type(max_sheets) is not int or max_sheets < 1))):
        raise ValueError("Invalid document read range or output cap")
    path = Path(file_path).resolve()
    if not path.exists() or not path.is_file():
        raise ValueError(f"File not found: {path}")

    ext = material_format(path)
    if ext in {".xls", ".ole", ".binary", ".zip", ".bak"}:
        raise ValueError(f"Unsupported source format: {ext}")
    if ext == ".docx":
        res = _read_docx_as_markdown(path)
        body = res.get("content", "")
        if max_chars is not None and len(body) > max_chars:
            res["content"] = body[:max_chars]
            res["truncated"] = True
        else:
            res.setdefault("truncated", "... (截断：" in body)
        return res
    if ext == ".xlsx":
        res = _read_xlsx_preview(path, max_rows=max_rows, max_sheets=max_sheets)
        if max_chars is not None and _serialized_chars(res) > max_chars:
            sheets = res.get("sheets", [])
            while sheets and _serialized_chars(res) > max_chars:
                last_rows = sheets[-1].get("sample_rows", [])
                if last_rows:
                    last_rows.pop()
                else:
                    sheets.pop()
            res["truncated"] = True
        return res
    if ext == ".csv":
        raw = path.read_bytes()
        text, enc = decode_bytes_auto(raw)
        reader = csv.reader(io.StringIO(text))
        rows: list[list[str]] = []
        total = 0
        for row in reader:
            total += 1
            if len(rows) < max_rows:
                rows.append(row)
        res = {
            "file_path": str(path),
            "format": "csv",
            "encoding": enc,
            "total_rows": total,
            "truncated": total > len(rows),
            "headers": rows[0] if rows else [],
            "sample_rows": rows[1:] if len(rows) > 1 else [],
        }
        if max_chars is not None:
            _clip_structured_rows(res, "sample_rows", max_chars)
        return res

    # Default: text / SQL / Python / Markdown with auto encoding & line-range slicing
    raw = path.read_bytes()
    text, enc = decode_bytes_auto(raw)
    if ext == ".ipynb":
        text = "\n".join(body for body, _, _ in notebook_cells(text))
    all_lines = dispatch_text(text).splitlines()
    s_idx = max(1, int(start_line))
    e_idx = min(len(all_lines), max(s_idx, int(end_line)))
    numbered: list[str] = []
    actual_end = s_idx - 1
    used_chars = 0
    line_clipped = False
    for ln_no in range(s_idx, e_idx + 1):
        formatted = f"{ln_no:4d} | {all_lines[ln_no - 1]}"
        sep_cost = 1 if numbered else 0
        if max_chars is not None and used_chars + sep_cost + len(formatted) > max_chars:
            if not numbered:
                suffix = " ...[truncated]" if max_chars >= 32 else ""
                numbered.append(formatted[: max(0, max_chars - len(suffix))] + suffix)
                actual_end = ln_no
                line_clipped = True
            break
        numbered.append(formatted)
        used_chars += sep_cost + len(formatted)
        actual_end = ln_no
    has_more = 0 < actual_end < len(all_lines)
    return {
        "file_path": str(path),
        "format": ext.lstrip(".") or "text",
        "encoding": enc,
        "total_lines": len(all_lines),
        "start_line": s_idx,
        "end_line": actual_end,
        "next_start_line": actual_end + 1 if has_more else None,
        "truncated": bool(has_more or line_clipped),
        "content": "\n".join(numbered),
    }
