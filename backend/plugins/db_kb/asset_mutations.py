"""Validated Catalog candidates, complete lock diffs and recoverable publication.

Only a fully written, cold-loaded candidate is published. Sources and native
code are immutable inputs: staging hard-links those files when supported, but
never shares a writable graph, text, manifest or generated page with the input.
"""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any
import uuid
import yaml

from .asset_loader import load_knowledge_assets, resolve_catalog_manifest
from .asset_model import KnowledgeAssets
from .processing_contracts import canonical_hash
from .reactive_graph import normalize_verification_record, persist_assets_to_disk


class StaleCatalogError(ValueError):
    """The candidate or confirmed proposal was based on another Catalog version."""


class LockedCatalogError(ValueError):
    def __init__(self, diffs: list[dict[str, Any]]):
        super().__init__("Catalog changes require confirmation of locked content")
        self.diffs = deepcopy(diffs)


_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _catalog_lock(root: Path) -> threading.RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(os.path.normcase(str(root)), threading.RLock())


@contextmanager
def _process_lock(root: Path):
    """Coordinate a second CLI/server process without stale owner/lock files."""
    root.parent.mkdir(parents=True, exist_ok=True)
    lock_path = root.parent / f".{root.name}.mutation.lock"
    with lock_path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StaleCatalogError("Another Catalog transaction is in progress") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    # Keep the empty coordination file. Unlinking a just-unlocked pathname can
    # split concurrent processes onto different inodes and defeat locking.


def asset_content_fingerprint(assets: KnowledgeAssets) -> str:
    """Identify authoritative content, excluding indexes, generated pages and paths."""
    return canonical_hash({
        "metadata": assets.metadata,
        "nodes": {key: item.raw for key, item in assets.nodes.items()},
        "edges": {key: item.raw for key, item in assets.edges.items()},
        "texts": {key: {"raw": item.raw, "body": item.body} for key, item in assets.texts.items()},
        "source_versions": {key: item.raw for key, item in assets.source_versions.items()},
        "occurrences": assets.occurrences,
        "pipeline_subgraphs": assets.pipeline_subgraphs,
    })


def clone_assets(assets: KnowledgeAssets) -> KnowledgeAssets:
    """Clone every mutable authoritative value; discard possibly stale indexes."""
    candidate = deepcopy(assets)
    candidate.domain_index = {}
    candidate.search_texts = {}
    candidate.rebuild_reactive_indices()
    return candidate


