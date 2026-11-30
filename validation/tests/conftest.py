"""Root pytest configuration for db-kb-agent."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture
def asset_root(tmp_path):
    root = tmp_path / "asset-kb"
    _dump(root / "kb.yaml", {
        "kb_id": "fixture",
        "format_version": "0.2",
        "domains": {
            "dispatch": {"name": "发运"},
            "warehouse": {"name": "仓库"},
        },
    })
    nodes = [{
        "node_id": node_id,
        "object": {"type": "table", "environment": "fixture", "schema": "ops", "name": node_id},
        "domain_ids": ["dispatch", "warehouse"] if node_id == "shipment" else ["dispatch"],
        "fields": [{"field_id": "id", "name": "id", "data_type": "text"}],
        "evidence": [{"source_version_id": "src-v1", "locator": {"lines": [1, 2]}}],
        "extensions": {"example": {"future_metric": 7}},
    } for node_id in ("shipment", "calendar", "daily_dispatch")]
    _dump(root / "graph/nodes.yaml", {"nodes": nodes})
    _dump(root / "graph/edges.yaml", {"edges": [
        {"edge_id": "lineage-shipment", "kind": "lineage", "from_node_id": "shipment",
         "to_node_id": "daily_dispatch", "transformation_id": "rebuild",
         "evidence": [{"source_version_id": "src-v1", "locator": {"lines": [3, 4]}}]},
        {"edge_id": "lineage-calendar", "kind": "lineage", "from_node_id": "calendar",
         "to_node_id": "daily_dispatch", "transformation_id": "rebuild"},
    ]})
    _dump(root / "sources/packages.yaml", {"packages": [{"package_id": "fixture-package"}]})
    _dump(root / "sources/snapshots/s1.yaml", {
        "snapshot_id": "s1", "package_id": "fixture-package",
        "versions": [
            {"source_version_id": "src-v1", "sha256": "a" * 64, "availability": "original"},
            {"source_version_id": "src-v2", "sha256": "b" * 64, "availability": "unavailable",
             "supersedes": "src-v1"},
        ],
        "items": [{"source_item_id": "item-1", "source_version_id": "src-v1",
                   "occurrences": [{"path": "a.sql"}, {"path": "copies/a.sql"}]}],
    })
    text = """---
text_id: metric
kind: metric
title: 发运量
domain_ids: [dispatch]
links:
  - {target_type: node, target_id: daily_dispatch, role: describes}
claims:
  - claim_id: c1
    basis: direct
    text: 发运量按日统计
    evidence:
      - {source_version_id: src-v1, locator: {lines: [5, 6]}}
extensions:
  example:
    usage: {count: 2, window: fixture, source: synthetic}
---
# 发运量

仅用于结构测试。
"""
    (root / "texts").mkdir(parents=True, exist_ok=True)
    (root / "texts/metric.md").write_text(text, encoding="utf-8")
    return root
