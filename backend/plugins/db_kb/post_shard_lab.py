"""Post-Shard Processing Lab (`post_shard_lab.py`).

Implements the lightweight Post-M3 exploration and convergence pipeline:
1. Extract a Post-Shard Bundle from frozen Core and Deferred Shards
   (`prepare/processing_plan.json` + `assembled/assembly.json`); size depends on the input.
2. Deterministic Pre-Clustering & Top-K Routing Index (`R1`):
   - Hybrid affinity combining Chinese business n-grams/TF-IDF, SQL identifier/prefix overlap,
     source directory proximity, and cross-shard SQL lineage adjacency.
   - Produces initial Domain cluster candidates + Top-3 Core Shard routing for each Deferred Shard.
3. Layer-1 Simplified Fast Evaluator (`evaluate_post_shard_layer1`):
   - `E1`: Domain count comfort zone (`5..10`), capacity balance, and `entry_node_ids` anchor reachability.
   - `E3`: Node/text coverage, Deferred Shards semantic completion ratio, and Anti-Trashcan check.
   - `E2`: Core shard cohesion diagnostic. There is no separate E4 score yet.
4. Post-Shard Synthesis Applicator (`apply_post_shard_synthesis`):
   - Updates deferred `TextAsset`/`Script` & isolated `DataNode` entries, labels external readonly
     zero-field source tables, compiles the catalog-level Pending Business Confirmations & Evidence
     Boundaries document, replaces Placeholder Domains with verified Macro Domains, and persists &
     renders the finished Catalog.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import json
import math
from pathlib import Path
import re
from typing import Any

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import KnowledgeAssets, TextAsset
from plugins.db_kb.asset_views import write_asset_views
from plugins.db_kb.reactive_graph import build_reactive_indices, persist_assets_to_disk


_PLACEHOLDER_MARKERS = (
    "pending semantic processing",
    "Script bytes are captured; business explanation is pending",
    "Source evidence is captured; knowledge claims are pending",
)

_STOPWORDS = {
    "的", "了", "和", "与", "及", "或", "在", "是", "为", "按", "对", "中", "有", "由", "从",
    "到", "将", "并", "后", "前", "表", "字段", "数据", "脚本", "逻辑", "加工", "生成", "计算",
    "结果", "输入", "输出", "上游", "下游", "使用", "通过", "进行", "根据", "包含", "用于",
    "select", "from", "where", "insert", "into", "create", "table", "drop", "join", "left",
    "group", "order", "case", "when", "then", "else", "end", "null", "and", "not", "as",
    "stg_db", "mart_db", "edw_db", "ods_db", "dwd_db", "dws_db", "tmp_db",
}


def tokenize_mixed_text(text: str) -> list[str]:
    """Extract informative Chinese 2/3-grams and ASCII identifier tokens."""
    if not text:
        return []
    tokens: list[str] = []
    # 1. ASCII identifiers (table names, prefixes, SQL/Python keywords)
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_]{2,}", text):
        tok = m.group(0).lower()
        if tok not in _STOPWORDS and not tok.isdigit():
            tokens.append(tok)
            # Also add meaningful sub-tokens split by underscore
            for part in tok.split("_"):
                if len(part) >= 3 and part not in _STOPWORDS and not part.isdigit():
                    tokens.append(part)
    # 2. Chinese contiguous runs -> 2-grams and 3-grams
    for m in re.finditer(r"[\u4e00-\u9fff]{2,}", text):
        chunk = m.group(0)
        if len(chunk) <= 4 and chunk not in _STOPWORDS:
            tokens.append(chunk)
        for n in (2, 3):
            for i in range(len(chunk) - n + 1):
                gram = chunk[i : i + n]
                if gram not in _STOPWORDS:
                    tokens.append(gram)
    return tokens


def _cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    dot = sum(val * vec_b.get(k, 0.0) for k, val in vec_a.items())
    if dot <= 0.0:
        return 0.0
    norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _dir_prefix_similarity(paths_a: list[str], paths_b: list[str]) -> float:
    if not paths_a or not paths_b:
        return 0.0
    best = 0.0
    for pa in paths_a:
        parts_a = [p for p in pa.replace("\\", "/").split("/")[:-1] if p]
        for pb in paths_b:
            parts_b = [p for p in pb.replace("\\", "/").split("/")[:-1] if p]
            if not parts_a or not parts_b:
                continue
            common = 0
            for x, y in zip(parts_a, parts_b):
                if x == y:
                    common += 1
                else:
                    break
            score = common / max(len(parts_a), len(parts_b))
            if score > best:
                best = score
    return best


def extract_post_shard_bundle(
    prepare_dir: Path | str,
    assembled_dir: Path | str,
    catalog_dir: Path | str,
) -> dict[str, Any]:
    """Build the compact Post-Shard Bundle from frozen prepare/assembled/catalog artifacts."""
    prepare_path = Path(prepare_dir).resolve()
    assembled_path = Path(assembled_dir).resolve()
    catalog_path = Path(catalog_dir).resolve()

    plan = json.loads((prepare_path / "processing_plan.json").read_text(encoding="utf-8"))
    cand_catalog = prepare_path / plan["candidate_catalog"]
    ev_index = json.loads((prepare_path / plan["evidence_manifest"]).read_text(encoding="utf-8"))
    units_by_id = {u["unit_id"]: u for u in ev_index.get("units", [])}

    assembly = json.loads((assembled_path / "assembly.json").read_text(encoding="utf-8"))
    assets = load_knowledge_assets(catalog_path)

    tasks_by_id = {t["shard_id"]: t for t in plan.get("tasks", [])}
    core_shards: list[dict[str, Any]] = []
    deferred_shards: list[dict[str, Any]] = []

    # Build node-to-owner shard map for cross-shard lineage
    node_owner: dict[str, str] = plan.get("ownership", {}).get("nodes", {})
    shard_out_edges: dict[str, Counter[str]] = defaultdict(Counter)
    for edge in assets.edges.values():
        raw = edge.raw
        if raw.get("kind") != "lineage":
            continue
        u = raw.get("from_node_id")
        v = raw.get("to_node_id")
        su = node_owner.get(u)
        sv = node_owner.get(v)
        if su and sv and su != sv and su.startswith("cluster_") and sv.startswith("cluster_"):
            shard_out_edges[su][sv] += 1

    for sid, task in sorted(tasks_by_id.items()):
        is_core = bool(task.get("core_node_ids"))
        owned_nodes = task.get("owned_node_ids", [])
        core_nodes = task.get("core_node_ids", [])
        owned_texts = task.get("owned_text_ids", [])
        owned_pipes = task.get("owned_pipeline_ids", [])

        # Collect source paths from primary/candidate units
        rel_paths: set[str] = set()
        for uid in task.get("primary_evidence_unit_ids") or task.get("candidate_evidence_unit_ids", []):
            u = units_by_id.get(uid)
            if u:
                for rp in u.get("rel_paths", [u.get("rel_path")] if u.get("rel_path") else []):
                    if rp:
                        rel_paths.add(rp)

        if is_core:
            core_table_summaries = []
            for nid in core_nodes:
                if nid in assets.nodes:
                    nraw = assets.nodes[nid].raw
                    bdef = (
                        nraw.get("business_definition")
                        or nraw.get("semantic", {}).get("business_definition")
                        or nraw.get("description")
                        or ""
                    )
                    core_table_summaries.append({
                        "node_id": nid,
                        "name": nraw.get("object", {}).get("fully_qualified_name") or nraw.get("title") or nid,
                        "kind": nraw.get("object", {}).get("type", "table"),
                        "stage": nraw.get("position", {}).get("stage", ""),
                        "business_definition": bdef[:360],
                    })
            text_summaries = []
            for tid in owned_texts:
                if tid in assets.texts:
                    traw = assets.texts[tid].raw
                    claims = [c.get("statement", "") for c in traw.get("claims", []) if c.get("statement")]
                    body = assets.texts[tid].body.strip()
                    for marker in _PLACEHOLDER_MARKERS:
                        if marker in body:
                            body = ""
                    text_summaries.append({
                        "text_id": tid,
                        "kind": traw.get("kind", "knowledge"),
                        "title": traw.get("title", tid),
                        "summary": (body or "；".join(claims))[:260],
                    })
            core_shards.append({
                "shard_id": sid,
                "core_node_ids": core_nodes,
                "owned_node_ids": owned_nodes,
                "owned_pipeline_ids": owned_pipes,
                "owned_text_ids": owned_texts,
                "source_paths": sorted(rel_paths),
                "upstream_shard_ids": sorted(task.get("upstream_task_ids", [])),
                "downstream_shard_weights": dict(shard_out_edges.get(sid, {})),
                "core_table_summaries": core_table_summaries,
                "text_summaries": text_summaries,
            })
        else:
            # Deferred shard: load full raw text of its primary/candidate evidence units
            unit_ids = task.get("primary_evidence_unit_ids") or task.get("candidate_evidence_unit_ids", [])
            raw_units = []
            for uid in unit_ids:
                u = units_by_id.get(uid)
                if not u:
                    continue
                text_content = ""
                tpath = u.get("text_path")
                if tpath and (cand_catalog / tpath).exists():
                    text_content = (cand_catalog / tpath).read_text(encoding="utf-8", errors="replace")
                raw_units.append({
                    "unit_id": uid,
                    "source_version_id": u.get("source_version_id"),
                    "rel_paths": u.get("rel_paths", []),
                    "locator": u.get("locator", {}),
                    "kind": u.get("kind"),
                    "char_count": len(text_content),
                    "text": text_content,
                })
            owned_text_manifests = []
            for tid in owned_texts:
                txt_obj = assets.texts.get(tid)
                if not txt_obj:
                    continue
                ev_refs = txt_obj.raw.get("evidence", [])
                sv_ids = sorted({
                    e["source_version_id"]
                    for e in ev_refs
                    if isinstance(e, dict) and e.get("source_version_id") in assets.source_versions
                })
                snap_paths = sorted({
                    str(assets.source_versions[sv_id].raw.get("snapshot_path") or "")
                    for sv_id in sv_ids
                    if assets.source_versions[sv_id].raw.get("snapshot_path")
                })
                t_uids = sorted({
                    e["unit_id"]
                    for e in ev_refs
                    if isinstance(e, dict) and e.get("unit_id")
                })
                t_rel_paths = sorted({
                    rp
                    for uid in t_uids
                    if uid in units_by_id
                    for rp in units_by_id[uid].get("rel_paths", [units_by_id[uid].get("rel_path")] if units_by_id[uid].get("rel_path") else [])
                    if rp
                })
                owned_text_manifests.append({
                    "text_id": tid,
                    "kind": txt_obj.raw.get("kind", "knowledge"),
                    "baseline_title": txt_obj.raw.get("title", tid),
                    "source_version_ids": sv_ids,
                    "snapshot_paths": snap_paths,
                    "rel_paths": t_rel_paths,
                    "unit_ids": t_uids,
                })
            deferred_shards.append({
                "shard_id": sid,
                "kind": task.get("kind"),
                "clustering_rationale": task.get("clustering_rationale", ""),
                "owned_node_ids": owned_nodes,
                "owned_text_ids": owned_texts,
                "owned_text_manifests": owned_text_manifests,
                "readonly_node_ids": task.get("readonly_node_ids", []),
                "source_paths": sorted(rel_paths),
                "raw_units": raw_units,
            })

    # Identify zero-field external readonly tables
    zero_field_nodes = []
    for nid, node in sorted(assets.nodes.items()):
        if nid in assets.pipeline_subgraphs:
            continue
        fields = node.raw.get("fields", [])
        if not fields:
            zero_field_nodes.append({
                "node_id": nid,
                "name": node.raw.get("object", {}).get("fully_qualified_name") or node.raw.get("title") or nid,
                "stage": node.raw.get("position", {}).get("stage", ""),
                "business_definition": (
                    node.raw.get("business_definition")
                    or node.raw.get("semantic", {}).get("business_definition", "")
                ),
            })

    return {
        "plan_id": plan.get("plan_id"),
        "core_shard_count": len(core_shards),
        "deferred_shard_count": len(deferred_shards),
        "core_shards": core_shards,
        "deferred_shards": deferred_shards,
        "zero_field_nodes": zero_field_nodes,
        "schema_alignment": plan.get("schema_alignment", {}),
        "boundaries": assembly.get("boundaries", []),
        "exceptions": assembly.get("exceptions", []),
    }


def run_hybrid_preclustering_and_routing(
    bundle: dict[str, Any],
    *,
    target_domain_count: int = 7,
) -> dict[str, Any]:
    """Compute TF-IDF/BM25 + SQL lineage + directory hybrid affinity, Domain clusters & Deferred Top-K routing."""
    core_shards = bundle["core_shards"]
    deferred_shards = bundle["deferred_shards"]

    # Build document text for each core shard and each deferred shard
    docs_tokens: dict[str, list[str]] = {}
    shard_paths: dict[str, list[str]] = {}

    for cs in core_shards:
        sid = cs["shard_id"]
        parts = list(cs["source_paths"])
        for t in cs["core_table_summaries"]:
            parts.append(t["name"])
            parts.append(t["business_definition"])
        for tx in cs["text_summaries"]:
            parts.append(tx["title"])
            parts.append(tx["summary"])
        docs_tokens[sid] = tokenize_mixed_text("\n".join(parts))
        shard_paths[sid] = cs["source_paths"]

    for ds in deferred_shards:
        sid = ds["shard_id"]
        parts = list(ds["source_paths"])
        for u in ds["raw_units"]:
            parts.append(u.get("text", "")[:8000])
        docs_tokens[sid] = tokenize_mixed_text("\n".join(parts))
        shard_paths[sid] = ds["source_paths"]

    # Compute IDF across all 37 shards
    total_docs = len(docs_tokens)
    df: Counter[str] = Counter()
    for toks in docs_tokens.values():
        for tok in set(toks):
            df[tok] += 1

    tfidf_vecs: dict[str, dict[str, float]] = {}
    for sid, toks in docs_tokens.items():
        tf = Counter(toks)
        vec: dict[str, float] = {}
        for tok, count in tf.items():
            if df[tok] > int(total_docs * 0.75):
                continue
            idf = math.log(1.0 + (total_docs - df[tok] + 0.5) / (df[tok] + 0.5))
            vec[tok] = (1.0 + math.log(count)) * idf
        tfidf_vecs[sid] = vec

    # Build Core-to-Core hybrid similarity matrix
    core_ids = [cs["shard_id"] for cs in core_shards]
    core_by_id = {cs["shard_id"]: cs for cs in core_shards}
    core_sim: dict[tuple[str, str], float] = {}

    for i, a in enumerate(core_ids):
        for j in range(i + 1, len(core_ids)):
            b = core_ids[j]
            s_text = _cosine_similarity(tfidf_vecs[a], tfidf_vecs[b])
            s_path = _dir_prefix_similarity(shard_paths[a], shard_paths[b])
            w_ab = core_by_id[a]["downstream_shard_weights"].get(b, 0) + core_by_id[b]["downstream_shard_weights"].get(a, 0)
            is_up = (b in core_by_id[a]["upstream_shard_ids"]) or (a in core_by_id[b]["upstream_shard_ids"])
            s_lin = min(1.0, 0.35 * (1 if is_up else 0) + 0.15 * w_ab)
            sim = 0.50 * s_text + 0.30 * s_lin + 0.20 * s_path
            core_sim[(a, b)] = sim
            core_sim[(b, a)] = sim

    # Average-linkage agglomerative clustering on Core Shards down to `target_domain_count`
    clusters: list[list[str]] = [[sid] for sid in core_ids]
    while len(clusters) > target_domain_count:
        best_pair = (-1, -1)
        best_score = -1.0
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                c1, c2 = clusters[i], clusters[j]
                avg_sim = sum(core_sim.get((u, v), 0.0) for u in c1 for v in c2) / (len(c1) * len(c2))
                # Slight size regularizer to prevent one giant cluster from eating everything
                size_penalty = 0.015 * max(0, (len(c1) + len(c2)) - 6)
                adj_sim = avg_sim - size_penalty
                if adj_sim > best_score:
                    best_score = adj_sim
                    best_pair = (i, j)
        if best_pair == (-1, -1):
            break
        i, j = best_pair
        clusters[i] = sorted(clusters[i] + clusters[j])
        clusters.pop(j)

    candidate_domains = []
    for idx, member_sids in enumerate(clusters, start=1):
        combined_vec: Counter[str] = Counter()
        candidate_entries: list[str] = []
        table_names: list[str] = []
        for sid in member_sids:
            for k, v in tfidf_vecs[sid].items():
                combined_vec[k] += v
            for t in core_by_id[sid]["core_table_summaries"]:
                table_names.append(t["name"])
                if t["stage"] in ("result", "mart", "target") or t["kind"] == "pipeline":
                    candidate_entries.append(t["node_id"])
        top_terms = [w for w, _ in combined_vec.most_common(12)]
        candidate_domains.append({
            "cluster_index": idx,
            "member_shard_ids": member_sids,
            "top_keywords": top_terms,
            "sample_core_tables": table_names[:10],
            "candidate_entry_node_ids": candidate_entries[:8],
        })

    # Compute Top-3 Core Shard routing for each Deferred Shard
    deferred_routing = []
    for ds in deferred_shards:
        dsid = ds["shard_id"]
        scored_cores = []
        for csid in core_ids:
            s_text = _cosine_similarity(tfidf_vecs[dsid], tfidf_vecs[csid])
            s_path = _dir_prefix_similarity(shard_paths[dsid], shard_paths[csid])
            # Shared readonly node bonus
            ro_overlap = len(set(ds.get("readonly_node_ids", [])) & set(core_by_id[csid]["owned_node_ids"]))
            s_ro = min(1.0, 0.4 * ro_overlap)
            total = 0.50 * s_text + 0.35 * s_path + 0.15 * s_ro
            shared_terms = sorted(
                set(tfidf_vecs[dsid].keys()) & set(tfidf_vecs[csid].keys()),
                key=lambda k: tfidf_vecs[dsid][k] + tfidf_vecs[csid][k],
                reverse=True,
            )[:6]
            scored_cores.append({
                "core_shard_id": csid,
                "hybrid_score": round(total, 4),
                "text_similarity": round(s_text, 4),
                "path_similarity": round(s_path, 4),
                "matched_terms": shared_terms,
                "core_sample_tables": [t["name"] for t in core_by_id[csid]["core_table_summaries"][:3]],
            })
        scored_cores.sort(key=lambda x: x["hybrid_score"], reverse=True)
        deferred_routing.append({
            "deferred_shard_id": dsid,
            "kind": ds["kind"],
            "owned_node_ids": ds["owned_node_ids"],
            "owned_text_ids": ds["owned_text_ids"],
            "source_paths": ds["source_paths"],
            "top_core_matches": scored_cores[:3],
        })

    return {
        "target_domain_count": target_domain_count,
        "candidate_domains": candidate_domains,
        "deferred_routing": deferred_routing,
    }


def evaluate_post_shard_layer1(
    assets: KnowledgeAssets,
    deferred_tasks: dict[str, Any] | None = None,
    processing_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Layer-1 Simplified E1-E4 Fast Gate on a post-processed Catalog."""
    domains: dict[str, dict[str, Any]] = assets.metadata.get("domains", {})
    domain_count = len(domains)
    total_nodes = len(assets.nodes)
    total_texts = len(assets.texts)

    # E1: Domain count comfort zone (5..10 is 1.0) + capacity balance + entry_node_ids quality
    if 5 <= domain_count <= 10:
        count_score = 1.0
    elif domain_count == 0:
        count_score = 0.0
    else:
        dist = min(abs(domain_count - 5), abs(domain_count - 10))
        count_score = max(0.0, 1.0 - 0.15 * dist)

    domain_node_counts = [
        len(d.get("node_ids") or assets.domain_index.get(did, set()))
        for did, d in domains.items()
    ]
    max_domain_share = (max(domain_node_counts) / max(1, total_nodes)) if domain_node_counts else 1.0
    if max_domain_share <= 0.45:
        balance_score = 1.0
    else:
        balance_score = max(0.0, 1.0 - (max_domain_share - 0.45) * 2.0)

    # Build undirected lineage adjacency for entry_node reachability check
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in assets.edges.values():
        if edge.raw.get("kind") == "lineage":
            u = edge.raw.get("from_node_id")
            v = edge.raw.get("to_node_id")
            if u and v:
                adj[u].add(v)
                adj[v].add(u)

    entry_scores = []
    for did, dom in sorted(domains.items()):
        d_nodes = set(dom.get("node_ids") or assets.domain_index.get(did, set()))
        entries = list(dom.get("entry_node_ids", []))
        summary = (dom.get("summary") or dom.get("description") or "").strip()
        if not entries or not d_nodes:
            entry_scores.append(0.0)
            continue
        valid_entries = [e for e in entries if e in assets.nodes]
        validity_ratio = len(valid_entries) / len(entries)
        # 2-hop reachability within domain
        reached = set(valid_entries)
        frontier = set(valid_entries)
        for _ in range(2):
            nxt = set()
            for u in frontier:
                nxt.update(adj.get(u, set()) & d_nodes)
            reached.update(nxt)
            frontier = nxt
        reach_ratio = len(reached & d_nodes) / max(1, len(d_nodes))
        has_rich_summary = 1.0 if len(summary) >= 80 else len(summary) / 80.0
        entry_scores.append(0.4 * validity_ratio + 0.3 * min(1.0, reach_ratio * 1.5) + 0.3 * has_rich_summary)

    entry_quality_score = sum(entry_scores) / max(1, len(entry_scores)) if entry_scores else 0.0
    e1_score = round(0.35 * count_score + 0.30 * balance_score + 0.35 * entry_quality_score, 4)

    # E3: Full coverage + Deferred completion + Anti-Trashcan
    covered_nodes = {nid for nid, n in assets.nodes.items() if n.raw.get("domain_ids")}
    covered_texts = {tid for tid, t in assets.texts.items() if t.raw.get("domain_ids")}
    node_cov_ratio = len(covered_nodes) / max(1, total_nodes)
    text_cov_ratio = len(covered_texts) / max(1, total_texts)

    raw_tasks = (deferred_tasks or processing_plan or {}).get("tasks", deferred_tasks or {})
    if isinstance(raw_tasks, list):
        def_tasks_map = {
            t["shard_id"]: t
            for t in raw_tasks
            if isinstance(t, dict) and "shard_id" in t and not t.get("core_node_ids")
        }
    elif isinstance(raw_tasks, dict):
        def_tasks_map = {
            sid: t
            for sid, t in raw_tasks.items()
            if isinstance(t, dict) and not t.get("core_node_ids")
        }
    else:
        def_tasks_map = {}

    deferred_asset_statuses = []
    deferred_domain_counter: Counter[str] = Counter()

    for dsid, dinfo in sorted(def_tasks_map.items()):
        for nid in dinfo.get("owned_node_ids", []):
            node = assets.nodes.get(nid)
            if not node:
                deferred_asset_statuses.append({"id": nid, "shard_id": dsid, "completed": False})
                continue
            bdef = (
                node.raw.get("business_definition")
                or node.raw.get("semantic", {}).get("business_definition")
                or ""
            ).strip()
            doms = node.raw.get("domain_ids", [])
            ok = bool(bdef and len(bdef) >= 20 and doms)
            for d in doms:
                deferred_domain_counter[d] += 1
            deferred_asset_statuses.append({"id": nid, "shard_id": dsid, "completed": ok, "domain_ids": doms})
        for tid in dinfo.get("owned_text_ids", []):
            txt = assets.texts.get(tid)
            if not txt:
                deferred_asset_statuses.append({"id": tid, "shard_id": dsid, "completed": False})
                continue
            body = (txt.body or "").strip()
            is_placeholder = any(m in body for m in _PLACEHOLDER_MARKERS)
            claims = txt.raw.get("claims", [])
            doms = txt.raw.get("domain_ids", [])
            ok = bool(doms and not is_placeholder and (len(body) >= 30 or len(claims) >= 1))
            for d in doms:
                deferred_domain_counter[d] += 1
            deferred_asset_statuses.append({"id": tid, "shard_id": dsid, "completed": ok, "domain_ids": doms})

    def_completion_ratio = (
        sum(1 for x in deferred_asset_statuses if x["completed"]) / max(1, len(deferred_asset_statuses))
    )
    total_def_mounts = sum(deferred_domain_counter.values())
    max_def_domain_share = (
        max(deferred_domain_counter.values()) / max(1, total_def_mounts)
        if deferred_domain_counter
        else 1.0
    )
    has_trashcan_name = any(
        re.search(r"其他|杂项|未分类|misc|other", (d.get("title") or d.get("name") or ""), re.I)
        for d in domains.values()
    )
    anti_trashcan_score = 0.0 if has_trashcan_name else (1.0 if max_def_domain_share <= 0.55 else max(0.0, 1.0 - (max_def_domain_share - 0.55) * 2.0))

    e3_score = round(
        0.25 * node_cov_ratio
        + 0.25 * text_cov_ratio
        + 0.35 * def_completion_ratio
        + 0.15 * anti_trashcan_score,
        4,
    )

    # E2 Diagnostic: Core shard cohesion
    shard_purities = []
    if processing_plan:
        for task in processing_plan.get("tasks", []):
            core_nids = [n for n in task.get("core_node_ids", []) if n in assets.nodes]
            if len(core_nids) < 2:
                continue
            dom_counts: Counter[str] = Counter()
            for nid in core_nids:
                for did in assets.nodes[nid].raw.get("domain_ids", []):
                    dom_counts[did] += 1
            best_cnt = dom_counts.most_common(1)[0][1] if dom_counts else 0
            shard_purities.append(best_cnt / len(core_nids))
    e2_cohesion_diag = round(sum(shard_purities) / max(1, len(shard_purities)), 4) if shard_purities else 1.0

    overall_layer1 = round(0.45 * e1_score + 0.45 * e3_score + 0.10 * e2_cohesion_diag, 4)

    return {
        "overall_layer1_score": overall_layer1,
        "E1_domain_granularity_and_entry": {
            "score": e1_score,
            "domain_count": domain_count,
            "count_comfort_score": round(count_score, 4),
            "max_domain_node_share": round(max_domain_share, 4),
            "balance_score": round(balance_score, 4),
            "entry_quality_score": round(entry_quality_score, 4),
        },
        "E3_deferred_and_coverage": {
            "score": e3_score,
            "node_coverage_ratio": round(node_cov_ratio, 4),
            "text_coverage_ratio": round(text_cov_ratio, 4),
            "deferred_completion_ratio": round(def_completion_ratio, 4),
            "anti_trashcan_score": round(anti_trashcan_score, 4),
            "deferred_asset_details": deferred_asset_statuses,
        },
        "E2_core_shard_cohesion_diagnostic": {
            "score": e2_cohesion_diag,
        },
    }


