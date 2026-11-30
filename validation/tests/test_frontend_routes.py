"""The frontend reads the Agent's projection and rejects stale continuations."""
from threading import Event, Thread
import yaml

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from plugins.db_kb import router
from plugins.db_kb.asset_projection import asset_fingerprint
from plugins.db_kb.asset_tools import invoke_read
from plugins.db_kb.engine import KBWorkspace
from plugins.db_kb.frontend_routes import router as view_router


@pytest.fixture
def frontend(asset_root, monkeypatch):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: ws)
    # Catalog discovery is covered elsewhere; keep this contract test independent
    # of private material directories in the developer's workspace.
    monkeypatch.setattr(ws, "list_catalogs", lambda: {
        "active_catalog_id": ws.assets.catalog_id, "active_catalog_root": str(asset_root),
        "catalogs": [{"catalog_id": ws.assets.catalog_id, "catalog_root": str(asset_root)}],
    })
    app = FastAPI()
    app.include_router(router)
    app.include_router(view_router)
    return TestClient(app), ws


@pytest.mark.parametrize("path,kind,args", [
    ("catalog", "catalog", {}),
    ("domain/dispatch", "domain", {"domain_id": "dispatch"}),
    ("node/shipment", "node", {"target": "shipment"}),
    ("edge/lineage-shipment", "edge", {"edge_id": "lineage-shipment"}),
    ("text/metric", "text", {"text_id": "metric"}),
])
def test_frontend_and_agent_read_identical_semantics(frontend, path, kind, args):
    client, ws = frontend
    before = asset_fingerprint(ws.assets)
    response = client.get(f"/api/plugins/db_kb/view/{path}")
    assert response.status_code == 200
    assert response.json() == invoke_read(f"db_kb_get_{kind}", ws.assets, args)
    assert asset_fingerprint(ws.assets) == before


def test_field_and_body_pages_reconstruct_contents_and_reject_changed_snapshot(frontend):
    client, ws = frontend
    fields = [{"field_id": f"f{i}", "name": f"Field {i}", "data_type": "text"} for i in range(7)]
    ws.assets.nodes["shipment"].raw["fields"] = fields
    first = client.get("/api/plugins/db_kb/view/node/shipment", params={"section": "fields", "limit": 3}).json()
    assert len(first["fields"]) == 3 and first["pages"]["fields"]["partial"]
    continuation = dict(first["pages"]["fields"]["next_query"])
    continuation.pop("target")
    second = client.get("/api/plugins/db_kb/view/node/shipment", params=continuation)
    assert second.status_code == 200
    assert [row["field_id"] for row in second.json()["fields"]] == ["f3", "f4", "f5"]
    ws.assets.nodes["shipment"].raw["business_definition"] = "Changed after the first page"
    stale = client.get("/api/plugins/db_kb/view/node/shipment", params=continuation)
    assert stale.status_code == 409 and stale.json()["detail"]["error_code"] == "stale_catalog"

    body = "正文：αβ。\n" * 12
    ws.assets.texts["metric"].body = body
    params = {"section": "body", "body_limit": 11}
    chunks = []
    while True:
        response = client.get("/api/plugins/db_kb/view/text/metric", params=params)
        assert response.status_code == 200
        page = response.json()
        chunks.append(page["body"])
        params = page["pages"]["body"]["next_query"]
        if params is None:
            break
        params.pop("text_id")
    assert "".join(chunks) == body


def test_status_and_listing_share_active_snapshot_identity(frontend):
    client, ws = frontend
    expected = asset_fingerprint(ws.assets)
    for path in ("status", "catalogs", "view/catalog"):
        response = client.get(f"/api/plugins/db_kb/{path}")
        assert response.status_code == 200
        assert response.json()["catalog_fingerprint"] == expected
    ws.assets.metadata["title"] = "Updated title"
    changed = client.get("/api/plugins/db_kb/status").json()["catalog_fingerprint"]
    assert changed != expected
    synced = client.post("/api/plugins/db_kb/sync", json={})
    assert synced.status_code == 200
    assert synced.json()["catalog_fingerprint"] == asset_fingerprint(ws.assets)


@pytest.mark.parametrize("path,params,status", [
    ("node/missing", {}, 404),
    ("edge/missing", {}, 404),
    ("domain/missing", {}, 404),
    ("text/missing", {}, 404),
    ("node/shipment", {"section": "arbitrary"}, 400),
    ("text/metric", {"include_raw_preview": True}, 400),
    ("domain/dispatch", {"limit": 0}, 422),
    ("node/shipment", {"offset": -1}, 422),
    ("catalog", {"expected_catalog_fingerprint": "old"}, 409),
])
def test_missing_invalid_and_stale_are_visible_http_errors(frontend, path, params, status):
    client, _ = frontend
    assert client.get(f"/api/plugins/db_kb/view/{path}", params=params).status_code == status


