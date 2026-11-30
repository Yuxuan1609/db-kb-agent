"""View publication cannot discard valid semantic data or bypass its receipt."""
import json

import pytest

from plugins.db_kb import asset_views
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_compiler import PatchValidationError, compile_semantic_patches, refresh_compiled_views
from plugins.db_kb.processing_contracts import finalize_patch, make_patch_template
from test_pipeline_compiler import local_patch, pipeline_bundle


def test_compiled_views_publish_pipeline_and_dispatch_scope(tmp_path):
    bundle, _, plan, ref = pipeline_bundle(tmp_path)
    patch = finalize_patch(local_patch(plan, ref))
    output = tmp_path / "compiled"
    scope = {"active_shards": ["main"], "deferred_shards": ["other"], "missing_shards": [],
             "exceptions": [{"code": "unconfirmed_source", "target": "raw", "detail": "Keep the source explicit"}]}
    report = compile_semantic_patches(bundle, [patch], output, view_context=scope)
    assert report["view_status"] == {"status": "ready"}
    for relative in ("INDEX.md", "views/objects/pipe.md", "views/pipelines/pipe.md", "views/issues.md", "checks/report.md"):
        assert relative in report["output_files"] and (output / relative).is_file()
    assert "Preserves the input identifier" in (output / "views/pipelines/pipe.md").read_text(encoding="utf-8")
    assert "unconfirmed_source" in (output / "views/issues.md").read_text(encoding="utf-8")
    publication = json.loads((output / "checks/publication.json").read_text(encoding="utf-8"))
    assert publication["scope"]["deferred_shards"] == ["other"]
    assert not publication["pipeline_semantic_gaps"]
    assert compile_semantic_patches(bundle, [patch], output, view_context=scope)["status"] == "already_applied"
    with pytest.raises(PatchValidationError, match="already exists"):
        compile_semantic_patches(bundle, [patch], output, view_context={**scope, "missing_shards": ["main"]})


def test_views_report_local_semantic_gaps_without_claiming_missing_tables(tmp_path):
    bundle, _, plan, _ = pipeline_bundle(tmp_path)
    output = tmp_path / "compiled"
    compile_semantic_patches(bundle, [finalize_patch(make_patch_template(plan, "main"))], output)
    report = json.loads((output / "checks/publication.json").read_text(encoding="utf-8"))
    assert [gap["local_id"] for gap in report["pipeline_semantic_gaps"]] == ["step"]
    assert report["scope"]["missing_shards"] == ["other"]
    assert "Physical assets: 2" in (output / "checks/report.md").read_text(encoding="utf-8")


def test_view_failure_preserves_semantics_and_refresh_preserves_compile_replay(tmp_path, monkeypatch):
    bundle, _, plan, ref = pipeline_bundle(tmp_path)
    patch = finalize_patch(local_patch(plan, ref))
    output = tmp_path / "compiled"
    real_writer = asset_views.write_asset_views
    def fail(*args, **kwargs):
        raise OSError("Injected presentation failure")
    monkeypatch.setattr(asset_views, "write_asset_views", fail)
    compiled = compile_semantic_patches(bundle, [patch], output)
    assert compiled["status"] == "compiled" and compiled["view_status"]["status"] == "failed"
    assert load_knowledge_assets(output).pipeline_subgraphs["pipe"]["records"]["step"]["semantic"]["summary"]
    assert refresh_compiled_views(output)["status"] == "views_pending"
    monkeypatch.setattr(asset_views, "write_asset_views", real_writer)
    refreshed = refresh_compiled_views(output)
    assert refreshed["status"] == "views_refreshed"
    assert refreshed["request_fingerprint"] == compiled["request_fingerprint"]
    assert refreshed["output_fingerprint"] == refresh_compiled_views(output)["output_fingerprint"]
    assert compile_semantic_patches(bundle, [patch], output)["status"] == "already_applied"
    (output / "graph/nodes.yaml").write_text("nodes: []\n", encoding="utf-8")
    with pytest.raises(PatchValidationError, match="Semantic catalog changed"):
        refresh_compiled_views(output)
