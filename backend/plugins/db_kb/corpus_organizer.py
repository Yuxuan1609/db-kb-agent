r"""Stage 2 Corpus Organizer: SQL Topology Pruning, 100+500 Capacity Plan, 3-Layer Doc Routing & Orthogonal Shards.

Implements the finalized Stage 2 material organization rules:
1. SQL Table Topology Pruning (Rule S1/S2) & Path Compression:
   - Explicit temporary tables (`tmp_*` / `temp_*` / dropped tables) and strictly internal pipeline
     step tables (written by 1 script family, read only by that same family to produce a downstream
     table, with no external readers or document mentions) are pruned from `DataObjectNode`s
     completely (`excluded_non_node_tables`) and path-compressed (`A -> T_internal -> B` => `A -> B`).
2. `100 Visible + 500 Backend-Hidden` Dual-Layer Capacity Contract (`data_node_plan`):
   - Top tables with explicit business definitions or external dependencies get `ui_visible=True`
     (capped at `max_visible_tables=100` per catalog).
   - Minor single-family upstream tables get `ui_visible=False` (capped at `max_backend_tables=500`).
   - Exceeding `100` visible core tables or `600` total tables flags `requires_catalog_split=True`.
3. Whole-Document Non-SQL 3-Layer + Embedding Routing (`document_routing` & `standalone_text_assets`):
   - Keeps non-SQL documents at natural whole-document (or single-sheet) granularity without brittle chunking.
   - L1: Exact table identifier, SQL script stem, or >= 3 English column fingerprint matches.
   - L2: Directory tree co-location (`parent_context` affinity).
   - L3: Whole-document semantic similarity against deterministically extracted SQL Cluster Chinese Proxy
     (`[Chinese dir names + Chinese SQL filenames + SQL Chinese comments + SELECT AS Chinese aliases]`),
     using `EmbeddingGemmaAdapter` (`google/embeddinggemma-2`) with deterministic CJK bigram/phrase fallback.
   - Unmatched documents route directly to `standalone_text_assets` (`TextAsset`) without forcing onto nodes.
4. Subagent Strictly Orthogonal Output Shards (`subagent_shards`):
   - Input documents may overlap across clusters, but output ownership (`owned_node_ids`, `owned_lineage_edges`
     keyed by target table) is strictly disjoint ($O_i \cap O_j = \emptyset$).
"""
from __future__ import annotations

from collections import Counter
import difflib
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any
import yaml

from plugins.db_kb.material_sources import dispatch_text, material_format, notebook_cells
from plugins.db_kb.probes import (
    _SQL_COMMENT_LINE_RE,
    _SQL_KEYWORDS,
    _normalize_family_key,
    _read_docx_as_markdown,
    _read_xlsx_preview,
    build_table_first_corpus_plan,
    decode_bytes_auto,
    extract_sql_outline,
)

_CJK_PHRASE_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_SQL_ALIAS_CJK_RE = re.compile(
    r"\bas\s+[`\"'\[]?([\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]*)[`\"'\]]?",
    re.IGNORECASE,
)
_SQL_COMMENT_LITERAL_RE = re.compile(
    r"\bcomment\s+(?:on\s+(?:table|column)\s+\S+\s+is\s+)?['\"]([^'\"]*[\u4e00-\u9fff][^'\"]*)['\"]",
    re.IGNORECASE,
)
_SQL_QUALIFIED_COL_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]*\.([a-zA-Z_][a-zA-Z0-9_]{2,})\b")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_STRING_LIT_RE = re.compile(r"'(?:''|\\'|[^'])*'|\"(?:\"\"|\\\"|[^\"])*\"")
_SQL_TEMPLATE_VAR_RE = re.compile(r"\$\{[^}]+\}|\{[a-zA-Z0-9_]+\}")
_SQL_DATE_SUFFIX_IN_IDENT_RE = re.compile(
    r"_(?:20\d{6}|20\d{4}|2[0-9][01]\d[0-3]\d|[01]\d[0-3]\d_[01]\d[0-3]\d)(?=\b|_)"
)
_SQL_NUM_LIT_RE = re.compile(r"(?<![a-zA-Z0-9_$.])[-+]?\d+(?:\.\d+)?(?![a-zA-Z0-9_$.])")
_SQL_IN_LIST_RE = re.compile(r"\bin\s*\(\s*\?(?:\s*,\s*\?)+\s*\)", re.IGNORECASE)
_GENERIC_COL_NAMES = {
    "id", "name", "type", "status", "code", "cnt", "num", "amt", "dt", "date",
    "day", "month", "year", "time", "flag", "ind", "val", "value", "remark",
    "desc", "info", "data", "row_number", "rank", "dense_rank", "count", "sum",
    "max", "min", "avg", "coalesce", "nvl", "cast", "substr", "substring", "trim",
}