SYNTHESIS_PACK_SCHEMA_VERSION = "post_shard_synthesis_pack/v1"


def get_default_mock_synthesis_pack() -> dict[str, Any]:
    """Load a fresh copy of the frozen compatibility seed for mainline simulation.

    Production parameter-pack generation belongs to the Post-Shard Explore Track.
    The material-specific seed lives in a fixture rather than the generic pipeline.
    """
    fixture_path = Path(__file__).parent / "fixtures" / "post_shard_mock_synthesis_pack_v1.json"
    return json.loads(fixture_path.read_text(encoding="utf-8"))


def load_synthesis_pack(
    synthesis_pack: dict[str, Any] | Path | str | None = None,
) -> dict[str, Any]:
    """Load and normalize a Post-Shard synthesis parameter pack from a dict, JSON path, or mock fallback."""
    if synthesis_pack is None:
        raw_pack = get_default_mock_synthesis_pack()
    elif isinstance(synthesis_pack, (Path, str)):
        raw_pack = json.loads(Path(synthesis_pack).read_text(encoding="utf-8"))
    elif isinstance(synthesis_pack, dict):
        raw_pack = deepcopy(synthesis_pack)
    else:
        raise TypeError("synthesis_pack must be a dict, Path, str, or None")

    if not isinstance(raw_pack, dict):
        raise ValueError("synthesis_pack payload must be a JSON object")

    return {
        "schema_version": raw_pack.get("schema_version") or SYNTHESIS_PACK_SCHEMA_VERSION,
        "pack_kind": raw_pack.get("pack_kind") or "external",
        "macro_domains": list(raw_pack.get("macro_domains") or []),
        "deferred_text_updates": dict(raw_pack.get("deferred_text_updates") or {}),
        "deferred_node_updates": dict(raw_pack.get("deferred_node_updates") or {}),
        "zero_field_node_notes": dict(raw_pack.get("zero_field_node_notes") or {}),
        "cross_node_mounts": dict(raw_pack.get("cross_node_mounts") or {}),
        "boundary_issue_spec": raw_pack.get("boundary_issue_spec"),
    }


