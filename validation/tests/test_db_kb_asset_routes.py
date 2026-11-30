from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.web_api import create_app
from plugins.db_kb.engine import KBWorkspace


@pytest.fixture
def asset_workspace(asset_root, monkeypatch):
    workspace = KBWorkspace(kb_root=asset_root)
    workspace.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: workspace)
    return workspace


@pytest.fixture
def asset_client(asset_workspace):
    return TestClient(create_app())


def test_asset_routes_and_workspace_share_projection(asset_client, asset_workspace):
    response = asset_client.get("/api/plugins/db_kb/assets/nodes/shipment")
    assert response.status_code == 200
    assert response.json()["node"]["node_id"] == "shipment"
    assert asset_workspace.get_asset_node("shipment") == response.json()

    overview = asset_client.get("/api/plugins/db_kb/assets/overview").json()
    assert overview["node_count"] == 3
    assert asset_workspace.get_asset_overview() == overview

    domain = asset_client.get("/api/plugins/db_kb/assets/domains/warehouse").json()
    assert domain["nodes"][0]["node_id"] == "shipment"
    assert asset_workspace.get_asset_domain("warehouse") == domain

    text = asset_client.get("/api/plugins/db_kb/assets/texts/metric").json()
    assert text["body"].startswith("# 发运量")
    assert asset_workspace.get_asset_text("metric") == text

    impacts = asset_client.get(
        "/api/plugins/db_kb/assets/sources/src-v2/impacts"
    ).json()
    assert impacts["automatic_review_update"] is False
    assert asset_workspace.get_asset_source_impacts("src-v2") == impacts

    topo = asset_client.get("/api/plugins/db_kb/assets/topology").json()
    assert len(topo["layers"]) == 2
    assert topo["layers"][0]["node_ids"] == ["calendar", "shipment"]
    assert topo["layers"][1]["node_ids"] == ["daily_dispatch"]
    assert asset_workspace.get_asset_topology() == topo

    wh_topo = asset_client.get(
        "/api/plugins/db_kb/assets/topology", params={"domain": "warehouse"}
    ).json()
    assert [n["node_id"] for n in wh_topo["nodes"]] == ["shipment"]
    assert asset_workspace.get_asset_topology(domain="warehouse") == wh_topo


def test_topology_contract_with_scc_and_optional_layout_metadata(asset_client, asset_workspace):
    from plugins.db_kb.asset_model import ObjectRelationEdge

    asset_workspace.assets.edges["cycle-back"] = ObjectRelationEdge({
        "edge_id": "cycle-back", "kind": "lineage",
        "from_node_id": "daily_dispatch", "to_node_id": "shipment",
    })
    topo = asset_client.get("/api/plugins/db_kb/assets/topology").json()
    assert set(topo) == {
        "catalog_id", "kb_id", "title", "description", "format_version", "domain",
        "domains", "layers", "nodes", "edges", "texts", "sources",
    }
    assert topo == asset_workspace.get_asset_topology()
    for node in topo["nodes"]:
        layout = node["layout"]
        assert set(layout) == {
            "layer_index", "layout_source", "layout_source_label", "layout_reason",
            "in_degree", "out_degree", "in_cycle", "component_rank", "group_id",
            "group_kind", "anchor_group_id",
        }
        assert isinstance(layout["component_rank"], int)
        assert isinstance(layout["group_id"], str)
        assert layout["anchor_group_id"] is None
        assert node["blocks"]["meta"]["layout"] == layout
        assert node["blocks"]["meta"]["position"] == node["position"]
    by_id = {n["node_id"]: n for n in topo["nodes"]}
    assert by_id["shipment"]["layout"]["layout_source"] == "supernode_scc"
    assert by_id["calendar"]["layout"]["layout_source"] == "graph_sort"
    assert by_id["shipment"]["raw"]["fields"]
    assert topo["texts"] and topo["sources"]
    scoped = asset_client.get("/api/plugins/db_kb/assets/topology", params={"domain": "warehouse"}).json()
    assert scoped == asset_workspace.get_asset_topology(domain="warehouse")
    assert scoped["nodes"][0]["layout"]["layout_source"] == "fallback_unknown"


def test_asset_search_route_and_workspace(asset_client, asset_workspace):
    response = asset_client.get(
        "/api/plugins/db_kb/assets/search", params={"q": "发运量"}
    )
    assert response.status_code == 200
    assert [t["text_id"] for t in response.json()["texts"]] == ["metric"]
    assert asset_workspace.search_assets("发运量") == response.json()

    wh = asset_client.get(
        "/api/plugins/db_kb/assets/search", params={"domain": "warehouse"}
    ).json()
    assert [n["node_id"] for n in wh["nodes"]] == ["shipment"]
    assert wh["edges"] == []
    assert wh["texts"] == []

    edges = asset_client.get(
        "/api/plugins/db_kb/assets/search", params={"kind": "edge"}
    ).json()
    assert {e["edge_id"] for e in edges["edges"]} == {
        "lineage-shipment",
        "lineage-calendar",
    }
    assert edges["nodes"] == []
    assert edges["texts"] == []


def test_asset_status_counts_expose_v02_and_zero_legacy_fields(asset_workspace):
    status = asset_workspace.status_summary()

    assert status["status"] == "ready"
    assert status["asset_format"] == "0.2"
    assert status["domain_count"] == 2
    assert status["node_count"] == 3
    assert status["edge_count"] == 2
    assert status["text_count"] == 1
    assert status["source_version_count"] == 2
    assert "cluster_count" not in status
    assert "open_questions" not in status


