"""Allocate document identities before the planner assigns text owners."""
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import PurePosixPath

from .material_sources import material_format
from .processing_contracts import canonical_hash, stable_id
from .processing_evidence import _contained_file


def validate_inherited_material_roles(index_path, assets, metadata_only):
    """Reject a primary TextAsset whose registered originals are all being reclassified."""
    if not assets.texts:
        return
    references = set(metadata_only.items())
    originals = defaultdict(set)
    if index_path.is_file():
        old = json.loads(index_path.read_text(encoding="utf-8"))
        versions = {s["source_version_id"]: s["sha256"] for s in old["sources"]}
        for path, doc in old.get("document_manifest", {}).get("paths", {}).items():
            originals[doc["text_id"]].update((path, versions[sid]) for sid in doc["versions"])
        document_ids = set(originals)
        snapshots = {s["source_version_id"]: s["snapshot_path"] for s in old["sources"]}
        legacy_python = {}
        # Pre-document bundles assigned text identities directly to extracted units.
        for unit in old["units"]:
            paths = unit.get("rel_paths", [unit["rel_path"]])
            if unit["kind"] == "sql_statement" and any(
                tid in assets.texts for tid in unit.get("text_ids", [unit.get("text_id")])
            ):
                # A legacy script may contain a backup version or an unredacted
                # Python TXT. Inheriting the old script would expose it again.
                if all(PurePosixPath(p).suffix.lower() == ".bak" for p in paths):
                    raise ValueError(f"Inherited backup script requires explicit migration or a fresh candidate: {paths}")
                sid = unit["source_version_id"]
                if PurePosixPath(unit["rel_path"]).suffix.lower() == ".txt":
                    if sid not in legacy_python:
                        legacy_python[sid] = material_format(_contained_file(index_path.parents[2], snapshots[sid])) == ".py"
                    if legacy_python[sid]:
                        raise ValueError(f"Inherited Python source was a raw SQL script; migrate or prepare a fresh candidate: {paths}")
            for tid in unit.get("text_ids", [unit.get("text_id")]):
                if tid not in document_ids:
                    digest = versions[unit["source_version_id"]]
                    originals[tid].update((path, digest) for path in unit.get("rel_paths", [unit["rel_path"]]))
    for path, digest in references:
        # A document-level catalog may have retained its text files but not its
        # processing index. Confirm BOTH the generated path identity and version.
        tid = stable_id("text", stable_id("doc", path))
        if tid not in originals and tid in assets.texts and any(
            ref.get("source_version_id") == "src_" + digest[:24] for ref in assets.texts[tid].raw.get("evidence", [])
        ):
            originals[tid].add((path, digest))
    conflicts = [f"{tid} ({', '.join(sorted(path for path, _ in sources))})"
                 for tid, sources in sorted(originals.items()) if tid in assets.texts and sources and sources <= references]
    if conflicts:
        raise ValueError("Metadata-only sources still own inherited primary TextAssets; explicitly migrate their identities "
                         "or prepare a fresh candidate: " + ", ".join(conflicts))


def bind_document_assets(index, bindings):
    """Bindings are material-scoped exact paths, never fuzzy basename matches."""
    versions = defaultdict(set)
    for unit in index["units"]:
        if unit["kind"] == "document":
            for path in unit["rel_paths"]:
                versions[path].add(unit["source_version_id"])
    if not isinstance(bindings, dict) or bindings.keys() - versions.keys():
        raise ValueError("Document bindings must name exact registered document paths")
    documents, titles = {}, {}
    candidates = defaultdict(list)
    for path, source_ids in sorted(versions.items()):
        original = PurePosixPath(path)
        if path in bindings:
            binding = bindings[path]
            if not isinstance(binding, dict) or set(binding) != {"doc_ref", "title"} or not all(
                isinstance(v, str) and v.strip() for v in binding.values()
            ):
                raise ValueError(f"Expected doc_ref and title for {path}")
            doc_ref, title = binding["doc_ref"], binding["title"]
        else:
            doc_ref, title = stable_id("doc", path), original.stem
        if titles.setdefault(doc_ref, title) != title:
            raise ValueError(f"Inconsistent canonical title for {doc_ref}")
        candidates[original.name.casefold()].append(path)
        documents[path] = {
            "original_filename": original.name, "doc_ref": doc_ref, "title": title,
            "text_id": stable_id("text", doc_ref),
            "versions": {sid: f"{title}__{doc_ref}__{sid}{original.suffix}" for sid in sorted(source_ids)},
        }
    fragments = {entry["raw"]["text_id"]: entry for entry in index["text_assets"]}
    grouped = {}
    for unit in index["units"]:
        if unit["kind"] != "document":
            continue
        fragment = fragments[unit["text_id"]]
        ids = set()
        for path in unit["rel_paths"]:
            doc = documents[path]
            tid = doc["text_id"]
            ids.add(tid)
            if tid not in grouped:
                entry = deepcopy(fragment)
                entry["raw"].update(text_id=tid, title=doc["title"], evidence=[], links=[])
                grouped[tid] = entry
            raw = grouped[tid]["raw"]
            for key in ("evidence", "links"):
                for item in fragment["raw"][key]:
                    if item not in raw[key]:
                        raw[key].append(item)
        unit["text_ids"] = sorted(ids)
        unit["text_id"] = unit["text_ids"][0]
    index["text_assets"] = [grouped[tid] for tid in sorted(grouped)]
    index["document_manifest"] = {
        "schema_version": "documents/1", "bindings_fingerprint": canonical_hash(bindings),
        "paths": documents, "homonyms": {key: paths for key, paths in candidates.items() if len(paths) > 1},
    }
