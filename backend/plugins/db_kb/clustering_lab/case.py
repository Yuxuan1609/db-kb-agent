"""Freeze existing Stage 2 facts without inventing clusters or processing tasks."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil

from ..asset_loader import load_knowledge_assets
from ..corpus_organizer import extract_sql_chinese_and_columns
from ..processing_contracts import catalog_fingerprint, compute_plan_id, stable_id
from .contracts import (VERSION, contained, file_hash, fingerprint, read_json,
                        seal_case, separate, validate_result, write_json)

FACT_KEYS = ("tables", "script_families", "table_lifecycle", "compressed_lineage_edges")


def _profile(kind, object_id, text, units):
    return {"profile_id": f"{kind}:{object_id}", "object_kind": kind, "object_id": object_id,
            "text": text, "evidence_unit_ids": sorted(set(units)),
            "method": "existing_metadata_and_deterministic_extraction_v1",
            "missing": not bool(text.strip())}


def _baseline(corpus, nodes, documents, families):
    by_path = defaultdict(set)
    for doc in documents:
        for path in doc["rel_paths"]:
            by_path[(path, doc["sheet_name"])].add(doc["document_id"])
    shards = {s["shard_id"]: s for s in corpus["subagent_shards"]}
    clusters, unmatched = [], []
    for old in corpus["table_clusters"]:
        cid = old["cluster_id"]
        if set(old["core_produced_tables"]) != set(shards[cid]["owned_node_ids"]):
            raise ValueError("Baseline cluster and shard membership disagree")
        matched = set()
        for doc in shards[cid].get("input_documents", []):
            key = (doc["rel_path"], doc.get("sheet_name") or None)
            found = by_path.get(key, set())
            matched.update(found)
            if not found:
                unmatched.append({"cluster_id": cid, "rel_path": key[0], "sheet_name": key[1]})
        clusters.append({"cluster_id": cid,
                         "member_ids": sorted(nodes[t] for t in old["core_produced_tables"]),
                         "family_ids": sorted(families[f] for f in old.get("script_families", [])),
                         "document_ids": sorted(matched),
                         "rationale": "Imported existing cluster membership; no reclustering."})
    return {"clusters": clusters, "domain_candidates": [], "decisions": []}, unmatched


def prepare_case(bundle_root, output, *, baseline_path=None):
    """Copy verified evidence and metadata into a new, content-addressed case.

    The old processing plan is used only to verify its frozen catalog. Its task
    boundaries are intentionally not imported into this experiment contract.
    """
    bundle_root = Path(bundle_root).resolve()
    baseline_path = Path(baseline_path or bundle_root / "corpus_plan.json").resolve()
    output = separate(output, bundle_root, baseline_path)
    if output.exists():
        raise FileExistsError(output)
    plan = read_json(bundle_root / "processing_plan.json")
    if plan.get("plan_id") != compute_plan_id(plan):
        raise ValueError("Frozen processing plan identity mismatch")
    catalog = contained(bundle_root, plan["candidate_catalog"])
    before = catalog_fingerprint(catalog)
    if before != plan["baseline_fingerprint"]:
        raise ValueError("Frozen catalog changed")
    index = read_json(contained(bundle_root, plan["evidence_manifest"]))
    if (index["source_fingerprint"] != plan["source_fingerprint"]
            or fingerprint(index["source_files"]) != index["source_fingerprint"]):
        raise ValueError("Source manifest mismatch")
    corpus = read_json(bundle_root / "corpus_plan.json")
    baseline = read_json(baseline_path)
    facts = {k: corpus[k] for k in FACT_KEYS}
    if fingerprint(facts) != fingerprint({k: baseline[k] for k in FACT_KEYS}):
        raise ValueError("Baseline and frozen corpus describe different SQL facts")
    assets = load_knowledge_assets(catalog)
    physical = {nid: n for nid, n in assets.nodes.items() if n.raw['object'].get('type') != 'temp_pipeline'}
    names = {n.raw["object"]["fully_qualified_name"]: nid for nid, n in physical.items()}
    if len(names) != len(physical):
        raise ValueError("Ambiguous table names in catalog")
    targets = sorted(names[name] for name in corpus["table_lifecycle"]["core_produced"])
    family_ids = {key: stable_id("family", key) for key in corpus["script_families"]}
    script_ids = {s["raw"]["text_id"]: family_ids[s["family_key"]] for s in index["script_texts"]}
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".clustering-case-", dir=output.parent) as temp:
        staging = Path(temp) / "case"
        staging.mkdir()
        units, source_records, bodies = [], [], {}
        for source in index["sources"]:
            src = contained(catalog, source["snapshot_path"])
            if file_hash(src) != source["sha256"]:
                raise ValueError("Source snapshot changed")
            relative = f"sources/{source['sha256']}{src.suffix}"
            dest = contained(staging, relative)
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, dest)
            source_records.append({**source, "snapshot_path": relative})
        for unit in index["units"]:
            src = contained(catalog, unit["text_path"])
            if file_hash(src) != unit["text_sha256"]:
                raise ValueError("Evidence text changed")
            body = src.read_text(encoding="utf-8")
            if len(body) != unit["char_count"]:
                raise ValueError("Evidence character count mismatch")
            relative = f"evidence/{unit['unit_id']}.txt"
            dest = contained(staging, relative)
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, dest)
            units.append({**unit, "text_path": relative})
            bodies[unit["unit_id"]] = body
        groups, family_units, node_units = defaultdict(list), defaultdict(list), defaultdict(list)
        proxies = {}
        for unit in units:
            uid = unit["unit_id"]
            if unit["kind"] == "document":
                groups[(unit["source_version_id"], unit["locator"].get("sheet_name") or None)].append(unit)
            else:
                terms, columns = extract_sql_chinese_and_columns(bodies[uid], Path(unit["rel_path"]), set(names))
                proxies[uid] = {"terms": terms, "columns": sorted(columns)}
                for tid in unit.get("text_ids", [unit.get("text_id")]):
                    if tid in script_ids:
                        family_units[script_ids[tid]].append(uid)
                for name in unit.get("target_tables", []):
                    if name in names:
                        node_units[names[name]].append(uid)
        documents, profiles = [], []
        for (source_id, sheet), parts in groups.items():
            did = stable_id("document", [source_id, sheet])
            paths = sorted({p for u in parts for p in u.get("rel_paths", [u["rel_path"]])})
            uids = [u["unit_id"] for u in parts]
            documents.append({"document_id": did, "source_version_id": source_id,
                              "sheet_name": sheet, "rel_paths": paths,
                              "evidence_unit_ids": uids, "char_count": sum(u["char_count"] for u in parts)})
            profiles.append(_profile("document", did, "\n".join(paths + ([sheet] if sheet else [])
                                                               + [bodies[u] for u in uids]), uids))
        families = []
        for key, raw in corpus["script_families"].items():
            fid = family_ids[key]
            uids = sorted(set(family_units[fid]))
            families.append({"family_id": fid, "family_key": key, "metadata": raw,
                             "evidence_unit_ids": uids})
            terms = sorted({t for uid in uids for t in proxies[uid]["terms"]})
            profiles.append(_profile("family", fid, "\n".join(raw["files"] + terms), uids))
        tables = []
        for name, nid in sorted(names.items()):
            raw = assets.nodes[nid].raw
            uids = sorted(set(node_units[nid]))
            metadata = {k: raw[k] for k in ("title", "business_definition", "fields", "basis", "evidence") if k in raw}
            tables.append({"node_id": nid, "table_name": name, "metadata": metadata,
                           "sql_facts": corpus["tables"].get(name, {}), "evidence_unit_ids": uids})
            # Keep names/fields and provenance available even when natural language is absent.
            terms = sorted({t for uid in uids for t in proxies[uid]["terms"]})
            text_parts = [name, raw.get("title", "")]
            definition = raw.get("business_definition")
            if definition:
                text_parts.append(definition if isinstance(definition, str) else str(definition))
            for field in raw.get("fields", []):
                text_parts.extend(str(field[k]) for k in ("field_id", "name", "comment", "description") if field.get(k))
            profile = _profile("table", nid, "\n".join(text_parts + terms), uids)
            profile["available_signals"] = {"identifier": True, "fields": bool(raw.get("fields")),
                                            "business_definition": bool(definition), "sql_proxy_terms": bool(terms)}
            profiles.append(profile)
        replay, unmatched = _baseline(baseline, names, documents, family_ids)
        case = seal_case({"schema_version": VERSION,
                          "provenance": {"frozen_plan_id": plan["plan_id"], "catalog_fingerprint": before,
                                         "source_fingerprint": index["source_fingerprint"],
                                         "sql_facts_fingerprint": fingerprint(facts),
                                         "baseline_fingerprint": fingerprint(baseline)},
                          "target_node_ids": targets, "tables": tables, "documents": documents,
                          "families": families, "evidence_units": units, "sources": source_records,
                          "source_files": index["source_files"], "sql_view": facts,
                          "business_profiles": profiles, "sql_proxy_features": proxies,
                          "extraction_diagnostics": index.get("diagnostics", []),
                          "sources_without_units": sorted({s["source_version_id"] for s in source_records}
                                                          - {u["source_version_id"] for u in units}),
                          "baseline": replay, "baseline_unmatched_documents": unmatched,
                          "notes": ["Parsed evidence coverage is not a guarantee of complete source parsing.",
                                    "Business profiles are deterministic proxies, not inferred domain truth."]})
        validate_result(replay, case)
        if catalog_fingerprint(catalog) != before:
            raise ValueError("Frozen catalog changed while preparing case")
        write_json(staging / "case.json", case)
        staging.rename(output)
    return case