class EmbeddingGemmaAdapter:
    """Standard HuggingFace SentenceTransformer wrapper for `google/embeddinggemma-2`.

    Follows the official HuggingFace calling convention:
    - `prompt_name="SearchQuery"` for asymmetric queries / document routing
    - `prompt_name="Document"` or `"title: {title} | text: {text}"` for cluster/table profiles
    - `prompt_name="Clustering"` for symmetric clustering
    - `prompt_name="SentenceSimilarity"` for symmetric sentence similarity
    """

    def __init__(
        self,
        model_name_or_path: str = "google/embeddinggemma-2",
        *,
        truncate_dim: int | None = 256,
        text_only: bool = True,
        device: str | None = None,
    ) -> None:
        from sentence_transformers import SentenceTransformer

        config_kwargs = {"vision_config": None, "audio_config": None} if text_only else None
        self.model = SentenceTransformer(
            model_name_or_path,
            device=device,
            truncate_dim=truncate_dim,
            config_kwargs=config_kwargs,
        )
        self.truncate_dim = truncate_dim

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        vecs = self.model.encode(
            texts,
            prompt_name="SearchQuery",
            normalize_embeddings=True,
            truncate_dim=self.truncate_dim,
        )
        return [[float(x) for x in row] for row in vecs]

    def encode_documents(
        self, texts: list[str], titles: list[str] | None = None
    ) -> list[list[float]]:
        if titles and len(titles) == len(texts):
            formatted = [f"title: {t or 'none'} | text: {c}" for t, c in zip(titles, texts)]
            vecs = self.model.encode(
                formatted,
                normalize_embeddings=True,
                truncate_dim=self.truncate_dim,
            )
        else:
            vecs = self.model.encode(
                texts,
                prompt_name="Document",
                normalize_embeddings=True,
                truncate_dim=self.truncate_dim,
            )
        return [[float(x) for x in row] for row in vecs]

    def encode_clustering(self, texts: list[str]) -> list[list[float]]:
        vecs = self.model.encode(
            texts,
            prompt_name="Clustering",
            normalize_embeddings=True,
            truncate_dim=self.truncate_dim,
        )
        return [[float(x) for x in row] for row in vecs]


def extract_sql_chinese_and_columns(
    sql_text: str, rel_path: Path, known_tables: set[str]
) -> tuple[list[str], set[str]]:
    """Deterministically extract Chinese proxy terms and English column identifiers from SQL."""
    cjk_terms: list[str] = []
    seen_cjk: set[str] = set()

    def _add_cjk(raw_str: str) -> None:
        for m in _CJK_PHRASE_RE.finditer(raw_str):
            phrase = m.group(0)
            if phrase not in seen_cjk:
                seen_cjk.add(phrase)
                cjk_terms.append(phrase)

    for part in rel_path.parts:
        _add_cjk(part)

    for line in sql_text.splitlines():
        m_line_comment = _SQL_COMMENT_LINE_RE.match(line)
        if m_line_comment:
            _add_cjk(m_line_comment.group(1))
            continue
        if "--" in line:
            _add_cjk(line.split("--", 1)[1])
        for m_alias in _SQL_ALIAS_CJK_RE.finditer(line):
            _add_cjk(m_alias.group(1))
        for m_lit in _SQL_COMMENT_LITERAL_RE.finditer(line):
            _add_cjk(m_lit.group(1))

    for m_blk in re.finditer(r"/\*(.*?)\*/", sql_text, re.DOTALL):
        _add_cjk(m_blk.group(1))

    table_short_names = {t.rsplit(".", 1)[-1] for t in known_tables} | set(known_tables)
    col_tokens: set[str] = set()
    for m_col in _SQL_QUALIFIED_COL_RE.finditer(sql_text):
        col = m_col.group(1).lower()
        if (
            col not in _SQL_KEYWORDS
            and col not in _GENERIC_COL_NAMES
            and col not in table_short_names
            and not col.isdigit()
        ):
            col_tokens.add(col)

    return cjk_terms, col_tokens


def compute_sql_digest(sql_text: str) -> tuple[str, list[str]]:
    """Compute Percona `pt-query-digest` / MySQL `DIGEST_TEXT` style normalized SQL skeleton.

    Steps:
    1. Strip block comments `/* ... */` and single-line `-- ...` comments.
    2. Normalize `${var}` template variables to `{VAR}` and dynamic table date suffixes to `_{DATE}`.
    3. Mask quoted string literals (`'2025-07-07'`, `'03'`) and standalone numeric constants to `?`.
    4. Collapse variable-length `IN (?, ?, ...)` lists into `in (?+)`.
    5. Lowercase and normalize whitespace per non-empty line, returning `(digest_hash, digest_lines)`.
    """
    no_block = _SQL_BLOCK_COMMENT_RE.sub(" ", sql_text)
    norm_lines: list[str] = []
    for raw_line in no_block.splitlines():
        line = _SQL_STRING_LIT_RE.sub("?", raw_line)
        if "--" in line:
            line = line.split("--", 1)[0]
        line = _SQL_TEMPLATE_VAR_RE.sub("{VAR}", line)
        line = _SQL_DATE_SUFFIX_IN_IDENT_RE.sub("_{DATE}", line)
        line = _SQL_NUM_LIT_RE.sub("?", line)
        line = re.sub(r"\s+", " ", line).strip().lower()
        if line:
            norm_lines.append(line)
    joined = "\n".join(norm_lines)
    joined = _SQL_IN_LIST_RE.sub("in (?+)", joined)
    final_lines = [ln for ln in joined.splitlines() if ln.strip()]
    digest_hash = hashlib.sha1("\n".join(final_lines).encode("utf-8", errors="ignore")).hexdigest()[:12]
    return digest_hash, final_lines