def validate_candidate_references(assets: KnowledgeAssets) -> None:
    """Check references that cold loading alone does not currently enforce."""
    domains = assets.metadata.get("domains", {})
    if not isinstance(domains, dict):
        raise ValueError("Catalog domains must be a mapping")
    for domain_id, domain in domains.items():
        if not isinstance(domain, dict):
            # Historical string-only domain names remain loadable/readable.
            continue
        for key, available in (("node_ids", assets.nodes), ("entry_node_ids", assets.nodes),
                               ("edge_ids", assets.edges), ("text_ids", assets.texts)):
            values = domain.get(key, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError(f"Domain {domain_id} {key} must be a list of IDs")
            if len(values) != len(set(values)) or set(values) - set(available):
                raise ValueError(f"Domain {domain_id} has invalid {key}")
        members = (set(domain["node_ids"]) if "node_ids" in domain else
                   {nid for nid, node in assets.nodes.items() if domain_id in node.raw.get("domain_ids", [])})
        if set(domain.get("entry_node_ids", [])) - members:
            raise ValueError(f"Domain {domain_id} entries must belong to its nodes")

    # Share the compiler's accepted local/qualified field and join-key forms.
    from .processing_compiler import _join_key, _mapping_key
    nodes = {key: item.raw for key, item in assets.nodes.items()}
    for edge in assets.edges.values():
        if edge.endpoints - set(nodes):
            raise ValueError(f"Unknown endpoints for {edge.edge_id}")
        for mapping in edge.raw.get("field_mappings") or []:
            _mapping_key(mapping, edge.raw, nodes)
        for key in edge.raw.get("join_keys") or []:
            _join_key(key, edge.endpoints, nodes)


def _children(values: list, name: str) -> dict[str, Any]:
    def identity(item, index):
        if not isinstance(item, dict):
            return str(index)
        if name == "fields":
            return str(item.get("field_id", index))
        if name == "claims":
            return str(item.get("claim_id", index))
        if name == "script_versions":
            return str(item.get("version_id", index))
        if name == "field_mappings":
            return f"{item.get('from_field', '')}->{item.get('to_field', '')}"
        return str(index)
    result = {}
    for index, item in enumerate(values):
        key = identity(item, index)
        # Duplicate mapping identities must not hide one locked list member.
        if key in result:
            key = f"{key}[{index}]"
        result[key] = item
    return result


def _bounded_preview(value: Any, depth: int = 0) -> Any:
    """UI context only: full fingerprints below bind the actual protected data."""
    if isinstance(value, str):
        return value if len(value) <= 160 else value[:160] + "… [preview]"
    if isinstance(value, (dict, list)) and depth >= 2:
        return {"kind": type(value).__name__, "count": len(value)}
    if isinstance(value, dict):
        preview = {str(key)[:80]: _bounded_preview(item, depth + 1)
                   for key, item in list(value.items())[:4]}
        if len(value) > 4:
            preview["_other_key_count"] = len(value) - 4
    elif isinstance(value, list):
        preview = {"count": len(value), "items": [_bounded_preview(item, depth + 1) for item in value[:2]]}
    else:
        return value
    encoded = json.dumps(preview, ensure_ascii=False)
    return preview if len(encoded) <= 600 else {"preview": encoded[:550], "partial": True}


def _lock_diffs(old: Any, new: Any, path: str) -> list[dict[str, Any]]:
    diffs = []
    if isinstance(old, dict):
        old_ver = normalize_verification_record(old.get("verification"))
        if old_ver and old_ver["locked"]:
            new_ver = normalize_verification_record(new.get("verification")) if isinstance(new, dict) else None
            before = {key: value for key, value in old.items() if key != "verification"}
            after = ({key: value for key, value in new.items() if key != "verification"}
                     if isinstance(new, dict) else None)
            action = ("delete_locked" if new is None else "unlock" if not new_ver or not new_ver["locked"]
                      else "modify_locked" if before != after else None)
            if action:
                changed = sorted(set(before) | set(after or {}))
                changed = [key for key in changed if before.get(key) != (after or {}).get(key)]
                diffs.append({"target_path": path, "action": action,
                              "existing_lock_note": _bounded_preview(old_ver.get("note", "")),
                              "changed_keys": changed,
                              "before": {"locked": True, "values": _bounded_preview(
                                  {key: before.get(key) for key in changed})},
                              "after": ({"locked": bool(new_ver and new_ver["locked"]),
                                         "values": _bounded_preview({key: after.get(key) for key in changed})}
                                        if after is not None else None),
                              "before_fingerprint": canonical_hash(before),
                              "after_fingerprint": canonical_hash(after)})
        for key, value in old.items():
            if key == "verification":
                continue
            incoming = new.get(key) if isinstance(new, dict) else None
            if isinstance(value, list):
                old_items, new_items = _children(value, key), _children(incoming or [], key)
                label = {"fields": "field", "claims": "claim", "script_versions": "version",
                         "field_mappings": "mapping"}.get(key, key)
                for item_id, item in old_items.items():
                    diffs.extend(_lock_diffs(item, new_items.get(item_id), f"{path}#{label}.{item_id}"))
            elif isinstance(value, dict):
                diffs.extend(_lock_diffs(value, incoming, f"{path}.{key}"))
    return diffs


def _validate_domain_index_update(baseline: KnowledgeAssets, candidate: KnowledgeAssets) -> None:
    """Admit the documented unlocked index operation, never a business edit."""
    if ({k: v for k, v in baseline.metadata.items() if k != 'domains'} !=
            {k: v for k, v in candidate.metadata.items() if k != 'domains'}
            or baseline.pipeline_subgraphs != candidate.pipeline_subgraphs):
        raise ValueError('Domain index updates cannot change Catalog identity or pipeline structure')
    for name in ('nodes', 'edges', 'texts'):
        old, new = getattr(baseline, name), getattr(candidate, name)
        if old.keys() != new.keys():
            raise ValueError('Domain index updates cannot add or delete first-class assets')
        for identity, item in old.items():
            other = new[identity]
            excluded = {'domain_ids'} if name in {'nodes', 'texts'} else set()
            if ({k: v for k, v in item.raw.items() if k not in excluded} !=
                    {k: v for k, v in other.raw.items() if k not in excluded}
                    or (name == 'texts' and item.body != other.body)):
                raise ValueError('Domain index updates cannot bypass locks on business content or mounts')


def collect_catalog_lock_diffs(baseline: KnowledgeAssets, candidate: KnowledgeAssets, *,
                               domain_index_update: bool = False) -> list[dict[str, Any]]:
    """Collect the full affected lock set, including deletions and nested versions."""
    if domain_index_update:
        _validate_domain_index_update(baseline, candidate)
        return []
    diffs = []
    for name in ("nodes", "edges", "texts"):
        old_items, new_items = getattr(baseline, name), getattr(candidate, name)
        for key, item in sorted(old_items.items()):
            newer = new_items.get(key)
            old_raw, new_raw = item.raw, newer.raw if newer else None
            if name == "texts":
                old_raw = {**old_raw, "body": item.body}
                new_raw = {**new_raw, "body": newer.body} if newer else None
            diffs.extend(_lock_diffs(old_raw, new_raw, key))
    for key, graph in sorted(baseline.pipeline_subgraphs.items()):
        newer = candidate.pipeline_subgraphs.get(key)
        diffs.extend(_lock_diffs(graph, newer, f"{key}#subgraph"))
    return diffs


def _guard_pipeline_structure(baseline: KnowledgeAssets, candidate: KnowledgeAssets) -> None:
    from .pipeline_graph import structural_fingerprint
    pipeline_nodes = {key for key, node in candidate.nodes.items()
                      if node.raw.get("object", {}).get("type") == "temp_pipeline"}
    if (pipeline_nodes != set(candidate.pipeline_subgraphs)
            or set(baseline.pipeline_subgraphs) != set(candidate.pipeline_subgraphs)):
        raise ValueError("Pipeline creation/deletion requires controlled structural migration")
    for key, graph in baseline.pipeline_subgraphs.items():
        if (key not in candidate.nodes or candidate.nodes[key].raw.get("object") != baseline.nodes[key].raw.get("object")
                or candidate.nodes[key].raw.get("fields")
                or structural_fingerprint(graph) != structural_fingerprint(candidate.pipeline_subgraphs[key])):
            raise ValueError("Pipeline structure is frozen; use controlled migration")
    pipelines = set(baseline.pipeline_subgraphs)
    for key in set(baseline.edges) | set(candidate.edges):
        old, new = baseline.edges.get(key), candidate.edges.get(key)
        protected = any(item and (item.endpoints & pipelines or item.raw.get("lineage_level") == "pipeline_boundary")
                        for item in (old, new))
        if not protected:
            continue
        keys = ("edge_id", "kind", "from_node_id", "to_node_id", "node_ids", "lineage_level",
                "boundary_refs", "transformation_id")
        if (not old or not new or any(old.raw.get(name) != new.raw.get(name) for name in keys)
                or new.raw.get("field_mappings") or new.raw.get("join_keys")):
            raise ValueError("Pipeline connections require controlled structural migration")


def _disk_signature(root: Path) -> str:
    """Read authoritative files, never the large processing workbench or reports."""
    paths = []
    for name in ("catalog.yaml", "kb.yaml"):
        if (root / name).is_file():
            paths.append(root / name)
    for name in ("graph", "texts", "scripts", "sources/snapshots"):
        folder = root / name
        if folder.exists():
            paths.extend(path for path in folder.rglob("*") if path.is_file())
    values = {}
    for path in sorted(paths):
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Authoritative file escapes Catalog: {path}")
        values[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return canonical_hash(values)


def _copy_inputs(root: Path, stage: Path) -> None:
    stage.mkdir()
    if not root.exists():
        return
    for source in sorted(root.rglob("*")):
        if not source.resolve().is_relative_to(root):
            raise ValueError(f"Catalog file escapes root: {source}")
        relative = source.relative_to(root)
        target = stage / relative
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative.parts[0] in {"sources", "scripts"}:
                try:
                    os.link(source, target)
                    continue
                except OSError:
                    pass
            shutil.copy2(source, target)


def _remove_owned(path: Path, parent: Path, prefix: str) -> None:
    resolved = path.resolve()
    if resolved.parent != parent or not resolved.name.startswith(prefix):
        raise ValueError("Transaction cleanup escaped its owned directory")
    if resolved.exists():
        shutil.rmtree(resolved)


def _replace_directory(source: Path, target: Path) -> None:
    """Small seam for publication failure tests; both paths are already validated."""
    source.replace(target)


def _journal_path(root: Path) -> Path:
    return root.parent / f".{root.name}.transaction.json"


def _write_journal(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _recover_transaction(root: Path) -> None:
    journal = _journal_path(root)
    if not journal.exists():
        return
    record = json.loads(journal.read_text(encoding="utf-8"))
    backup, stage = Path(record["backup"]).resolve(), Path(record["stage"]).resolve()
    if (record.get("root") != str(root) or backup.parent != root.parent
            or not backup.name.startswith(f".{root.name}.backup-")
            or stage.parent.parent != root.parent
            or not stage.parent.name.startswith(f".{root.name}.candidate-")):
        raise ValueError("Invalid Catalog transaction recovery paths")
    if not root.exists() and backup.exists():
        _replace_directory(backup, root)
    elif not root.exists() and record.get("had_original", True):
        raise StaleCatalogError("Interrupted publication lost its original backup; preserve candidate for recovery")
    elif root.exists() and backup.exists():
        # A complete candidate reached the active path. Never erase an unknown
        # active directory or the old backup if external changes intervened.
        actual = asset_content_fingerprint(load_knowledge_assets(root))
        if actual != record.get("candidate_fingerprint"):
            raise StaleCatalogError("Interrupted publication needs recovery; active Catalog changed")
        _remove_owned(backup, root.parent, f".{root.name}.backup-")
    _remove_owned(stage.parent, root.parent, f".{root.name}.candidate-")
    journal.unlink(missing_ok=True)


def recover_catalog_transaction(root: Path | str) -> None:
    """Recover a previously interrupted two-rename publication without guessing."""
    root = Path(root).resolve()
    with _catalog_lock(root), _process_lock(root):
        _recover_transaction(root)


def _publish(stage: Path, root: Path, fingerprint: str) -> None:
    backup = root.parent / f".{root.name}.backup-{uuid.uuid4().hex}"
    journal = _journal_path(root)
    record = {"root": str(root), "backup": str(backup), "stage": str(stage),
              "candidate_fingerprint": fingerprint, "had_original": root.exists()}
    _write_journal(journal, record)
    try:
        if root.exists():
            _replace_directory(root, backup)
        _replace_directory(stage, root)
    except BaseException as exc:
        if backup.exists() and root.exists():
            raise StaleCatalogError("Publication interrupted by an external active directory; recovery journal preserved") from exc
        if backup.exists():
            _replace_directory(backup, root)
        journal.unlink(missing_ok=True)
        raise
    # Failure to remove an old backup is recoverable housekeeping, not a failed
    # commit after the new authoritative directory has already been published.
    try:
        _remove_owned(backup, root.parent, f".{root.name}.backup-")
        journal.unlink(missing_ok=True)
    except OSError:
        pass


def _stage_append_sources(stage, baseline, candidate, files_root):
    """Install only additive source records and digest-verified immutable payloads."""
    versions, items = [], []
    payloads = {}
    for sid, previous in baseline.source_versions.items():
        if sid not in candidate.source_versions or candidate.source_versions[sid].raw != previous.raw:
            raise ValueError(f"Append changed an existing source version: {sid}")
    for sid, version in candidate.source_versions.items():
        if sid not in baseline.source_versions:
            versions.append(version.raw)
            payloads[version.raw["snapshot_path"]] = ("sources/processing/files", version.raw["sha256"])
        previous = baseline.occurrences.get(sid, [])
        current = candidate.occurrences.get(sid, [])
        if current[:len(previous)] != previous:
            raise ValueError(f"Append changed an existing source occurrence: {sid}")
        if added := current[len(previous):]:
            items.append({"source_version_id": sid, "occurrences": added})
    for tid, text in candidate.texts.items():
        old = baseline.texts.get(tid)
        existing = {v["version_id"]: v for v in old.raw.get("script_versions", [])} if old else {}
        for version in text.raw.get("script_versions", []):
            if version["version_id"] not in existing:
                payloads[version["code_path"]] = ("scripts", version["content_sha256"])
    for rel, (prefix, digest) in payloads.items():
        src = (files_root / rel).resolve()
        dst = (stage / rel).resolve()
        if Path(rel).is_absolute() or not src.is_relative_to(files_root.resolve() / prefix) or not dst.is_relative_to(stage / prefix):
            raise ValueError(f"Invalid appended source path: {rel}")
        data = src.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Append source hash mismatch: {rel}")
        if dst.exists():
            if hashlib.sha256(dst.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Append payload collision: {rel}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            with dst.open("xb") as stream:
                stream.write(data)
    if versions or items:
        snapshot = {"versions": versions, "items": items}
        folder = stage / "sources/snapshots"
        sequence = len(list(folder.glob("append-*.yaml")))
        path = folder / f"append-{sequence:012d}-{canonical_hash(snapshot)}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            yaml.safe_dump(snapshot, stream, allow_unicode=True, sort_keys=False)


def commit_candidate(
    baseline: KnowledgeAssets,
    candidate: KnowledgeAssets,
    expected_fingerprint: str | None = None,
    structural_migration: bool = False,
    confirmed_lock_diffs: list[dict[str, Any]] | None = None,
    domain_index_update: bool = False,
    append_files: Path | None = None,
    append_issues: list | None = None,
    append_scope: dict | None = None,
) -> KnowledgeAssets:
    """Validate and publish one complete candidate; return its cold-loaded state.

    The caller replaces shared workspace memory only after this returns. Lock
    confirmation is a trusted host action, never an LLM-exposed bypass flag.
    """
    root = baseline.root.resolve()
    if candidate.root.resolve() != root or (root / ".git").exists():
        raise ValueError("Candidate must use the same dedicated Catalog root")
    with _catalog_lock(root), _process_lock(root):
        _recover_transaction(root)
        before = asset_content_fingerprint(baseline)
        if expected_fingerprint is not None and expected_fingerprint != before:
            raise StaleCatalogError("Candidate baseline fingerprint changed")
        if resolve_catalog_manifest(root) is not None:
            disk = load_knowledge_assets(root)
            if asset_content_fingerprint(disk) != before:
                raise StaleCatalogError("Catalog changed on disk since loading")
        immutable_old = ({key: item.raw for key, item in baseline.source_versions.items()}, baseline.occurrences)
        immutable_new = ({key: item.raw for key, item in candidate.source_versions.items()}, candidate.occurrences)
        if append_files is None and immutable_old != immutable_new:
            raise ValueError("Source versions and occurrences are immutable transaction inputs")
        if not structural_migration:
            _guard_pipeline_structure(baseline, candidate)
        diffs = collect_catalog_lock_diffs(baseline, candidate, domain_index_update=domain_index_update)
        if diffs and confirmed_lock_diffs != diffs:
            raise LockedCatalogError(diffs)
        validate_candidate_references(candidate)
        signature = _disk_signature(root)
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{root.name}.candidate-", dir=root.parent) as temporary:
            stage = Path(temporary).resolve() / "catalog"
            _copy_inputs(root, stage)
            if append_files is not None:
                _stage_append_sources(stage, baseline, candidate, append_files)
            staged = clone_assets(candidate)
            staged.root = stage
            persist_assets_to_disk(staged, clean_retired=True)
            cold = load_knowledge_assets(stage)
            if append_files is not None and asset_content_fingerprint(cold) != asset_content_fingerprint(candidate):
                raise ValueError("Appended Catalog does not match reviewed content on cold load")
            validate_candidate_references(cold)
            from .asset_views import write_asset_views
            if append_files is None:
                write_asset_views(cold)
            else:
                publication_path = root / 'checks/publication.json'
                publication = (json.loads(publication_path.read_text(encoding='utf-8')).get('scope', {})
                               if publication_path.is_file() else {})
                if append_scope is not None:
                    publication['last_append'] = append_scope
                if append_issues:
                    from .logical_assets import unique_rows
                    publication['exceptions'] = unique_rows([*publication.get('exceptions', []), *append_issues])
                write_asset_views(cold, publication=publication)
            if _disk_signature(root) != signature:
                raise StaleCatalogError("Catalog changed while preparing its candidate")
            if asset_content_fingerprint(baseline) != before:
                raise StaleCatalogError("In-memory baseline changed while preparing its candidate")
            _publish(stage, root, asset_content_fingerprint(cold))
            cold.root = root
            return cold
