"""Reading views share the query projection and retain complete navigation."""
from copy import deepcopy
import hashlib
from pathlib import PurePosixPath
import re

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode
from plugins.db_kb.asset_views import render_asset_views, write_asset_views
from test_pipeline_compiler import pipeline_bundle


def test_object_definition_and_named_lineage_precede_fields_and_evidence(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["daily_dispatch"].raw["business_definition"] = "Daily dispatched shipment counts"
    pages = render_asset_views(assets)
    page = pages["views/objects/daily_dispatch.md"]
    first = "\n".join(page.splitlines()[:80])
    assert "Daily dispatched shipment counts" in first
    assert "ops.shipment" in first and "ops.calendar" in first
    assert page.index("Business Definition") < page.index("Fields Dictionary") < page.index("Provenance summary")
    assert "```yaml" not in page and "char_range:" not in page
    assert "../relations.md#lineage-shipment" in page
    assert '<a id="lineage-shipment"></a>' in pages["views/relations.md"]
    assert "Role not established" in pages["views/domains/dispatch.md"]


def test_large_domain_and_field_dictionary_have_complete_linked_continuations(asset_root):
    assets = load_knowledge_assets(asset_root)
    template = deepcopy(assets.nodes["shipment"].raw)
    for index in range(105):
        nid = f"new_{index:03}"
        raw = deepcopy(template)
        raw.update(node_id=nid, object={"type": "table", "name": nid, "schema": "ops"}, domain_ids=["dispatch"])
        assets.nodes[nid] = DataObjectNode(raw)
    assets.nodes["shipment"].raw["fields"] = [{"field_id": f"f{i}", "name": f"f{i}"} for i in range(106)]
    assets.rebuild_reactive_indices()
    pages = render_asset_views(assets)
    assert "views/domains/dispatch/objects-101.md" in pages
    assert "dispatch/objects-101.md" in pages["views/domains/dispatch.md"]
    assert "views/objects/shipment/fields-101.md" in pages
    assert "f105" in pages["views/objects/shipment/fields-101.md"]
    combined = pages["views/domains/dispatch.md"] + pages["views/domains/dispatch/objects-101.md"]
    assert all(f"ops.new_{index:03}" in combined for index in range(105))


def test_generated_links_resolve_and_stale_nested_pages_are_removed_without_touching_assets(asset_root):
    assets = load_knowledge_assets(asset_root)
    before = hashlib.sha256((asset_root / "graph/nodes.yaml").read_bytes()).hexdigest()
    stale = asset_root / "views/objects/shipment/fields-999.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("obsolete derived view", encoding="utf-8")
    write_asset_views(assets)
    assert not stale.exists()
    pages = render_asset_views(assets)
    for relative, content in pages.items():
        assert (asset_root / relative).read_text(encoding="utf-8") == content
        for destination in re.findall(r"\[[^\]]*\]\(([^)]+)\)", content):
            target = destination.split("#", 1)[0]
            if not target:
                continue
            actual = (asset_root / PurePosixPath(relative).parent / target).resolve()
            assert actual.is_file(), (relative, destination)
    assert hashlib.sha256((asset_root / "graph/nodes.yaml").read_bytes()).hexdigest() == before


def test_pipeline_view_preserves_local_mapping_semantics_and_uses_dependencies(tmp_path):
    _, root, _, _ = pipeline_bundle(tmp_path)
    assets = load_knowledge_assets(root)
    assets.pipeline_subgraphs["pipe"]["records"]["step"]["semantic"] = {
        "summary": "Preserves the input identifier", "basis": "direct",
        "field_mappings": [{"from_local_id": "input", "from_field": "id", "to_local_id": "output", "to_field": "id", "note": "Identity conversion"}]}
    pages = render_asset_views(assets)
    page = pages["views/pipelines/pipe.md"]
    assert page.index("| input |") < page.index("local-step.md") < page.index("| output |")
    assert "Preserves the input identifier" in page
    assert "Identity conversion" in pages["views/pipelines/pipe/local-step.md"]
    assert "External inputs" in page and "External outputs" in page


def test_field_variant_reading_pages_keep_scope_and_do_not_override_canonical_prose(asset_root):
    assets = load_knowledge_assets(asset_root)
    field = assets.nodes["shipment"].raw["fields"][0]
    field["comment"] = "Current canonical meaning"
    field.setdefault("extensions", {}).setdefault("db_kb", {})["logical"] = {
        "variant_assertions": [{"origin_id": "archive-copy", "values": {"comment": "Historical meaning for the archive only"}}]}
    pages = render_asset_views(assets)
    main = pages["views/objects/shipment.md"]
    assert "Current canonical meaning" in main
    assert "field-id-variants.md" in main and "Scoped object and field variant assertions" in main
    detail = pages["views/objects/shipment/field-id-variants.md"]
    assert "archive-copy" in detail and "Historical meaning for the archive only" in detail