def extract_family_logic_diffs(root: Path, rel_files: list[str], max_diff_lines: int = 40) -> dict[str, Any]:
    """Fold identical `digest_hash` snapshots and extract compact diff hunks only when logic changes."""
    if not rel_files:
        return {
            "canonical_file": None,
            "snapshot_count": 0,
            "distinct_digest_count": 0,
            "digest_hash": "",
            "logic_diff_hunks": [],
        }
    versions: list[tuple[str, str, list[str]]] = []
    for rel in sorted(rel_files):
        fpath = root / rel
        try:
            text, _ = decode_bytes_auto(fpath.read_bytes())
            d_hash, d_lines = compute_sql_digest(text)
            versions.append((rel, d_hash, d_lines))
        except OSError:
            continue

    if not versions:
        return {
            "canonical_file": rel_files[-1],
            "snapshot_count": len(rel_files),
            "distinct_digest_count": 0,
            "digest_hash": "",
            "logic_diff_hunks": [],
        }

    canonical_rel, canonical_hash, _ = versions[-1]
    distinct_versions: list[tuple[str, str, list[str]]] = []
    seen_hashes: set[str] = set()
    for rel, d_hash, d_lines in versions:
        if d_hash not in seen_hashes:
            seen_hashes.add(d_hash)
            distinct_versions.append((rel, d_hash, d_lines))

    diff_hunks: list[dict[str, Any]] = []
    for idx in range(1, len(distinct_versions)):
        prev_rel, prev_hash, prev_lines = distinct_versions[idx - 1]
        curr_rel, curr_hash, curr_lines = distinct_versions[idx]
        diff = list(
            difflib.unified_diff(
                prev_lines,
                curr_lines,
                fromfile=prev_rel,
                tofile=curr_rel,
                n=2,
                lineterm="",
            )
        )
        if diff:
            diff_hunks.append({
                "from_file": prev_rel,
                "from_digest": prev_hash,
                "to_file": curr_rel,
                "to_digest": curr_hash,
                "diff_lines": diff[2 : 2 + max_diff_lines],
            })

    return {
        "canonical_file": canonical_rel,
        "snapshot_count": len(versions),
        "distinct_digest_count": len(distinct_versions),
        "digest_hash": canonical_hash,
        "logic_diff_hunks": diff_hunks,
    }


def consolidate_table_clusters(
    groups: list[list[str]],
    tables: dict[str, dict[str, Any]],
    families: dict[str, dict[str, Any]],
    broad_families: list[str],
    *,
    target_clusters: int = 20,
    max_clusters: int = 50,
) -> list[list[str]]:
    """Consolidate small tail clusters so total clusters stay <= min(target_clusters, max_clusters)."""
    cap = max(1, min(target_clusters, max_clusters))
    if len(groups) <= cap:
        return [sorted(g) for g in groups]

    broad_set = set(broad_families)

    def _group_signature(g: list[str]) -> Counter[str]:
        sig: Counter[str] = Counter()
        for t in g:
            schema = t.split(".", 1)[0] if "." in t else "default"
            sig[f"schema:{schema}"] += 1.0
            short = re.sub(r"\{[^}]+\}", "", t.rsplit(".", 1)[-1])
            toks = [tok for tok in short.split("_") if len(tok) >= 2]
            if toks:
                sig[f"prefix:{toks[0]}"] += 1.5
            fams = (tables[t]["written_by_families"] | tables[t]["read_by_families"]) - broad_set
            for f in fams:
                ctx = families[f]["parent_context"]
                if ctx not in {"root", "{PERIOD}"}:
                    sig[f"dir:{ctx}"] += 2.5
                for up in families[f]["read_tables"]:
                    sig[f"up:{up}"] += 0.8
        return sig

    # Sort by cluster size descending, then first table name ascending
    working = [sorted(g) for g in sorted(groups, key=lambda x: (-len(x), x[0]))]
    while len(working) > cap:
        tail = working.pop()
        tail_sig = _group_signature(tail)
        best_idx = len(working) - 1
        best_score = -1.0
        for idx, cand in enumerate(working):
            score = _counter_cosine(tail_sig, _group_signature(cand))
            # Soft penalty against merging into an already very large cluster (> 35 tables)
            if len(cand) > 35:
                score *= 0.25
            if score > best_score:
                best_score = score
                best_idx = idx
        working[best_idx] = sorted(working[best_idx] + tail)

    working.sort(key=lambda x: x[0])
    return working


