"""Loading optimizations preserve parsing isolation and lazy search behavior."""
from collections import OrderedDict
import os

import pytest

from plugins.db_kb import asset_loader


def test_explicit_catalog_library_hides_automatic_examples(asset_root, tmp_path, monkeypatch):
    from pathlib import Path
    import shutil
    import core.config_loader as config
    from plugins.db_kb.engine import KBWorkspace
    from plugins.db_kb.frontend_catalogs import list_frontend_catalogs
    other = tmp_path / "generated"
    shutil.copytree(asset_root, other)
    original = config.get_section
    monkeypatch.setattr(config, "get_section", lambda *keys, **kwargs:
        {"roots": [str(asset_root), str(other)]} if keys == ("catalog_library",) else original(*keys, **kwargs))
    workspace = KBWorkspace(asset_root)
    workspace.sync_from_disk()
    listing = list_frontend_catalogs(workspace)
    assert {Path(row["catalog_root"]) for row in listing["catalogs"]} == {asset_root, other}
    assert all(row["metadata_only"] for row in listing["catalogs"] if not row["active"])


def test_load_defers_legacy_search_serialization_and_keeps_body_search(asset_root, monkeypatch):
    dumps = []
    original = asset_loader._search_dump

    def record(raw, body=""):
        dumps.append((raw, body))
        return original(raw, body)

    monkeypatch.setattr(asset_loader, "_search_dump", record)
    assets = asset_loader.load_knowledge_assets(asset_root)
    assert dumps == []
    assert len(assets.search()["nodes"]) == 3
    assert dumps == []
    assert [row["text_id"] for row in assets.search("仅用于结构测试")["texts"]] == ["metric"]
    built = len(dumps)
    assert built == len(assets.nodes) + len(assets.edges) + len(assets.texts)
    assert assets.search("发运量")["texts"][0]["text_id"] == "metric"
    assert len(dumps) == built
    assets.texts["metric"].body = "替换后的正文"
    assets.search_texts.clear()
    assert assets.search("替换后的正文")["texts"][0]["text_id"] == "metric"


def test_yaml_parse_cache_is_content_based_and_returns_independent_records(tmp_path, monkeypatch):
    monkeypatch.setattr(asset_loader, "_YAML_CACHE_MIN_BYTES", 1)
    monkeypatch.setattr(asset_loader, "_YAML_PARSE_CACHE", OrderedDict())
    path = tmp_path / "graph.yaml"
    path.write_text("nodes: [{node_id: first}]\n", encoding="utf-8")
    stat = path.stat()
    parses = []
    original = asset_loader.yaml.load

    def record(*args, **kwargs):
        parses.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(asset_loader.yaml, "load", record)
    first = asset_loader._yaml(path)
    first["nodes"][0]["node_id"] = "caller-mutated"
    assert asset_loader._yaml(path)["nodes"][0]["node_id"] == "first"
    assert len(parses) == 1
    # Equal size and unchanged timestamps cannot hide a changed input.
    path.write_text("nodes: [{node_id: other}]\n", encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert asset_loader._yaml(path)["nodes"][0]["node_id"] == "other"
    assert len(parses) == 2


def test_cached_graph_parse_does_not_skip_catalog_reference_validation(asset_root, monkeypatch):
    monkeypatch.setattr(asset_loader, "_YAML_CACHE_MIN_BYTES", 1)
    monkeypatch.setattr(asset_loader, "_YAML_PARSE_CACHE", OrderedDict())
    asset_loader.load_knowledge_assets(asset_root)
    path = asset_root / "graph/nodes.yaml"
    text = path.read_text(encoding="utf-8")
    # Keep the edges YAML cached while removing one of its referenced nodes.
    path.write_text(text.replace("node_id: shipment", "node_id: vanished"), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown node reference"):
        asset_loader.load_knowledge_assets(asset_root)


def test_yaml_parse_cache_evicts_by_input_size(tmp_path, monkeypatch):
    monkeypatch.setattr(asset_loader, "_YAML_CACHE_MIN_BYTES", 1)
    monkeypatch.setattr(asset_loader, "_YAML_CACHE_MAX_BYTES", 30)
    monkeypatch.setattr(asset_loader, "_YAML_PARSE_CACHE", OrderedDict())
    for index in range(3):
        path = tmp_path / f"{index}.yaml"
        path.write_text(f"value: record-{index}\n", encoding="utf-8")
        asset_loader._yaml(path)
    assert len(asset_loader._YAML_PARSE_CACHE) == 1
    assert sum(row[0] for row in asset_loader._YAML_PARSE_CACHE.values()) <= 30


def test_workspace_discovery_and_id_switch_only_load_the_selected_catalog(asset_root, tmp_path, monkeypatch):
    import shutil
    import yaml

    from plugins.db_kb.engine import KBWorkspace

    inactive = tmp_path / "inactive"
    shutil.copytree(asset_root, inactive)
    manifest = yaml.safe_load((inactive / "kb.yaml").read_text(encoding="utf-8"))
    manifest.update(kb_id="other", catalog_id="other")
    (inactive / "kb.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    workspace = KBWorkspace(kb_root=asset_root)
    workspace.sync_from_disk()
    workspace.register_catalog_root(inactive)
    loads = []
    original = asset_loader.load_knowledge_assets

    def record(path):
        loads.append(path)
        return original(path)

    monkeypatch.setattr(asset_loader, "load_knowledge_assets", record)
    listing = workspace.list_catalogs()
    row = next(item for item in listing["catalogs"] if item["catalog_id"] == "other")
    assert row["metadata_only"] and "node_count" not in row
    assert loads == []
    assert workspace.switch_catalog(catalog_id="other")["catalog_id"] == "other"
    assert loads == [inactive.resolve()]
    # A valid manifest is only a discovery result; loading still rejects a
    # selected bundle whose assets are invalid.
    (inactive / "graph/nodes.yaml").write_text("nodes: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown node reference"):
        workspace.sync_from_disk()


def test_duplicate_catalog_ids_keep_active_priority_and_explicit_root_switch(asset_root, tmp_path):
    import shutil

    from plugins.db_kb.engine import KBWorkspace

    other = tmp_path / "same-id-copy"
    shutil.copytree(asset_root, other)
    workspace = KBWorkspace(kb_root=asset_root)
    workspace.sync_from_disk()
    workspace.register_catalog_root(other)
    rows = [row for row in workspace.list_catalogs()["catalogs"] if row["catalog_id"] == "fixture"]
    assert {row["catalog_root"] for row in rows} == {str(asset_root.resolve()), str(other.resolve())}
    # Logical-ID lookup keeps the active/known-root priority used previously.
    assert workspace.switch_catalog(catalog_id="fixture")["catalog_root"] == str(asset_root.resolve())
    assert workspace.switch_catalog(catalog_root=other)["catalog_root"] == str(other.resolve())
    assert workspace.switch_catalog(catalog_id="fixture")["catalog_root"] == str(other.resolve())