def test_ambiguous_identity_preserves_choices_and_empty_catalog_is_explicit(frontend):
    client, ws = frontend
    for nid in ("shipment", "calendar"):
        ws.assets.nodes[nid].raw["object"]["name"] = "duplicate"
    result = client.get("/api/plugins/db_kb/view/node/duplicate")
    assert result.status_code == 400
    assert result.json()["detail"]["error_code"] == "ambiguous_identity"
    assert {row["node_id"] for row in result.json()["detail"]["candidates"]} == {"shipment", "calendar"}
    ws.assets = None
    assert client.get("/api/plugins/db_kb/status").json()["catalog_fingerprint"] is None
    assert client.get("/api/plugins/db_kb/view/catalog").status_code == 409


def test_read_holds_snapshot_until_projection_is_complete(frontend, monkeypatch):
    client, ws = frontend
    entered, attempted, completed = Event(), Event(), Event()
    old_fingerprint = asset_fingerprint(ws.assets)
    original = invoke_read

    def read(name, assets, args):
        entered.set()
        assert attempted.wait(3)
        assert not completed.is_set()
        return original(name, assets, args)

    def mutate():
        assert entered.wait(3)
        attempted.set()
        with ws._lock:
            ws.assets.metadata["title"] = "Concurrent change"
        completed.set()

    monkeypatch.setattr("plugins.db_kb.frontend_routes.invoke_read", read)
    thread = Thread(target=mutate)
    thread.start()
    try:
        response = client.get("/api/plugins/db_kb/view/catalog")
    finally:
        thread.join(5)
    assert response.status_code == 200
    assert response.json()["catalog_fingerprint"] == old_fingerprint
    assert completed.is_set() and asset_fingerprint(ws.assets) != old_fingerprint


def test_graph_route_passes_repeated_focus_and_pin_arguments(frontend):
    from plugins.db_kb.graph_view import build_graph_view
    client, ws = frontend
    fp = asset_fingerprint(ws.assets)
    params = [("domain", "dispatch"), ("focus_node_ids", "shipment"),
              ("focus_node_ids", "calendar"), ("pinned_node_ids", "daily_dispatch"),
              ("expected_catalog_fingerprint", fp)]
    response = client.get("/api/plugins/db_kb/view/graph", params=params)
    assert response.status_code == 200
    assert response.json() == build_graph_view(
        ws.assets, domain="dispatch", focus_node_ids=["shipment", "calendar"],
        pinned_node_ids=["daily_dispatch"], expected_catalog_fingerprint=fp)
    assert response.json()["budget"]["display_count"] == 3
    assert client.get("/api/plugins/db_kb/view/graph", params={
        "expected_catalog_fingerprint": "stale"}).status_code == 409
    assert client.get("/api/plugins/db_kb/view/graph", params={
        "focus_node_ids": "missing"}).status_code == 404
    assert client.get("/api/plugins/db_kb/view/graph", params={
        "domain": "warehouse", "pinned_node_ids": "calendar"}).status_code == 400


def test_search_http_preserves_v2_result_and_admits_fingerprint_before_dispatch(frontend):
    client, ws = frontend
    args = {"query": "shipment", "search_scopes": ["identity"],
            "expected_catalog_fingerprint": asset_fingerprint(ws.assets)}
    response = client.post("/api/plugins/db_kb/view/search", json=args)
    assert response.status_code == 200
    expected = invoke_read("db_kb_search", ws.assets, args)
    result = response.json()
    # Runtime timing metrics are observational, while the search result is shared.
    assert result["domains"] == expected["domains"]
    assert result["contract_version"] == expected["contract_version"] == "db-kb-query/2"
    assert any(row["asset_id"] == "shipment" for domain in result["domains"] for row in domain["assets"])
    stale = client.post("/api/plugins/db_kb/view/search", json={**args, "expected_catalog_fingerprint": "old"})
    assert stale.status_code == 409 and stale.json()["detail"]["error_code"] == "stale_catalog"


def test_frontend_catalog_choices_read_only_manifests_without_loading_assets(frontend, tmp_path, monkeypatch):
    client, ws = frontend
    sibling = tmp_path / "second"
    sibling.mkdir()
    # A selectable manifest does not claim a complete/valid asset bundle. Loading
    # and validating the selected Catalog remains the existing sync operation.
    (sibling / "catalog.yaml").write_text(yaml.safe_dump({
        "catalog_id": "fixture", "title": "Second copy of the same logical catalog", "format_version": "0.2",
    }), encoding="utf-8")
    ws.register_catalog_root(sibling)
    monkeypatch.setattr("plugins.db_kb.asset_loader.load_knowledge_assets", lambda *a, **k: pytest.fail("must not load inactive assets"))
    monkeypatch.setattr(ws, "list_catalogs", lambda: pytest.fail("must not call heavyweight discovery"))
    monkeypatch.setattr("plugins.db_kb.frontend_catalogs.candidate_roots", lambda *a: [ws.catalog_root, sibling])
    result = client.get("/api/plugins/db_kb/view/catalogs")
    assert result.status_code == 200
    listing = result.json()
    assert listing["discovery_mode"] == "manifest_only"
    assert listing["catalog_fingerprint"] == asset_fingerprint(ws.assets)
    assert len(listing["catalogs"]) == 2  # IDs can repeat; root is selector identity.
    active, inactive = listing["catalogs"]
    assert active["active"] and active["node_count"] == 3
    assert inactive["metadata_only"] and "node_count" not in inactive
    assert inactive["catalog_root"] == str(sibling)