def _cjk_and_word_features(text: str) -> Counter[str]:
    """Build deterministic CJK 2-gram + phrase + word features for semantic similarity fallback."""
    counts: Counter[str] = Counter()
    for phrase in _CJK_PHRASE_RE.findall(text):
        counts[f"cjk_p:{phrase}"] += 2.0
        for i in range(len(phrase) - 1):
            counts[f"cjk_bi:{phrase[i:i+2]}"] += 1.0
    for word in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", text.lower()):
        if word not in _SQL_KEYWORDS and word not in _GENERIC_COL_NAMES:
            counts[f"w:{word}"] += 1.0
    return counts


def _counter_cosine(left: Counter[str], right: Counter[str]) -> float:
    common = set(left.keys()) & set(right.keys())
    if not common:
        return 0.0
    dot = sum(left[k] * right[k] for k in common)
    n1 = math.sqrt(sum(v * v for v in left.values()))
    n2 = math.sqrt(sum(v * v for v in right.values()))
    return dot / (n1 * n2) if n1 and n2 else 0.0


def extract_whole_document_units(path: Path, rel_path: str) -> list[dict[str, Any]]:
    """Build natural whole-document (or single-sheet) routing units without brittle fine-grained chunking."""
    ext = material_format(path)
    parent_ctx = _normalize_family_key(Path(rel_path)).split("::", 1)[0]
    if ext == ".xlsx":
        units = []
        for sheet in _read_xlsx_preview(path, max_rows=None)["sheets"]:
            sname = sheet["sheet_name"]
            text = sname + "\n" + "\n".join(" ".join(row) for row in sheet["sample_rows"])
            if text.strip():
                units.append({
                    "unit_id": f"{rel_path}#{sname}",
                    "rel_path": rel_path,
                    "sheet_name": sname,
                    "format": "xlsx",
                    "parent_context": parent_ctx,
                    "title": f"{Path(rel_path).stem} - {sname}",
                    "text": text,
                })
        return units
    if ext == ".docx":
        content = _read_docx_as_markdown(path, max_paragraphs=None)["content"]
    elif ext == ".pdf":
        from plugins.db_kb.doc_parser import parse_document

        document = parse_document(path, ocr_mode="off", verify=False)
        if document["parse_outcome"] == "failed":
            raise ValueError(f"PDF text extraction failed: {document['integrity']['diagnostics']}")
        content = "\n".join(ev["raw_text"] for ev in document["evidence"] if ev.get("raw_text"))
    else:
        content, _ = decode_bytes_auto(path.read_bytes())
        if ext == ".ipynb":
            content = "\n".join(body for body, _, _ in notebook_cells(content))
        else:
            content = dispatch_text(content)
    return [{
        "unit_id": rel_path,
        "rel_path": rel_path,
        "sheet_name": None,
        "format": ext.lstrip(".") or "text",
        "parent_context": parent_ctx,
        "title": Path(rel_path).stem,
        "text": content,
    }]


def compress_lineage_paths(
    active_targets: list[str],
    pruned_tables: set[str],
    direct_upstreams: dict[str, set[str]],
) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """Perform Path Compression across pruned internal/ephemeral tables (`A -> T_internal -> B` => `A -> B`)."""
    compressed_map: dict[str, list[str]] = {}
    compressed_edges: list[dict[str, Any]] = []
    for target in sorted(active_targets):
        effective_sources: set[str] = set()
        via_map: dict[str, set[str]] = {}
        queue: list[tuple[str, list[str]]] = [
            (src, []) for src in sorted(direct_upstreams.get(target, set())) if src != target
        ]
        visited: set[str] = {target}
        while queue:
            curr, chain = queue.pop(0)
            if curr in visited:
                continue
            visited.add(curr)
            if curr in pruned_tables:
                next_hop = direct_upstreams.get(curr, set()) - visited
                for up in sorted(next_hop):
                    queue.append((up, chain + [curr]))
            else:
                effective_sources.add(curr)
                via_map.setdefault(curr, set()).update(chain)
        compressed_map[target] = sorted(effective_sources)
        for src in sorted(effective_sources):
            compressed_edges.append({
                "from_table": src,
                "to_table": target,
                "via_compressed_tables": sorted(via_map.get(src, set())),
            })
    return compressed_map, compressed_edges


