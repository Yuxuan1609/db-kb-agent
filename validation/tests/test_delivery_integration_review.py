"""Independent integration counterexamples for logical maintenance and delivery."""
from copy import deepcopy
import hashlib
import json

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode
from plugins.db_kb.asset_projection import get_node
from plugins.db_kb.engine import KBWorkspace
from plugins.db_kb.logical_assets import merge_nodes, resolve_field, resolve_node


def _workspace(root):
    workspace = KBWorkspace(kb_root=root)
    workspace.sync_from_disk()
    return workspace


def _copy_node(assets, nid, schema, fid, *, definition=""):
    raw = deepcopy(assets.nodes["shipment"].raw)
    raw.update(node_id=nid, object={"type": "table", "schema": schema, "name": "shipment",
                                   "fully_qualified_name": schema + ".shipment"}, business_definition=definition)
    raw["fields"] = [{"field_id": fid, "name": "id", "comment": schema + " field definition"}]
    assets.nodes[nid] = DataObjectNode(raw)


def test_retired_field_id_patch_updates_the_canonical_field_without_duplication(asset_root):
    workspace = _workspace(asset_root)
    workspace.mutate_catalog("upsert_meta", schema_equivalences=[{"schemas": ["ops", "archive"]}])
    result = workspace.mutate_node("upsert", node_id="copy", object_type="table", fully_qualified_name="archive.shipment",
                                   fields_patch=[{"field_id": "legacy_id", "name": "id"}])
    old_node_id = result["node_id"]
    workspace.mutate_node("merge", target_node_id="shipment", source_node_ids=[old_node_id])
    assert resolve_field(workspace.assets, old_node_id, "legacy_id") == ("shipment", "id")
    workspace.mutate_node("upsert", node_id=old_node_id,
                          fields_patch=[{"field_id": "legacy_id", "comment": "Revised through retired address"}])
    fields = workspace.assets.nodes["shipment"].raw["fields"]
    assert [field["field_id"] for field in fields] == ["id"]
    assert fields[0]["comment"] == "Revised through retired address"


def test_transitive_merge_keeps_all_original_field_addresses_resolvable(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.metadata["meta"] = {"schema_equivalences": [{"schemas": ["ops", "archive", "release"]}]}
    _copy_node(assets, "copy", "archive", "legacy_id")
    _copy_node(assets, "release", "release", "release_id")
    merge_nodes(assets, "shipment", ["copy"])
    merge_nodes(assets, "release", ["shipment"])
    assert resolve_node(assets, "copy") == "release"
    assert resolve_field(assets, "copy", "legacy_id") == ("release", "release_id")
    assert resolve_field(assets, "archive.shipment", "legacy_id") == ("release", "release_id")


def test_deleting_last_transformation_edges_detaches_mount_without_deleting_knowledge(asset_root):
    workspace = _workspace(asset_root)
    result = workspace.mutate_text("upsert", text_id="process-note", kind="knowledge", title="Process rule",
                                   body="This process rule must remain independently discoverable.",
                                   add_links=[{"target_type": "transformation", "target_id": "rebuild", "role": "describes"}])
    tid = result["text_id"]
    workspace.mutate_node("delete", node_id="daily_dispatch", clean_dangling_refs=True)
    cold = load_knowledge_assets(asset_root)
    assert tid in cold.texts and "independently discoverable" in cold.texts[tid].body
    assert not cold.texts[tid].raw["links"]


def test_replacing_code_under_same_version_never_inherits_previous_validation(asset_root):
    workspace = _workspace(asset_root)
    versions = []
    for index in (1, 2):
        code = f"SELECT {index};\n".encode()
        path = asset_root / f"scripts/review-v{index}.sql"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(code)
        versions.append({"version_id": "review-code-version", "code_path": f"scripts/review-v{index}.sql",
                         "content_sha256": hashlib.sha256(code).hexdigest()})
    first = {**versions[0], "validation": {"status": "target_validated", "note": "Only first code was executed"}}
    result = workspace.mutate_text("upsert", text_id="review-script", kind="script", title="Review script",
                                   body="Code version test", script_versions_patch=[first])
    tid = result["text_id"]
    try:
        workspace.mutate_text("upsert", text_id=tid, script_versions_patch=[versions[1]])
    except ValueError:
        # Either reject an immutable version identity or reset the new code's
        # validation; silently inheriting execution proof is never valid.
        assert workspace.assets.texts[tid].raw["script_versions"][0] == first
    else:
        updated = workspace.assets.texts[tid].raw["script_versions"][0]
        assert updated["validation"]["status"] == "unexecuted"
        assert "Only first code" not in json.dumps(updated["validation"])


def test_merged_business_variants_are_reachable_from_new_node_projection(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.metadata["meta"] = {"schema_equivalences": [{"schemas": ["ops", "archive"]}]}
    assets.nodes["shipment"].raw["business_definition"] = "Current rule counts shipped records"
    assets.nodes["shipment"].raw["fields"][0]["comment"] = "Current field counts shipped records"
    _copy_node(assets, "copy", "archive", "legacy_id", definition="Archived variant also includes returned records")
    merge_nodes(assets, "shipment", ["copy"])
    output = json.dumps(get_node(assets, "shipment"), ensure_ascii=False)
    assert "Archived variant also includes returned records" in output
    assert "archive field definition" in output


def test_retired_text_claim_address_never_deletes_another_variants_claim(asset_root, tmp_path):
    from plugins.db_kb.asset_model import TextAsset
    from plugins.db_kb.catalog_migration import migrate_catalog
    from plugins.db_kb.reactive_graph import persist_assets_to_disk
    assets = load_knowledge_assets(asset_root)
    original = deepcopy(assets.texts["metric"].raw["claims"][0])
    historic = deepcopy(assets.texts["metric"].raw)
    historic.update(text_id="historic", title="Historic metric definition")
    historic["claims"] = [{"claim_id": "c1", "statement": "Historic variant includes returned shipments", "basis": "direct"}]
    assets.texts["historic"] = TextAsset(historic, "A reviewed earlier period of the same metric.")
    persist_assets_to_disk(assets)
    output = tmp_path / "logical-catalog"
    migrate_catalog(asset_root, output, node_groups=[], text_groups=[
        {"target_text_id": "metric", "source_text_ids": ["historic"], "identity_note": "Reviewed same metric across periods"}])
    workspace = _workspace(output)
    before = deepcopy(workspace.assets.texts["metric"].raw["claims"])
    try:
        workspace.mutate_text("upsert", text_id="historic", remove_claim_ids=["c1"])
    except ValueError:
        # Explicit ambiguity refusal also prevents modifying the wrong variant.
        assert workspace.assets.texts["metric"].raw["claims"] == before
    else:
        remaining = workspace.assets.texts["metric"].raw["claims"]
        assert original in remaining
        assert not any(row.get("statement") == "Historic variant includes returned shipments" for row in remaining)