def test_frontend_discovery_includes_existing_workspace_locations(tmp_path):
    from plugins.db_kb.frontend_catalogs import candidate_roots
    roots = [tmp_path / "active", tmp_path / "registered", tmp_path / "docs/examples/material_driven_kb_v2/kb",
             tmp_path / "docs/examples/material_driven_kb_v2/catalogs/another/kb",
             tmp_path / "docs/examples/custom/kb", tmp_path / "data/catalogs/production"]
    for path in roots:
        path.mkdir(parents=True, exist_ok=True)
    choices = candidate_roots(tmp_path, roots[0], [roots[1], roots[0]])
    assert set(roots) <= set(choices)
    assert len(choices) == len(set(choices))


def test_inactive_manifest_parsing_does_not_hold_workspace_lock(frontend, tmp_path, monkeypatch):
    from plugins.db_kb.frontend_catalogs import list_frontend_catalogs
    _, ws = frontend
    sibling = tmp_path / "metadata-only"
    sibling.mkdir()
    (sibling / "catalog.yaml").write_text("catalog_id: another\nformat_version: '0.2'\n", encoding="utf-8")
    monkeypatch.setattr("plugins.db_kb.frontend_catalogs.candidate_roots", lambda *a: [sibling])
    original = yaml.load
    def load(*args, **kwargs):
        assert not ws._lock._is_owned()
        return original(*args, **kwargs)
    monkeypatch.setattr("plugins.db_kb.frontend_catalogs.yaml.load", load)
    assert list_frontend_catalogs(ws)["catalogs"][0]["catalog_id"] == "another"


@pytest.mark.parametrize("damage", ["missing_graph", "invalid_graph", "invalid_yaml"])
def test_failed_manifest_only_switch_restores_complete_active_context(frontend, tmp_path, damage):
    from types import SimpleNamespace
    client, ws = frontend
    broken = tmp_path / "broken-catalog"
    broken.mkdir()
    (broken / "catalog.yaml").write_text("catalog_id: another\nformat_version: '0.2'\n", encoding="utf-8")
    if damage in {"invalid_graph", "invalid_yaml"}:
        (broken / "graph").mkdir()
        (broken / "graph/nodes.yaml").write_text(
            "nodes: invalid\n" if damage == "invalid_graph" else "nodes: [\n", encoding="utf-8")
    ws.pending_lock_proposals["existing"] = SimpleNamespace(status="pending")
    ws._proposal_seq = 9
    previous_root, previous_assets = ws.catalog_root, ws.assets
    previous_roots = set(ws._known_catalog_roots)
    previous_synced = ws.last_synced_at
    previous_locks = ws.pending_lock_proposals.copy()
    previous_fingerprint = asset_fingerprint(ws.assets)
    response = client.post("/api/plugins/db_kb/sync", json={"catalog_id": "another", "catalog_root": str(broken)})
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "catalog_load_failed"
    assert "previous workspace remains active" in response.json()["detail"]["error"]
    assert ws.catalog_root == previous_root and ws.assets is previous_assets
    assert ws._known_catalog_roots == previous_roots and ws.last_synced_at == previous_synced
    assert ws.pending_lock_proposals == previous_locks and ws._proposal_seq == 9
    status = client.get("/api/plugins/db_kb/status").json()
    assert status["catalog_root"] == str(previous_root)
    assert status["catalog_id"] == previous_assets.catalog_id
    assert status["catalog_fingerprint"] == previous_fingerprint
    assert client.get("/api/plugins/db_kb/view/node/shipment").status_code == 200


def test_view_source_impacts_and_waterfall_enforce_fingerprint(frontend):
    client, ws = frontend
    fp = asset_fingerprint(ws.assets)

    r_imp = client.get("/api/plugins/db_kb/view/sources/src-v1/impacts")
    assert r_imp.status_code == 200
    assert r_imp.json()["catalog_fingerprint"] == fp
    assert r_imp.json() == {**ws.get_asset_source_impacts("src-v1"), "catalog_fingerprint": fp}

    r_wf = client.get("/api/plugins/db_kb/view/waterfall", params={"mode": "downstream_cone", "seed_path": "shipment"})
    assert r_wf.status_code == 200
    assert r_wf.json()["catalog_fingerprint"] == fp

    assert client.get("/api/plugins/db_kb/view/sources/missing-src/impacts").status_code == 404
    assert client.get("/api/plugins/db_kb/view/waterfall", params={"mode": "bogus"}).status_code == 400
    assert client.get("/api/plugins/db_kb/view/sources/src-v1/impacts", params={"expected_catalog_fingerprint": "stale"}).status_code == 409
    assert client.get("/api/plugins/db_kb/view/waterfall", params={"expected_catalog_fingerprint": "stale"}).status_code == 409