def route_whole_documents(
    whole_doc_units: list[dict[str, Any]],
    clusters: list[dict[str, Any]],
    families: dict[str, dict[str, Any]],
    broad_families: list[str],
    embedding_adapter: EmbeddingGemmaAdapter | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Route whole non-SQL documents/sheets to clusters via L1 (identifier/col), L2 (dir), L3 (Chinese proxy)."""
    if not whole_doc_units:
        return [], []
    if not clusters:
        standalone = [
            {
                "unit_id": u["unit_id"],
                "rel_path": u["rel_path"],
                "sheet_name": u["sheet_name"],
                "format": u["format"],
                "title": u["title"],
                "reason": "no_sql_clusters",
            }
            for u in whole_doc_units
        ]
        return [], standalone

    cluster_meta = []
    for c in clusters:
        c_fams = set(c["script_families"]) - set(broad_families)
        c_dirs = {
            families[f]["parent_context"] for f in c_fams
            if families[f]["parent_context"] not in {"root", "{PERIOD}"}
        }
        c_stems = {
            Path(fpath).stem.lower()
            for f in c_fams for fpath in families[f]["files"]
            if len(Path(fpath).stem) >= 3
        }
        c_tables = (
            set(c["core_produced_tables"])
            | set(c["domain_upstream_tables"])
            | set(c["ephemeral_tmp_tables"])
            | set(c["shared_tmp_tables"])
            | set(c.get("internal_step_tables", []))
        )
        explicit_units = {
            f"{m['rel_path']}#{m['sheet_name']}" if "sheet_name" in m else m["rel_path"]
            for m in c["explicit_doc_mentions"]
        }
        cluster_meta.append({
            "cluster_id": c["cluster_id"],
            "dirs": c_dirs,
            "stems": c_stems,
            "tables": c_tables,
            "explicit_units": explicit_units,
            "cols": set(c.get("column_fingerprint", [])),
            "proxy_features": _cjk_and_word_features(
                c.get("chinese_proxy_text", "") + " " + " ".join(c["core_produced_tables"])
            ),
        })

    emb_sim_matrix: list[list[float]] | None = None
    if embedding_adapter is not None:
        try:
            doc_vecs = embedding_adapter.encode_queries([u["text"][:2000] for u in whole_doc_units])
            cluster_vecs = embedding_adapter.encode_documents(
                [c.get("chinese_proxy_text") or " ".join(c["core_produced_tables"]) for c in clusters],
                titles=[c["cluster_id"] for c in clusters],
            )
            emb_sim_matrix = [
                [
                    sum(dv[k] * cv[k] for k in range(min(len(dv), len(cv))))
                    for cv in cluster_vecs
                ]
                for dv in doc_vecs
            ]
        except Exception:
            emb_sim_matrix = None

    routed_records: list[dict[str, Any]] = []
    standalone_assets: list[dict[str, Any]] = []

    for u_idx, unit in enumerate(whole_doc_units):
        u_id = unit["unit_id"]
        u_rel = unit["rel_path"]
        u_dir = unit["parent_context"]
        u_text_lower = unit["text"].lower()
        u_words = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", u_text_lower))
        u_feats = _cjk_and_word_features(unit["title"] + "\n" + unit["text"][:4000])

        l1_hits: list[dict[str, Any]] = []
        l2_hits: list[dict[str, Any]] = []
        l3_candidates: list[dict[str, Any]] = []

        for c_idx, cm in enumerate(cluster_meta):
            cid = cm["cluster_id"]
            col_overlap = u_words & cm["cols"]
            stem_hit = any(stem in u_text_lower for stem in cm["stems"] if len(stem) >= 4)
            if u_id in cm["explicit_units"] or u_rel in cm["explicit_units"] or len(col_overlap) >= 3 or stem_hit:
                l1_hits.append({
                    "cluster_id": cid,
                    "layer": "L1_identifier_or_column_fingerprint",
                    "score": 1.0,
                })
                continue

            if u_dir not in {"root", "{PERIOD}"} and any(
                u_dir == d or u_dir.startswith(d + "/") or d.startswith(u_dir + "/")
                for d in cm["dirs"]
            ):
                l2_hits.append({
                    "cluster_id": cid,
                    "layer": "L2_directory_tree_affinity",
                    "score": 0.85,
                })
                continue

            lex_sim = _counter_cosine(u_feats, cm["proxy_features"])
            if emb_sim_matrix is not None:
                emb_sim = max(0.0, emb_sim_matrix[u_idx][c_idx])
                sim_score = round(0.6 * emb_sim + 0.4 * lex_sim, 4)
            else:
                sim_score = round(lex_sim, 4)

            if sim_score >= 0.18:
                l3_candidates.append({
                    "cluster_id": cid,
                    "layer": "L3_chinese_proxy_similarity",
                    "score": sim_score,
                })

        if l1_hits or l2_hits:
            matched = l1_hits + l2_hits
        elif l3_candidates:
            l3_candidates.sort(key=lambda item: (-item["score"], item["cluster_id"]))
            matched = l3_candidates[:2]
        else:
            matched = []

        if matched:
            routed_records.append({
                "unit_id": u_id,
                "rel_path": u_rel,
                "sheet_name": unit["sheet_name"],
                "format": unit["format"],
                "title": unit["title"],
                "matched_clusters": matched,
            })
        else:
            standalone_assets.append({
                "unit_id": u_id,
                "rel_path": u_rel,
                "sheet_name": unit["sheet_name"],
                "format": unit["format"],
                "title": unit["title"],
                "reason": "unmatched_by_L1_L2_L3_routed_to_standalone_text_asset",
            })

    return routed_records, standalone_assets


def build_capacity_and_shard_plan(
    *,
    lifecycle: dict[str, list[str]],
    internal_step_tables: list[str],
    explicitly_dropped: set[str],
    tables: dict[str, dict[str, Any]],
    clusters: list[dict[str, Any]],
    compressed_edges: list[dict[str, Any]],
    document_routing: list[dict[str, Any]],
    max_visible_tables: int = 100,
    max_backend_tables: int = 500,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build the 100+500 dual-layer `data_node_plan` and strictly orthogonal `subagent_shards`."""
    pruned_non_node_set = (
        set(lifecycle["single_family_ephemeral_tmp"])
        | set(lifecycle["cross_family_shared_tmp"])
        | set(internal_step_tables)
        | (explicitly_dropped - set(lifecycle["core_produced"]))
    )

    candidate_nodes = (
        lifecycle["core_produced"]
        + lifecycle["global_super_hub_upstreams"]
        + lifecycle["domain_specific_upstreams"]
    )
    primary_visible_candidates = []
    minor_backend_candidates = []
    for t in candidate_nodes:
        t_data = tables[t]
        fam_deg = len(t_data["written_by_families"] | t_data["read_by_families"])
        is_prod = t in set(lifecycle["core_produced"])
        is_hub = t in set(lifecycle["global_super_hub_upstreams"])
        has_doc = bool(t_data["doc_mentions"])
        if is_prod or is_hub or has_doc or fam_deg >= 2:
            primary_visible_candidates.append((
                (1 if has_doc else 0, 1 if is_prod else 0, fam_deg, t),
                t,
            ))
        else:
            minor_backend_candidates.append((fam_deg, t))

    primary_visible_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], item[1]))
    minor_backend_candidates.sort(key=lambda item: (-item[0], item[1]))

    visible_top_tables = [t for _, t in primary_visible_candidates[:max_visible_tables]]
    overflow_visible = [t for _, t in primary_visible_candidates[max_visible_tables:]]
    backend_hidden_tables = (
        overflow_visible + [t for _, t in minor_backend_candidates]
    )[:max_backend_tables]
    requires_catalog_split = (
        len(candidate_nodes) > (max_visible_tables + max_backend_tables)
    )

    data_node_plan = {
        "max_visible_tables": max_visible_tables,
        "max_backend_tables": max_backend_tables,
        "visible_top_tables": visible_top_tables,
        "backend_hidden_tables": backend_hidden_tables,
        "excluded_non_node_tables": sorted(pruned_non_node_set),
        "requires_catalog_split": requires_catalog_split,
    }

    edges_by_target: dict[str, list[dict[str, Any]]] = {}
    for edge in compressed_edges:
        edges_by_target.setdefault(edge["to_table"], []).append(edge)
    docs_by_cluster: dict[str, list[dict[str, Any]]] = {c["cluster_id"]: [] for c in clusters}
    for route in document_routing:
        for matched in route["matched_clusters"]:
            cid = matched["cluster_id"]
            if cid in docs_by_cluster:
                docs_by_cluster[cid].append({
                    "unit_id": route["unit_id"],
                    "rel_path": route["rel_path"],
                    "sheet_name": route["sheet_name"],
                    "match_layer": matched["layer"],
                    "score": matched["score"],
                })

    subagent_shards = [
        {
            "shard_id": c["cluster_id"],
            "owned_node_ids": c["core_produced_tables"],
            "owned_lineage_edges": [
                edge for t in c["core_produced_tables"] for edge in edges_by_target.get(t, [])
            ],
            "folded_internal_and_tmp_tables": sorted(
                set(c.get("internal_step_tables", []))
                | set(c["ephemeral_tmp_tables"])
                | set(c["shared_tmp_tables"])
            ),
            "readonly_upstream_refs": sorted(
                set(c["domain_upstream_tables"]) | set(c["global_hub_upstreams"])
            ),
            "family_logic_diffs": c.get("family_logic_diffs", []),
            "input_documents": docs_by_cluster.get(c["cluster_id"], []),
        }
        for c in clusters
    ]

    return data_node_plan, subagent_shards


