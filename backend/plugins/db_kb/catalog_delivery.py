"""Package a Catalog's immutable dependency closure without its workbench.

The full input remains untouched. The manifest is an external audit artifact,
so it can enumerate/hash every package file without a self-checksum cycle.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid
from urllib.parse import unquote, urlsplit

import yaml

from .asset_loader import load_knowledge_assets
from .asset_mutations import asset_content_fingerprint, validate_candidate_references
from .processing_contracts import canonical_hash


_METADATA_SUFFIXES = {".yaml", ".yml", ".json"}
_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_PATH_KEY = re.compile(r"(?:^path$|_(?:path|paths|ref|refs)$)")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inventory(root: Path) -> dict[str, dict]:
    files = {}
    for path in sorted(root.rglob("*")):
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Catalog input escapes its root: {path}")
        if path.is_dir() and (path.is_symlink() or getattr(path, "is_junction", lambda: False)()):
            raise ValueError("Catalog packaging requires real directories, not directory symlinks/junctions")
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            stat = path.stat()
            files[relative] = {"path": relative, "bytes": stat.st_size, "sha256": _sha256(path),
                               "mtime_ns": stat.st_mtime_ns}
    return files


def _allowlist_reason(relative: str) -> str | None:
    path = Path(relative)
    if relative in {"catalog.yaml", "kb.yaml", "INDEX.md"}:
        return "Catalog manifest or generated root navigation"
    if path.parts[0] in {"graph", "texts", "scripts", "views", "checks"}:
        return "Authoritative assets, native code or generated delivery pages"
    if path.parts[0] == "sources" and path.suffix.casefold() in _METADATA_SUFFIXES:
        if len(path.parts) == 2 or (len(path.parts) > 2 and path.parts[1] == "snapshots"):
            return "Source identity, occurrence and snapshot metadata"
    return None


def _metadata_references(value, prefix="", seen=None):
    seen = set() if seen is None else seen
    if isinstance(value, (dict, list)):
        if id(value) in seen:
            return
        seen.add(id(value))
    if isinstance(value, dict):
        for key, item in value.items():
            location = f"{prefix}.{key}" if prefix else str(key)
            if _PATH_KEY.search(str(key)):
                values = item if isinstance(item, list) else [item]
                for ref in values:
                    if isinstance(ref, str) and ref.strip():
                        yield location, ref
            yield from _metadata_references(item, location, seen)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _metadata_references(item, f"{prefix}[{index}]", seen)


def _read_references(path: Path):
    suffix = path.suffix.casefold()
    if suffix not in _METADATA_SUFFIXES | {".md"}:
        return [], None
    try:
        text = path.read_text(encoding="utf-8-sig")
        if suffix == ".json":
            value = json.loads(text)
        elif suffix in {".yaml", ".yml"}:
            value = yaml.safe_load(text)
        else:
            front = _FRONTMATTER.match(text)
            value = yaml.safe_load(front.group(1)) if front else None
        references = list(_metadata_references(value))
        if suffix == ".md":
            # Code examples are not navigation links or file dependencies.
            body = re.sub(r"(?ms)^```.*?^```[^\n]*", "", text)
            body = re.sub(r"`[^`\r\n]+`", "", body)
            references.extend(("markdown_link", match.group(1).strip()) for match in _MARKDOWN_LINK.finditer(body))
        return references, None
    except (UnicodeError, ValueError, yaml.YAMLError) as exc:
        # Native source files may deliberately contain malformed JSON/YAML.
        # They are preserved byte-for-byte, not repaired or interpreted as code.
        return [], {"path": str(path.name), "reason": type(exc).__name__}


def _reference_paths(root: Path, owner: Path, reference: str) -> tuple[list[Path], str]:
    value = reference.strip()
    if value.startswith("<") and ">" in value:
        value = value[1:value.index(">")]
    elif ' "' in value:
        value = value.split(' "', 1)[0]
    value = unquote(value.split("#", 1)[0])
    if not value:
        return [], "anchor_only"
    value = value.replace("\\", "/")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value) or value.startswith("mailto:"):
        return [], "external_uri"
    reference_path = Path(value)
    candidates = ([reference_path] if reference_path.is_absolute() else [root / value, owner.parent / value])
    resolved, outside = {}, False
    for candidate in candidates:
        # abspath normalizes dot segments while preserving a file symlink's
        # lexical location, which must also exist in the independent package.
        lexical = Path(os.path.abspath(candidate))
        if not lexical.is_relative_to(root) or not lexical.resolve().is_relative_to(root):
            outside = True
            continue
        if lexical.exists():
            resolved[lexical.as_posix()] = lexical
    return list(resolved.values()), ("internal_absolute" if reference_path.is_absolute() and resolved else
                                     "internal" if resolved else "external_path" if outside else "not_a_local_file")


def _dependency_closure(root: Path, inventory: dict):
    reasons = defaultdict(set)
    queue = deque()
    references, unparsed = [], []

    def include(path, reason):
        paths = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in paths:
            if not item.is_file():
                continue
            relative = item.relative_to(root).as_posix()
            if relative not in inventory:
                raise ValueError(f"Referenced file was not in the frozen input inventory: {relative}")
            if not reasons[relative]:
                queue.append(relative)
            reasons[relative].add(reason)

    for relative in inventory:
        reason = _allowlist_reason(relative)
        if reason:
            include(root / relative, reason)
    while queue:
        relative = queue.popleft()
        owner = root / relative
        links, warning = _read_references(owner)
        if warning:
            unparsed.append({**warning, "path": relative})
        for location, value in links:
            paths, kind = _reference_paths(root, owner, value)
            resolved = []
            for path in paths:
                include(path, f"Reference from {relative}:{location}")
                resolved.append(path.relative_to(root).as_posix())
            if resolved or kind not in {"anchor_only", "not_a_local_file"}:
                references.append({"owner": relative, "location": location, "value": value,
                                   "resolution": kind, "included_paths": resolved})
    return reasons, references, unparsed


def _verified_artifacts(root: Path, assets, inventory: dict):
    snapshots, script_versions, unavailable = [], [], []
    snapshot_paths = set()

    def check(value, expected, label):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} requires a nonempty local file path")
        path = Path(os.path.abspath(root / value))
        if not path.is_relative_to(root) or not path.resolve().is_relative_to(root):
            raise ValueError(f"{label} file escapes Catalog")
        relative = path.relative_to(root).as_posix()
        if relative not in inventory:
            raise ValueError(f"{label} snapshot/code file is missing: {relative}")
        if not isinstance(expected, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", expected):
            raise ValueError(f"{label} requires its declared SHA-256")
        if inventory[relative]["sha256"] != expected.casefold():
            raise ValueError(f"{label} SHA-256 mismatch: {relative}")
        return relative

    for sid, version in sorted(assets.source_versions.items()):
        raw = version.raw
        snapshot = raw.get("snapshot_path")
        if snapshot:
            if raw.get("availability") == "unavailable" and not (root / snapshot).is_file():
                unavailable.append({"source_version_id": sid, "availability": "unavailable", "snapshot_path": snapshot})
                continue
            relative = check(snapshot, raw.get("sha256"), f"SourceVersion {sid}")
            if raw.get("byte_count") is not None and raw["byte_count"] != inventory[relative]["bytes"]:
                raise ValueError(f"SourceVersion byte_count mismatch: {sid}")
            snapshots.append({"source_version_id": sid, **{key: inventory[relative][key] for key in ("path", "bytes", "sha256")}})
            snapshot_paths.add(relative)
        else:
            if raw.get("availability") == "snapshot":
                raise ValueError(f"SourceVersion {sid} declares snapshot availability without a snapshot_path")
            unavailable.append({"source_version_id": sid, "availability": raw.get("availability", "unknown"),
                                "reason": "No local snapshot is declared; original availability metadata is preserved"})
    for tid, text in sorted(assets.texts.items()):
        if text.raw.get("kind") != "script":
            continue
        for version in text.raw.get("script_versions", []):
            relative = check(version.get("code_path"), version.get("content_sha256"), f"ScriptVersion {version.get('version_id')}")
            script_versions.append({"text_id": tid, "version_id": version["version_id"],
                                    **{key: inventory[relative][key] for key in ("path", "bytes", "sha256")}})
    return snapshots, script_versions, unavailable, snapshot_paths


def _category(relative: str, snapshot_paths: set[str]) -> str:
    first = Path(relative).parts[0]
    if relative in snapshot_paths:
        return "source_snapshots"
    if first == "scripts":
        return "native_code"
    if first in {"graph", "texts"} or relative in {"catalog.yaml", "kb.yaml"}:
        return "authoritative_knowledge"
    if first in {"views", "checks"} or relative == "INDEX.md":
        return "derived_reading"
    if first == "sources" and (_allowlist_reason(relative) is not None):
        return "source_metadata"
    return "other_reference_dependencies"


def _excluded_reason(relative: str) -> str:
    if relative == "sources/processing/index.json":
        return "Regenerable processing/AST workbench index; no retained file references it"
    if relative.startswith("sources/processing/units/"):
        return "Regenerable parsed reading units; no retained file references them"
    if relative == "compilation_report.json":
        return "Detailed historical compilation audit; retained in the complete input"
    if relative.startswith("sources/processing/"):
        return "Unreferenced processing workbench artifact; complete input is preserved"
    return "Outside the runtime/delivery allowlist and retained reference closure; complete input is preserved"


def _write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def _publish(stage: Path, output: Path, manifest: dict, manifest_file: Path | None) -> None:
    temporary = (manifest_file.with_name(f".{manifest_file.name}.{uuid.uuid4().hex}.tmp")
                 if manifest_file else None)
    try:
        if temporary:
            _write_manifest(temporary, manifest)
        if output.exists() or (manifest_file and manifest_file.exists()):
            raise ValueError("Delivery output or manifest appeared during staging; refusing to replace it")
        stage.rename(output)
        if temporary:
            temporary.rename(manifest_file)
    except BaseException as exc:
        if output.exists() and not stage.exists():
            # This output did not exist before our publication. Restore only
            # our new directory; never move or remove the complete input.
            if stage.parent.parent != output.parent or not stage.parent.name.startswith(f".{output.name}.delivery-"):
                raise ValueError("Delivery rollback escaped its owned staging directory") from exc
            try:
                output.rename(stage)
            except OSError as recovery_error:
                raise RuntimeError(f"Published delivery preserved at {output}; audit manifest pending at {temporary}") from recovery_error
        if temporary:
            temporary.unlink(missing_ok=True)
        raise


def delivery_file_fingerprint(root: Path) -> str:
    return canonical_hash({path: item["sha256"] for path, item in _inventory(root).items()})


def package_catalog_delivery(source_root: Path | str, output_root: Path | str, *, manifest_path: Path | str | None = None,
                             expected_file_fingerprint: str | None = None) -> dict:
    """Publish a new standalone dependency-closed directory, preserving all input bytes."""
    source, output = Path(source_root).resolve(), Path(output_root).resolve()
    manifest_file = Path(manifest_path).resolve() if manifest_path is not None else None
    if not source.is_dir() or (source / ".git").exists():
        raise ValueError("Input must be a dedicated existing Catalog directory")
    if output == source or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("Delivery output must be outside and separate from the input Catalog")
    if output.exists():
        raise ValueError("Delivery output already exists; publication never replaces it")
    if manifest_file and (manifest_file.is_relative_to(source) or manifest_file.is_relative_to(output)):
        raise ValueError("The exhaustive manifest must be an external audit artifact, outside both Catalogs")
    if manifest_file and manifest_file.exists():
        raise ValueError("Delivery manifest already exists; choose a new audit path")
    assets = load_knowledge_assets(source)
    validate_candidate_references(assets)
    content_fp = asset_content_fingerprint(assets)
    inventory = _inventory(source)
    if expected_file_fingerprint is not None and expected_file_fingerprint != canonical_hash({k: v["sha256"] for k, v in inventory.items()}):
        raise ValueError("Publication files changed since review")
    snapshots, scripts, unavailable, snapshot_paths = _verified_artifacts(source, assets, inventory)
    included, references, unparsed = _dependency_closure(source, inventory)
    required = snapshot_paths | {row["path"] for row in scripts}
    if required - set(included):
        raise ValueError("Artifact dependency closure did not retain all source snapshots/native script versions")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{output.name}.delivery-", dir=output.parent) as temporary:
        stage = Path(temporary).resolve() / "catalog"
        stage.mkdir()
        for relative in sorted(included):
            target = stage / relative
            if not target.resolve().is_relative_to(stage):
                raise ValueError("Delivery file escaped its staging root")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / relative, target)
        delivered = load_knowledge_assets(stage)
        validate_candidate_references(delivered)
        if asset_content_fingerprint(delivered) != content_fp:
            raise ValueError("Packaged Catalog authoritative content fingerprint changed")
        output_files = _inventory(stage)
        if set(output_files) != set(included) or any(output_files[path]["sha256"] != inventory[path]["sha256"] for path in included):
            raise ValueError("Packaged dependency bytes differ from the full candidate")
        verified = _verified_artifacts(stage, delivered, output_files)
        if verified[:3] != (snapshots, scripts, unavailable):
            raise ValueError("Source snapshot/script verification differs after packaging")
        current_state = {path.relative_to(source).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
                         for path in source.rglob("*") if path.is_file()}
        if current_state != {key: (row["bytes"], row["mtime_ns"]) for key, row in inventory.items()}:
            raise ValueError("Complete input changed while assembling its delivery")
        file_rows, categories = [], defaultdict(lambda: {"files": 0, "bytes": 0})
        for relative in sorted(output_files):
            row = output_files[relative]
            category = _category(relative, snapshot_paths)
            file_rows.append({**{key: row[key] for key in ("path", "bytes", "sha256")}, "category": category,
                              "retention_reasons": sorted(included[relative])})
            categories[category]["files"] += 1
            categories[category]["bytes"] += row["bytes"]
        excluded = [{**{key: row[key] for key in ("path", "bytes", "sha256")}, "reason": _excluded_reason(relative)}
                    for relative, row in sorted(inventory.items()) if relative not in included]
        package_bytes = sum(row["bytes"] for row in file_rows)
        source_bytes = sum(row["bytes"] for row in inventory.values())
        category_bytes = lambda name: categories.get(name, {}).get("bytes", 0)
        manifest = {"schema_version": "catalog-delivery/1", "status": "packaged",
                    "created_at": datetime.now(timezone.utc).isoformat(), "input_catalog": str(source), "output_catalog": str(output),
                    "input_content_fingerprint": content_fp, "output_content_fingerprint": content_fp,
                    "input_file_manifest_fingerprint": canonical_hash({key: row["sha256"] for key, row in inventory.items()}),
                    "output_file_manifest_fingerprint": canonical_hash({row["path"]: row["sha256"] for row in file_rows}),
                    "files": file_rows, "excluded_files": excluded, "references": references,
                    "opaque_structured_files": unparsed,
                    "source_snapshot_checks": snapshots, "script_version_checks": scripts,
                    "external_or_unavailable_sources": unavailable,
                    "categories": dict(categories), "summary": {"input_files": len(inventory), "input_bytes": source_bytes,
                        "package_files": len(file_rows), "complete_package_bytes": package_bytes,
                        "excluded_files": len(excluded), "excluded_bytes": sum(row["bytes"] for row in excluded),
                        "authoritative_knowledge_bytes": category_bytes("authoritative_knowledge"),
                        "derived_reading_bytes": category_bytes("derived_reading"),
                        "net_knowledge_bytes": category_bytes("authoritative_knowledge") + category_bytes("derived_reading"),
                        "net_generated_document_bytes": package_bytes - category_bytes("source_snapshots") - category_bytes("native_code"),
                        "source_snapshot_bytes": category_bytes("source_snapshots"), "native_code_bytes": category_bytes("native_code"),
                        "source_metadata_bytes": category_bytes("source_metadata"),
                        "other_reference_bytes": category_bytes("other_reference_dependencies")},
                    "invariants": {"input_untouched": True, "cold_load_passed": True, "all_retained_file_hashes_match": True,
                                   "authoritative_content_unchanged": True, "availability_unchanged": True},
                    "accounting_note": "Excluded workbench/audit bytes remain in the complete input. This is packaging separation, not a claim that authoritative evidence/documents were reduced. net_generated_document_bytes conservatively includes source metadata and other reference dependencies, excluding only verified source snapshots and native code.",
                    "manifest_location": "External audit artifact; every package file is enumerated without a self-checksum omission"}
        _publish(stage, output, manifest, manifest_file)
    return manifest
