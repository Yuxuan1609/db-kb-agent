"""Manifest-only Catalog choices for the frontend's global context selector."""
from pathlib import Path

import yaml

from .asset_loader import resolve_catalog_manifest
from .asset_projection import asset_fingerprint


def candidate_roots(repo_root, active_root, known_roots):
    """Match workspace discovery locations without opening asset bodies."""
    candidates = [active_root, *sorted(known_roots)]
    from core.config_loader import get_paths, get_section
    # A configured library replaces automatic discovery. Explicitly registered
    # and active roots remain usable; fixtures in a different repository scope
    # do not inherit this installation's library choices.
    library = (get_section("catalog_library", default={}) or {}) if (
        repo_root.resolve() == Path(__file__).resolve().parents[2]) else {}
    if "roots" in library:
        for value in library["roots"]:
            path = Path(value).expanduser()
            candidates.append(path if path.is_absolute() else repo_root / path)
        return list(dict.fromkeys(path.resolve() for path in candidates))
    candidates.append(repo_root / "docs/examples/material_driven_kb_v2/kb")
    for directory, include_self, include_kb in (
        (repo_root / "docs/examples/material_driven_kb_v2/catalogs", True, True),
        (repo_root / "docs/examples", False, True),
        (repo_root / "data/catalogs", True, False),
        (get_paths()["data_dir"] / "catalogs", True, False),
    ):
        if not directory.is_dir():
            continue
        for sub in sorted(directory.iterdir()):
            if sub.is_dir():
                if include_self:
                    candidates.append(sub)
                if include_kb and (sub / "kb").is_dir():
                    candidates.append(sub / "kb")
    return list(dict.fromkeys(path.resolve() for path in candidates))


def list_frontend_catalogs(workspace, *, repo_root=None):
    repo_root = Path(repo_root or Path(__file__).resolve().parents[2])
    # Copy only selector metadata while holding the lock; parsing other Catalogs
    # must never block query readers or initialize their assets/indices.
    with workspace._lock:
        active_root = workspace.catalog_root.resolve()
        known_roots = tuple(workspace._known_catalog_roots)
        assets = workspace.assets
        metadata = ({key: assets.metadata.get(key) for key in
                     ("catalog_id", "kb_id", "title", "description", "format_version")}
                    if assets is not None else None)
        fingerprint = asset_fingerprint(assets) if assets is not None else None
        counts = ({"node_count": len(assets.nodes), "edge_count": len(assets.edges),
                   "text_count": len(assets.texts), "source_version_count": len(assets.source_versions)}
                  if assets is not None else {})
    catalogs = []
    for root in candidate_roots(repo_root, active_root, known_roots):
        active = root == active_root and metadata is not None
        if active:
            manifest = metadata
        else:
            manifest_path = resolve_catalog_manifest(root)
            if manifest_path is None:
                continue
            try:
                manifest = yaml.load(manifest_path.read_text(encoding="utf-8"),
                                     Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
        if not isinstance(manifest, dict):
            continue
        catalog_id = manifest.get("catalog_id") or manifest.get("kb_id")
        if not isinstance(catalog_id, str) or not catalog_id or manifest.get("format_version") != "0.2":
            continue
        if manifest.get("catalog_id") and manifest.get("kb_id") and manifest["catalog_id"] != manifest["kb_id"]:
            continue
        catalogs.append({
            "catalog_id": catalog_id, "kb_id": catalog_id,
            "title": str(manifest.get("title") or catalog_id),
            "description": str(manifest.get("description") or ""),
            "catalog_root": str(root), "format_version": "0.2", "active": active,
            "metadata_only": not active, **(counts if active else {}),
        })
    return {
        "active_catalog_id": (metadata.get("catalog_id") or metadata.get("kb_id")) if metadata else None,
        "active_catalog_root": str(active_root), "catalog_fingerprint": fingerprint,
        "discovery_mode": "manifest_only", "catalogs": catalogs,
    }