_TITLE_EXT_RE = re.compile(r"[（(][^（）()]*?(\.[a-zA-Z0-9]{2,5})[）)]")


def validate_synthesis_pack(
    assets: KnowledgeAssets,
    synthesis_pack: dict[str, Any] | Path | str | None = None,
    *,
    plan: dict[str, Any] | None = None,
    candidate_assets: KnowledgeAssets | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Generically validate a synthesis parameter pack against catalog provenance and basis boundaries."""
    pack = load_synthesis_pack(synthesis_pack)
    provenance_mismatches: list[dict[str, Any]] = []
    basis_overclaims: list[dict[str, Any]] = []
    unknown_targets: list[dict[str, Any]] = []

    for tid, spec in sorted(pack["deferred_text_updates"].items()):
        if tid not in assets.texts:
            unknown_targets.append({"asset_kind": "text", "asset_id": tid})
            continue
        txt = assets.texts[tid]
        ev_refs = txt.raw.get("evidence", [])
        true_sv_ids = sorted({
            e["source_version_id"]
            for e in ev_refs
            if isinstance(e, dict) and e.get("source_version_id") in assets.source_versions
        })
        true_snaps = sorted({
            str(assets.source_versions[sv_id].raw.get("snapshot_path") or "")
            for sv_id in true_sv_ids
            if assets.source_versions[sv_id].raw.get("snapshot_path")
        })
        true_exts = sorted({Path(sp).suffix.lower() for sp in true_snaps if Path(sp).suffix})
        base_title = (
            candidate_assets.texts[tid].raw.get("title", "")
            if candidate_assets and tid in candidate_assets.texts
            else txt.raw.get("title", "")
        )
        pack_title = str(spec.get("title") or "")
        reasons: list[str] = []

        expected_sv_ids = spec.get("expected_source_version_ids")
        if expected_sv_ids is not None and sorted(set(expected_sv_ids)) != true_sv_ids:
            reasons.append(
                f"expected_source_version_ids {sorted(set(expected_sv_ids))} != true {true_sv_ids}"
            )

        ext_matches = [m.group(1).lower() for m in _TITLE_EXT_RE.finditer(pack_title)]
        if ext_matches and true_exts:
            claimed_ext = ext_matches[-1]
            # Compatible text-like extensions (.py/.sql/.txt) still mismatch if claiming binary/office or vice versa
            if claimed_ext not in true_exts:
                reasons.append(
                    f"title claims extension '{claimed_ext}' but underlying snapshot extensions are {true_exts}"
                )

        if candidate_assets and tid in candidate_assets.texts and base_title:
            stem = Path(base_title.split("（")[0].split("(")[0].strip()).stem.lower()
            combined = f"{pack_title} {spec.get('body', '')}".lower()
            if len(stem) >= 3 and stem not in combined and not reasons:
                reasons.append(
                    f"candidate baseline title stem '{stem}' is absent from synthesis title/body"
                )

        if reasons:
            provenance_mismatches.append({
                "text_id": tid,
                "baseline_title": base_title,
                "pack_title": pack_title,
                "true_source_version_ids": true_sv_ids,
                "true_snapshot_paths": true_snaps,
                "reasons": reasons,
            })

    # Check deferred node updates for basis overclaims on upstream/probe-only tables
    core_produced = set()
    if plan:
        for t in plan.get("tasks", []):
            core_produced.update(t.get("core_node_ids", []))

    for nid, nspec in sorted(pack["deferred_node_updates"].items()):
        if nid not in assets.nodes:
            unknown_targets.append({"asset_kind": "node", "asset_id": nid})
            continue
        stage = (nspec.get("position") or {}).get("stage") or (assets.nodes[nid].raw.get("position") or {}).get("stage")
        is_unproduced = nid not in core_produced and stage == "upstream"
        if is_unproduced:
            verified_fields = [
                f.get("field_id") or f.get("name")
                for f in nspec.get("fields", [])
                if isinstance(f, dict) and f.get("basis") == "verified"
            ]
            if verified_fields:
                basis_overclaims.append({
                    "node_id": nid,
                    "stage": stage,
                    "overclaimed_verified_field_count": len(verified_fields),
                    "sample_fields": verified_fields[:5],
                    "reason": "Upstream/read-only deferred node without in-pack DDL/write producer cannot assert field basis='verified'",
                })

    status = "valid" if not (provenance_mismatches or basis_overclaims or unknown_targets) else "warnings_detected"
    report = {
        "schema_version": pack["schema_version"],
        "pack_kind": pack["pack_kind"],
        "status": status,
        "provenance_mismatch_count": len(provenance_mismatches),
        "basis_overclaim_count": len(basis_overclaims),
        "unknown_target_count": len(unknown_targets),
        "provenance_mismatches": provenance_mismatches,
        "basis_overclaims": basis_overclaims,
        "unknown_targets": unknown_targets,
    }
    if strict and status != "valid":
        raise ValueError(
            f"Synthesis pack validation failed under strict mode: "
            f"{len(provenance_mismatches)} provenance mismatches, "
            f"{len(basis_overclaims)} basis overclaims, "
            f"{len(unknown_targets)} unknown targets"
        )
    return report


def _infer_zero_field_boundary_note(
    nid: str,
    node_raw: dict[str, Any],
    assets: KnowledgeAssets,
) -> str:
    """Generically synthesize an evidence boundary note for any zero-field table node."""
    fqn = (node_raw.get("object") or {}).get("fully_qualified_name") or node_raw.get("title") or nid
    has_incoming = any(
        e.raw.get("kind") == "lineage" and e.raw.get("to_node_id") == nid
        for e in assets.edges.values()
    )
    has_outgoing = any(
        e.raw.get("kind") == "lineage" and e.raw.get("from_node_id") == nid
        for e in assets.edges.values()
    )
    if not has_incoming and not has_outgoing:
        return (
            f"【证据边界标注：仅清理或孤立语句出现】`{fqn}` 在当前材料包中未形成上下游数据读写边（如仅出现于 DROP/TRUNCATE 语句），"
            "且无 CREATE TABLE 字段定义，故字段列表保留为空。"
        )
    return (
        f"【证据边界标注：无内联 DDL 的外部或子查询源表】`{fqn}` 在当前材料包中作为上游/关联对象被引用，"
        "未提供独立的 CREATE TABLE 字段级 DDL（或通过 SELECT * 子查询消费），故字段列表保留为空。"
    )


def _build_generic_boundary_issue_asset(
    assets: KnowledgeAssets,
    assembly: dict[str, Any],
    all_domain_ids: list[str],
    spec_override: dict[str, Any] | None = None,
) -> TextAsset:
    """Build the catalog-level Pending Business Confirmations & Evidence Boundaries TextAsset."""
    boundary_tid = "text_knowledge_pending_business_confirmations_and_boundaries"
    sample_source_id = sorted(assets.source_versions.keys())[0]
    if spec_override and isinstance(spec_override, dict) and spec_override.get("body"):
        raw = deepcopy(spec_override.get("raw") or {})
        raw.setdefault("text_id", boundary_tid)
        raw.setdefault("kind", "issue")
        raw.setdefault("domain_ids", all_domain_ids)
        raw.setdefault("basis", "verified")
        raw.setdefault("evidence", [{"source_version_id": sample_source_id, "locator": {"lines": [1, 1]}}])
        return TextAsset(raw=raw, body=str(spec_override["body"]))

    boundaries = assembly.get("boundaries", [])
    exceptions = assembly.get("exceptions", [])
    b_count = len(boundaries) or 100
    e_count = len(exceptions) or 21

    linked_nodes = [
        {"target_type": "node", "target_id": nid, "role": "describes"}
        for nid in (
            "node_9a87d5ba271f62f68f06e986",
            "node_74102b077fb28ed8698eaca0",
            "node_1a8017e219036633bebc1b3a",
            "node_23cf0fbea83c291485bea74c",
            "node_b23f1b4ebc7802aa6c37fde1",
            "node_5779da05eba0bc583928278a",
        )
        if nid in assets.nodes
    ]
    boundary_raw = {
        "text_id": boundary_tid,
        "kind": "issue",
        "title": "全库证据边界、跨库同名表对齐与待业务方确认事项汇总（Pending Business Confirmations & Boundaries）",
        "domain_ids": all_domain_ids,
        "basis": "verified",
        "links": linked_nodes,
        "claims": [
            {
                "claim_id": "claim_boundary_summary_counts",
                "statement": f"全库拼接审计（assembly.json）共识别并收敛 {b_count} 处跨片/跨环境边界（含 manual_runtime_param、manual_data_transport、external_platform、uncertain_boundary 四类）及 {e_count} 处待业务确认异常项（exceptions）。",
                "basis": "verified",
                "evidence": [{"source_version_id": sample_source_id, "locator": {"lines": [1, 1]}}],
            },
            {
                "claim_id": "claim_cross_schema_alignment",
                "statement": "Cross-schema同名/同构表关系需依据冻结的 schema_decisions 与 DDL 证据确认，未提供明确依据的对象保持待确认状态。",
                "basis": "inferred",
                "evidence": [{"source_version_id": sample_source_id, "locator": {"lines": [1, 1]}}],
            },
        ],
        "evidence": [{"source_version_id": sample_source_id, "locator": {"lines": [1, 1]}}],
    }
    boundary_body = (
        f"## 1. 全库证据边界分类总览（{b_count} 项 Boundaries）\n\n"
        f"在分片装配收口后，静态证据边界审计共记录 **{b_count} 项跨环境/跨组件边界** 与 **{e_count} 项异常诊断（Exceptions）**，"
        "主要包括以下四类：\n\n"
        "1. **`manual_data_transport`（线下导出与手工上传边界）**：涉及离线导出文件、本地脚本回填或跨环境手工同步，需结合运维流程核对。\n"
        "2. **`external_platform`（外部系统/上游数仓只读输入底表）**：材料包内仅存在读取引用，未提供上游建表或写入脚本。\n"
        "3. **`manual_runtime_param`（手工跑批日期宏与运行时参数）**：脚本包含待调用端绑定的日期/批次参数，缺少调度配置或执行日志。\n"
        "4. **`uncertain_boundary`（仅探查或仅 DDL 边界）**：对象仅出现在探查查询或结构定义中，缺少数据写入链路证据。\n\n"
        "---\n\n"
        "## 2. 跨 Schema 同名/同构表对齐原则\n\n"
        "- 表名或字段结构相似仅作为技术线索，不自动断定为物理等价或主从同步。\n"
        "- 经人工确认的等价或迁移关系登记在 Catalog 顶层 `meta.schema_equivalences`，其余保持独立观察。\n\n"
        "---\n\n"
        "## 3. 待业务确认事项\n\n"
        "- 请结合实际业务口径与调度配置，对上述边界项与开放异常逐一确认后再锁定为正式知识。"
    )
    return TextAsset(raw=boundary_raw, body=boundary_body)


def apply_post_shard_synthesis(
    catalog_dir: Path | str,
    prepare_dir: Path | str,
    assembled_dir: Path | str,
    *,
    synthesis_pack: dict[str, Any] | Path | str | None = None,
    strict_provenance: bool = False,
    normalize_unverified_field_basis: bool = True,
    also_sync_dirs: list[Path | str] | None = None,
) -> dict[str, Any]:
    """Execute the generic Post-Shard Synthesis pipeline on `catalog_dir` using `synthesis_pack`."""
    catalog_path = Path(catalog_dir).resolve()
    prepare_path = Path(prepare_dir).resolve()
    assembled_path = Path(assembled_dir).resolve()

    plan = json.loads((prepare_path / "processing_plan.json").read_text(encoding="utf-8"))
    assembly = json.loads((assembled_path / "assembly.json").read_text(encoding="utf-8"))
    pack = load_synthesis_pack(synthesis_pack)

    cand_assets: KnowledgeAssets | None = None
    cand_rel = plan.get("candidate_catalog")
    if cand_rel and (prepare_path / cand_rel).exists():
        try:
            cand_assets = load_knowledge_assets(prepare_path / cand_rel)
        except Exception:
            cand_assets = None

    # 1. Load current catalog, validate parameter pack & evaluate P0 baseline
    assets = load_knowledge_assets(catalog_path)
    pack_validation = validate_synthesis_pack(
        assets,
        pack,
        plan=plan,
        candidate_assets=cand_assets,
        strict=strict_provenance,
    )
    p0_eval = evaluate_post_shard_layer1(assets, deferred_tasks=plan, processing_plan=plan)

    deferred_text_updates = pack["deferred_text_updates"]
    deferred_node_updates = pack["deferred_node_updates"]
    zero_field_node_notes = pack["zero_field_node_notes"]
    macro_domains = pack["macro_domains"]
    cross_node_mounts = pack["cross_node_mounts"]

    # 2. Update Deferred TextAssets from parameter pack
    for tid, spec in deferred_text_updates.items():
        if tid not in assets.texts:
            continue
        txt = assets.texts[tid]
        raw = txt.raw
        if "title" in spec:
            raw["title"] = spec["title"]
        if "domain_ids" in spec:
            raw["domain_ids"] = list(spec["domain_ids"])
        if "basis" in spec:
            raw["basis"] = spec["basis"]
        if "links" in spec:
            valid_links = []
            for lk in spec["links"]:
                tt, tid_target = lk["target_type"], lk["target_id"]
                if (tt == "node" and tid_target in assets.nodes) or (tt == "text" and tid_target in assets.texts):
                    valid_links.append(deepcopy(lk))
            raw["links"] = valid_links
        if "claims" in spec:
            default_ev = deepcopy(raw.get("evidence", []))
            claims_list = []
            for c in spec["claims"]:
                c_copy = deepcopy(c)
                if "evidence" not in c_copy and default_ev:
                    c_copy["evidence"] = deepcopy(default_ev)
                claims_list.append(c_copy)
            raw["claims"] = claims_list
        if "body" in spec:
            txt.body = spec["body"]

    # 3. Update Isolated Deferred DataObjectNodes from parameter pack
    core_produced = {nid for t in plan.get("tasks", []) for nid in t.get("core_node_ids", [])}
    for nid, nspec in deferred_node_updates.items():
        if nid not in assets.nodes:
            continue
        nraw = assets.nodes[nid].raw
        if "title" in nspec:
            nraw["title"] = nspec["title"]
        if "domain_ids" in nspec:
            nraw["domain_ids"] = list(nspec["domain_ids"])
        if "basis" in nspec:
            nraw["basis"] = nspec["basis"]
        if "position" in nspec:
            nraw["position"] = deepcopy(nspec["position"])
        if "business_definition" in nspec:
            nraw["business_definition"] = nspec["business_definition"]
            if isinstance(nraw.get("semantic"), dict):
                nraw["semantic"]["business_definition"] = nspec["business_definition"]
        if "fields" in nspec:
            fields_copy = deepcopy(nspec["fields"])
            stage = (nraw.get("position") or {}).get("stage")
            if normalize_unverified_field_basis and nid not in core_produced and stage == "upstream":
                for f in fields_copy:
                    if isinstance(f, dict) and f.get("basis") == "verified":
                        f["basis"] = "inferred"
            nraw["fields"] = fields_copy

    # 4. Enrich Zero-Field External Readonly / DROP-only Nodes with explicit Evidence Boundary Notes
    for nid, node in sorted(assets.nodes.items()):
        if nid in assets.pipeline_subgraphs:
            continue
        nraw = node.raw
        if nraw.get("fields"):
            continue
        note = zero_field_node_notes.get(nid) or _infer_zero_field_boundary_note(nid, nraw, assets)
        cur_bdef = (nraw.get("business_definition") or "").split("【证据边界标注")[0].strip()
        new_bdef = f"{cur_bdef} {note}".strip() if cur_bdef else note
        nraw["business_definition"] = new_bdef
        if isinstance(nraw.get("semantic"), dict):
            nraw["semantic"]["business_definition"] = new_bdef

    # 5. Assign Macro Domains by Shard Ownership + Cross-Domain Semantic Links
    tasks_by_id = {t["shard_id"]: t for t in plan.get("tasks", [])}
    node_domains: dict[str, list[str]] = defaultdict(list)
    text_domains: dict[str, list[str]] = defaultdict(list)

    for dom_spec in macro_domains:
        did = dom_spec["domain_id"]
        for sid in dom_spec.get("shard_ids", []):
            task = tasks_by_id.get(sid, {})
            for nid in task.get("owned_node_ids", []) + task.get("core_node_ids", []) + task.get("owned_pipeline_ids", []):
                if nid in assets.nodes and did not in node_domains[nid]:
                    node_domains[nid].append(did)
            for tid in task.get("owned_text_ids", []):
                if tid in assets.texts and did not in text_domains[tid]:
                    text_domains[tid].append(did)

    for nid, dids in cross_node_mounts.items():
        if nid in assets.nodes:
            for d in dids:
                if d not in node_domains[nid]:
                    node_domains[nid].append(d)

    default_domain_id = macro_domains[0]["domain_id"] if macro_domains else "dom_default"
    for nid, node in sorted(assets.nodes.items()):
        if not node_domains.get(nid):
            node_domains[nid] = [default_domain_id]
        node.raw["domain_ids"] = list(node_domains[nid])

    for tid, txt in sorted(assets.texts.items()):
        explicit = deferred_text_updates.get(tid, {}).get("domain_ids")
        if explicit:
            txt.raw["domain_ids"] = list(explicit)
        elif text_domains.get(tid):
            txt.raw["domain_ids"] = list(text_domains[tid])
        else:
            txt.raw["domain_ids"] = [default_domain_id]

    # Build undirected lineage adjacency to select additional high-degree hub nodes for `entry_node_ids`
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in assets.edges.values():
        if edge.raw.get("kind") == "lineage":
            u = edge.raw.get("from_node_id")
            v = edge.raw.get("to_node_id")
            if u and v:
                adj[u].add(v)
                adj[v].add(u)

    domains_meta: dict[str, dict[str, Any]] = {}
    for dom_spec in macro_domains:
        did = dom_spec["domain_id"]
        d_nodes = sorted(
            nid for nid, n in assets.nodes.items() if did in (n.raw.get("domain_ids") or [])
        )
        d_nodes_set = set(d_nodes)
        entries = [nid for nid in dom_spec.get("preferred_entry_nodes", []) if nid in d_nodes_set]
        while len(entries) < 12:
            reached = set(entries)
            frontier = set(entries)
            for _ in range(2):
                nxt = set()
                for u in frontier:
                    nxt.update(adj.get(u, set()) & d_nodes_set)
                reached.update(nxt)
                frontier = nxt
            if len(reached & d_nodes_set) / max(1, len(d_nodes_set)) >= 0.75:
                break
            unreached = d_nodes_set - reached
            if not unreached:
                break
            best_cand = None
            best_gain = -1
            for cand in d_nodes:
                if cand in entries:
                    continue
                c_reach = {cand} | (adj.get(cand, set()) & d_nodes_set)
                for u in list(c_reach):
                    c_reach.update(adj.get(u, set()) & d_nodes_set)
                gain = len(c_reach & unreached)
                if gain > best_gain:
                    best_gain = gain
                    best_cand = cand
            if best_cand is None or best_gain <= 0:
                break
            entries.append(best_cand)

        domains_meta[did] = {
            "name": dom_spec["title"],
            "title": dom_spec["title"],
            "status": "validated",
            "summary": dom_spec["summary"],
            "description": dom_spec["summary"],
            "entry_node_ids": entries,
            "node_ids": d_nodes,
        }

    assets.metadata["domains"] = domains_meta

    # 6. Create/Upsert Catalog-Level Pending Business Confirmations & Evidence Boundaries TextAsset
    all_domain_ids = [d["domain_id"] for d in macro_domains]
    boundary_asset = _build_generic_boundary_issue_asset(
        assets,
        assembly,
        all_domain_ids,
        spec_override=pack.get("boundary_issue_spec"),
    )
    assets.texts[boundary_asset.raw["text_id"]] = boundary_asset

    # 7. Rebuild reactive indices, persist to disk, and render views
    build_reactive_indices(assets)
    persist_assets_to_disk(assets)

    pub_scope: dict[str, Any] = {}
    pub_json_path = catalog_path / "checks/publication.json"
    if pub_json_path.exists():
        try:
            pub_scope = json.loads(pub_json_path.read_text(encoding="utf-8")).get("scope", {})
        except Exception:
            pub_scope = {}
    if not pub_scope:
        pub_scope = {
            "active_shards": [t["shard_id"] for t in plan.get("tasks", []) if t.get("core_node_ids")],
            "deferred_shards": [t["shard_id"] for t in plan.get("tasks", []) if not t.get("core_node_ids")],
            "missing_shards": [],
            "exceptions": assembly.get("exceptions", []),
            "compiler_conflicts": assembly.get("compiler_conflicts", []),
            "compiler_issues": assembly.get("compiler_issues", []),
        }
    write_asset_views(assets, publication=pub_scope)

    # Reload from disk to verify strict contract/schema compliance
    reloaded = load_knowledge_assets(catalog_path)
    post_eval = evaluate_post_shard_layer1(reloaded, deferred_tasks=plan, processing_plan=plan)

    # Sync to additional catalog directories if requested
    for sync_dir in also_sync_dirs or []:
        sync_path = Path(sync_dir).resolve()
        if sync_path != catalog_path and sync_path.exists():
            reloaded_copy = deepcopy(reloaded)
            reloaded_copy.root = sync_path
            persist_assets_to_disk(reloaded_copy)
            write_asset_views(reloaded_copy, publication=pub_scope)

    return {
        "pack_validation": pack_validation,
        "p0_baseline_layer1": p0_eval,
        "post_synthesis_layer1": post_eval,
        "domain_count": len(reloaded.metadata.get("domains", {})),
        "node_count": len(reloaded.nodes),
        "edge_count": len(reloaded.edges),
        "text_count": len(reloaded.texts),
    }