def _table_to_node_id(table_fqn: str, used: set[str]) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", table_fqn.lower()).strip("_")
    candidate = f"node_{slug}" if slug else "node_table"
    if candidate in used:
        short_hash = hashlib.sha1(table_fqn.encode("utf-8")).hexdigest()[:6]
        candidate = f"{candidate}_{short_hash}"
    used.add(candidate)
    return candidate


def export_corpus_baseline_bundle(
    source_dir: str | Path,
    output_dir: str | Path,
    *,
    catalog_id: str = "stage2_baseline_catalog",
    target_clusters: int = 20,
    max_clusters: int = 50,
    max_visible_tables: int = 100,
    max_backend_tables: int = 500,
    embedding_adapter: Any = None,
    consolidate_clusters: bool = True,
    derive_domains: bool = True,
    metadata_only_paths: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Export the Stage 2 deterministic baseline bundle for downstream Topology & Subagent Option C passes.

    Produces:
    1. `corpus_plan.json`: Full output of `build_table_first_corpus_plan`.
    2. `shards/<cluster_id>_dossier.json`: Self-contained Cluster Dossiers with SQL statement outlines,
       Percona `logic_diff_hunks`, routed non-SQL document texts, and the pre-populated Option C
       Isomorphic Semantic Draft template (`option_c_semantic_template`).
    3. `shards/standalone_docs_dossier.json`: Standalone non-SQL document units for `TextAsset` extraction.
    4. `candidate_catalog/`: A schema-valid v0.2 Catalog (`catalog.yaml`, `graph/nodes.yaml`,
       `graph/edges.yaml`, `sources/snapshots/snap_baseline.yaml`, `texts/`) ready for immediate
       loading via `load_knowledge_assets()` and topological super-node ordering tests.
    """
    src_root = Path(source_dir).resolve()
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    plan = build_table_first_corpus_plan(
        src_root,
        max_visible_tables=max_visible_tables,
        max_backend_tables=max_backend_tables,
        target_clusters=target_clusters,
        max_clusters=max_clusters,
        embedding_adapter=embedding_adapter,
        consolidate_clusters=consolidate_clusters,
        metadata_only_paths=metadata_only_paths,
    )

    plan_path = out_root / "corpus_plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    # Map every valid physical table to a deterministic node_id
    visible_set = set(plan["data_node_plan"]["visible_top_tables"])
    all_valid_tables = (
        plan["data_node_plan"]["visible_top_tables"]
        + plan["data_node_plan"]["backend_hidden_tables"]
    )
    used_node_ids: set[str] = set()
    table_to_nid: dict[str, str] = {
        t: _table_to_node_id(t, used_node_ids) for t in all_valid_tables
    }

    # Build table -> cluster domain mapping
    table_to_domain: dict[str, str] = {}
    domains_meta: dict[str, dict[str, Any]] = {
        "shared_upstreams": {
            "name": "公共与跨域源表池",
            "description": "被多个业务簇读取或尚未绑定单一产出簇的外部源表。",
        }
    }
    for cluster in plan["table_clusters"]:
        cid = cluster["cluster_id"]
        preview_cjk = (cluster.get("chinese_proxy_text") or "")[:40].strip()
        domains_meta[cid] = {
            "name": f"{cid} ({preview_cjk or ', '.join(cluster['core_produced_tables'][:2])})",
            "description": f"包含 {len(cluster['core_produced_tables'])} 张核心产出表的确定性业务簇。",
        }
        for t in cluster["core_produced_tables"]:
            table_to_domain[t] = cid
        for t in cluster["domain_upstream_tables"]:
            table_to_domain.setdefault(t, cid)

    # Compute deterministic in-degree and out-degree on valid nodes for position.stage
    in_deg: Counter[str] = Counter()
    out_deg: Counter[str] = Counter()
    valid_edges: list[dict[str, Any]] = []
    seen_edge_pairs: set[tuple[str, str]] = set()
    edge_by_pair: dict[tuple[str, str], str] = {}
    for idx, edge in enumerate(plan["compressed_lineage_edges"], 1):
        u, v = edge["from_table"], edge["to_table"]
        if u in table_to_nid and v in table_to_nid and (u, v) not in seen_edge_pairs:
            seen_edge_pairs.add((u, v))
            in_deg[v] += 1
            out_deg[u] += 1
            eid = f"edge_lineage_{idx:04d}"
            edge_by_pair[(u, v)] = eid
            via = edge.get("via_compressed_tables") or []
            summary = (
                f"经内部步骤表 ({', '.join(via[:3])}) 路径压缩后的确定性血缘依赖。"
                if via
                else "从 SQL 加工脚本确定性提取的直接血缘依赖。"
            )
            valid_edges.append({
                "edge_id": eid,
                "kind": "lineage",
                "from_node_id": table_to_nid[u],
                "to_node_id": table_to_nid[v],
                "basis": "inferred",
                "summary": summary,
            })

    nodes_yaml_list: list[dict[str, Any]] = []
    for t in all_valid_tables:
        nid = table_to_nid[t]
        schema, short_name = (t.split(".", 1) if "." in t else ("default", t))
        if in_deg[t] == 0 and out_deg[t] > 0:
            stage = "upstream"
        elif in_deg[t] > 0 and out_deg[t] > 0:
            stage = "intermediate"
        elif in_deg[t] > 0 and out_deg[t] == 0:
            stage = "result"
        else:
            stage = "upstream" if t not in set(plan["table_lifecycle"]["core_produced"]) else "result"

        dom_id = table_to_domain.get(t, "shared_upstreams")
        nodes_yaml_list.append({
            "node_id": nid,
            "title": t,
            "ui_visible": t in visible_set,
            "domain_ids": [dom_id] if derive_domains else [],
            "basis": "inferred",
            "position": {
                "stage": stage,
                "basis": "inferred",
                "note": f"table_lifecycle={plan['tables'][t]['table_lifecycle']}",
            },
            "object": {
                "type": "table",
                "environment": "prod",
                "database": "default",
                "schema": schema,
                "name": short_name,
                "fully_qualified_name": t,
            },
            "fields": [],
        })

    # Write candidate_catalog/
    cat_root = out_root / "candidate_catalog"
    (cat_root / "graph").mkdir(parents=True, exist_ok=True)
    (cat_root / "sources" / "snapshots").mkdir(parents=True, exist_ok=True)
    (cat_root / "texts").mkdir(parents=True, exist_ok=True)

    (cat_root / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "catalog_id": catalog_id,
                "format_version": "0.2",
                "title": f"Stage 2 Deterministic Baseline ({src_root.name})",
                "domains": domains_meta if derive_domains else {},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (cat_root / "graph" / "nodes.yaml").write_text(
        yaml.safe_dump({"nodes": nodes_yaml_list}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (cat_root / "graph" / "edges.yaml").write_text(
        yaml.safe_dump({"edges": valid_edges}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (cat_root / "sources" / "snapshots" / "snap_baseline.yaml").write_text(
        yaml.safe_dump({"versions": [], "items": []}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # Extract whole-document units once so we can embed bounded text into shard dossiers
    doc_units_by_id: dict[str, dict[str, Any]] = {}
    document_paths = {d["rel_path"] for d in plan["document_routing"] + plan["standalone_text_assets"]}
    for rel in sorted(document_paths):
        for u in extract_whole_document_units(src_root / rel, rel):
            doc_units_by_id[u["unit_id"]] = u

    # Write shards/cluster_XXX_dossier.json and standalone_docs_dossier.json
    shards_dir = out_root / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)
    cluster_by_id = {c["cluster_id"]: c for c in plan["table_clusters"]}

    for shard in plan["subagent_shards"]:
        cid = shard["shard_id"]
        c_meta = cluster_by_id[cid]
        sql_dossiers: list[dict[str, Any]] = []
        for fk in c_meta["script_families"]:
            f_info = plan["script_families"][fk]
            v_dig = f_info["version_digest"]
            canon_rel = v_dig["canonical_file"]
            stmt_outline: list[dict[str, Any]] = []
            if canon_rel and (src_root / canon_rel).is_file():
                try:
                    stmt_outline = extract_sql_outline(src_root / canon_rel).get("statements", [])[:30]
                except Exception:
                    stmt_outline = []
            sql_dossiers.append({
                "family_key": fk,
                "canonical_file": canon_rel,
                "snapshot_count": v_dig["snapshot_count"],
                "distinct_digest_count": v_dig["distinct_digest_count"],
                "digest_hash": v_dig["digest_hash"],
                "logic_diff_hunks": v_dig["logic_diff_hunks"],
                "written_tables": f_info["written_tables"],
                "read_tables": f_info["read_tables"],
                "statement_outline": stmt_outline,
            })

        routed_docs: list[dict[str, Any]] = []
        for doc_ref in shard["input_documents"]:
            u_obj = doc_units_by_id.get(doc_ref["unit_id"], {})
            routed_docs.append({
                **doc_ref,
                "title": u_obj.get("title", doc_ref["rel_path"]),
                "text_excerpt": (u_obj.get("text") or "")[:4000],
            })

        option_c_template = {
            "shard_id": cid,
            "nodes_semantic": {
                table_to_nid[t]: {
                    "fully_qualified_name": t,
                    "title": "",
                    "business_definition": "",
                    "effect_outlook": {"text": "", "basis": "inferred"},
                    "basis": "inferred",
                    "key_fields_semantic": [],
                }
                for t in shard["owned_node_ids"]
                if t in table_to_nid
            },
            "edges_semantic": {
                edge_by_pair[(e["from_table"], e["to_table"])]: {
                    "from_table": e["from_table"],
                    "to_table": e["to_table"],
                    "summary": "",
                    "cardinality": "unknown",
                    "basis": "inferred",
                    "field_mappings": [],
                }
                for e in shard["owned_lineage_edges"]
                if (e["from_table"], e["to_table"]) in edge_by_pair
            },
            "texts_draft": [],
        }

        dossier = {
            "shard_id": cid,
            "owned_node_ids": [table_to_nid[t] for t in shard["owned_node_ids"] if t in table_to_nid],
            "owned_tables": shard["owned_node_ids"],
            "owned_lineage_edges": shard["owned_lineage_edges"],
            "folded_internal_and_tmp_tables": shard["folded_internal_and_tmp_tables"],
            "readonly_upstream_refs": shard["readonly_upstream_refs"],
            "chinese_proxy_text": c_meta["chinese_proxy_text"],
            "column_fingerprint": c_meta["column_fingerprint"],
            "sql_family_dossiers": sql_dossiers,
            "routed_document_dossiers": routed_docs,
            "option_c_semantic_template": option_c_template,
        }
        (shards_dir / f"{cid}_dossier.json").write_text(
            json.dumps(dossier, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    standalone_dossiers = []
    for item in plan["standalone_text_assets"]:
        u_obj = doc_units_by_id.get(item["unit_id"], {})
        standalone_dossiers.append({
            **item,
            "text_excerpt": (u_obj.get("text") or "")[:4000],
        })
    (shards_dir / "standalone_docs_dossier.json").write_text(
        json.dumps(standalone_dossiers, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "output_dir": str(out_root),
        "corpus_plan_path": str(plan_path),
        "candidate_catalog_dir": str(cat_root),
        "shards_dir": str(shards_dir),
        "shard_count": len(plan["subagent_shards"]),
        "total_catalog_nodes": len(nodes_yaml_list),
        "visible_catalog_nodes": len(visible_set),
        "total_catalog_edges": len(valid_edges),
        "standalone_doc_count": len(standalone_dossiers),
    }