def test_prompt_hook_uses_v02_summary(asset_workspace):
    from plugins.db_kb import _prompt_hook

    prompt = _prompt_hook()

    assert "资产格式: 0.2" in prompt
    assert "节点: 3" in prompt
    assert "关系: 2" in prompt
    assert "文本: 1" in prompt
    assert "来源版本: 2" in prompt
    assert "db_kb_get_catalog" in prompt
    assert "db_kb_search" in prompt
    assert "db_kb_sync(list_catalogs=true)" in prompt
    assert "db_kb_asset_query" not in prompt
    assert "已加载业务域" not in prompt


def test_l1_prompt_routes_v02_assets_to_tools():
    import re
    prompt = Path("prompts/l1.md").read_text(encoding="utf-8")

    assert "资产格式 v0.2" in prompt
    assert "db_kb_get_catalog" in prompt
    assert "db_kb_search" in prompt
    assert "db_kb_inspect_script" in prompt
    assert "db_kb_mutate_node" in prompt
    assert "db_kb_sync" in prompt
    assert "db_kb_waterfall_check" in prompt
    assert "不要让用户手工调用 HTTP" in prompt
    for removed_legacy_tool in (
        "db_kb_asset_query",
        "db_kb_upsert_node",
        "db_kb_upsert_edge",
        "db_kb_upsert_text",
        "db_kb_upsert_domain",
        "db_kb_inspect",
        "db_kb_upsert_cluster",
        "db_kb_resolve_question",
        "db_kb_lint",
    ):
        assert not re.search(rf"\b{re.escape(removed_legacy_tool)}\b", prompt)


def test_asset_routes_return_404_for_unknown_ids(asset_client):
    assert asset_client.get("/api/plugins/db_kb/assets/nodes/missing").status_code == 404
    assert asset_client.get("/api/plugins/db_kb/assets/texts/missing").status_code == 404
    assert asset_client.get("/api/plugins/db_kb/assets/domains/missing").status_code == 404
    assert (
        asset_client.get(
            "/api/plugins/db_kb/assets/topology", params={"domain": "missing"}
        ).status_code
        == 404
    )
    assert (
        asset_client.get(
            "/api/plugins/db_kb/assets/sources/missing/impacts"
        ).status_code
        == 404
    )


def test_legacy_workspace_delegates_raise_runtime_error(tmp_path, monkeypatch):
    workspace = KBWorkspace(kb_root=tmp_path / "legacy-kb")
    workspace.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: workspace)
    monkeypatch.setattr("plugins.db_kb.tools.get_kb_workspace", lambda: workspace)

    for call in (
        workspace.get_asset_overview,
        workspace.search_assets,
        lambda: workspace.get_asset_node("shipment"),
        lambda: workspace.get_asset_text("metric"),
        lambda: workspace.get_asset_domain("dispatch"),
        lambda: workspace.get_asset_source_impacts("src-v1"),
    ):
        with pytest.raises(RuntimeError, match="No v0.2 knowledge assets loaded"):
            call()

    client = TestClient(create_app())
    for path in (
        "/api/plugins/db_kb/assets/overview",
        "/api/plugins/db_kb/assets/search",
        "/api/plugins/db_kb/assets/nodes/shipment",
        "/api/plugins/db_kb/assets/texts/metric",
        "/api/plugins/db_kb/assets/domains/dispatch",
        "/api/plugins/db_kb/assets/sources/src-v1/impacts",
    ):
        response = client.get(path)
        assert response.status_code == 409
        assert "No v0.2 knowledge assets loaded" in response.json()["detail"]


def test_workbench_build_is_served_with_revalidating_assets(asset_client):
    """Production HTML and hashed bundles are reachable from the existing host.

    User interactions, safe Markdown and graph behavior are verified in the
    React/Playwright suites; old DOM IDs are no longer the frontend contract.
    """
    import re
    index = asset_client.get("/")
    assert index.status_code == 200
    assert 'id="root"' in index.text and 'type="module"' in index.text
    assert index.headers["cache-control"] == "no-cache"
    assets = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', index.text)
    assert any(path.endswith(".js") for path in assets)
    assert any(path.endswith(".css") for path in assets)
    for path in assets:
        result = asset_client.get(path)
        assert result.status_code == 200 and result.content
        assert result.headers["cache-control"] == "no-cache"
        cached = asset_client.get(path, headers={"If-None-Match": result.headers["etag"]})
        assert cached.status_code == 304
    assert "/static/db_kb_assets.js" not in index.text


def test_catalogs_route_and_sync_switching(asset_workspace, asset_client):
    demo_root = Path("docs/examples/material_driven_kb_v2/kb").resolve()
    asset_workspace.register_catalog_root(demo_root)

    # 1. GET /api/plugins/db_kb/catalogs
    res = asset_client.get("/api/plugins/db_kb/catalogs")
    assert res.status_code == 200
    payload = res.json()
    assert payload["active_catalog_id"] == "fixture"
    cat_ids = {c["catalog_id"] for c in payload["catalogs"]}
    assert {"fixture", "demo_dispatch_v2"} <= cat_ids

    # 2. Workspace list_catalogs matches route
    assert asset_workspace.list_catalogs()["active_catalog_id"] == "fixture"

    # 3. Switch via POST /api/plugins/db_kb/sync with catalog_id
    sync_res = asset_client.post(
        "/api/plugins/db_kb/sync",
        json={"catalog_id": "demo_dispatch_v2"},
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["catalog_id"] == "demo_dispatch_v2"
    assert asset_workspace.get_asset_overview()["catalog_id"] == "demo_dispatch_v2"

