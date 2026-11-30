"""Opt-in read-only validation of a local catalog; private data is never a fixture.

Run: python tests/verify_topology_catalog.py PATH --report REPORT.json
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from core.web_api import create_app
from plugins.db_kb.engine import KBWorkspace
from test_db_kb_topology_layout import assert_invariants


def verify(root: Path) -> dict:
    root = root.resolve()

    def fingerprints():
        return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(root.rglob("*")) if p.is_file()}

    original_files = fingerprints()
    start = perf_counter()
    workspace = KBWorkspace(kb_root=root)
    workspace.sync_from_disk()
    assets = workspace.assets
    if assets is None:
        raise ValueError("The selected directory does not contain a v0.2 asset catalog")
    original_raw = deepcopy((assets.nodes, assets.edges, assets.metadata))
    report = {
        "catalog_id": assets.metadata["kb_id"], "load_seconds": perf_counter() - start,
        "nodes": len(assets.nodes), "edges": len(assets.edges),
        "texts": len(assets.texts), "source_versions": len(assets.source_versions),
        "file_count": len(original_files),
        "fingerprint": hashlib.sha256(json.dumps(original_files, sort_keys=True).encode()).hexdigest(),
        "scopes": [],
    }
    with patch("plugins.db_kb.get_kb_workspace", return_value=workspace), \
            TestClient(create_app()) as client:
        for domain in [None, *sorted(assets.metadata.get("domains", {}))]:
            start = perf_counter()
            topo = assets.topology(domain=domain)
            duration = perf_counter() - start
            assert_invariants(topo)
            assert assets.topology(domain=domain) == topo
            response = client.get("/api/plugins/db_kb/assets/topology", params={"domain": domain} if domain else {})
            assert response.status_code == 200
            assert response.json() == topo
            assert workspace.get_asset_topology(domain=domain) == topo
            report["scopes"].append({
                "domain": domain, "nodes": len(topo["nodes"]), "edges": len(topo["edges"]),
                "layer_sizes": [len(layer["node_ids"]) for layer in topo["layers"]],
                "layout_sources": dict(Counter(n["layout"]["layout_source"] for n in topo["nodes"])),
                "cycle_nodes": sum(n["layout"]["in_cycle"] for n in topo["nodes"]),
                "topology_seconds": duration,
            })
    assert (assets.nodes, assets.edges, assets.metadata) == original_raw
    assert fingerprints() == original_files
    report.update(invariants_passed=True, routes_match_tools=True, deterministic=True, assets_unchanged=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = verify(args.catalog)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=True))
