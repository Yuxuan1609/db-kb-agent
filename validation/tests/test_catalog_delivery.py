"""The delivery omits workbench copies, never referenced source evidence."""
import hashlib
import json

import pytest
import yaml

from plugins.db_kb import catalog_delivery as delivery
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import asset_content_fingerprint
from plugins.db_kb.asset_views import write_asset_views
from plugins.db_kb.processing_contracts import file_fingerprints
from test_pipeline_compiler import pipeline_bundle


def full_candidate(asset_root, payload=b"SELECT shipment.id FROM shipment;\n"):
    source = asset_root / "sources/processing/files/original.sql"
    source.parent.mkdir(parents=True)
    source.write_bytes(payload)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    path = asset_root / "sources/snapshots/s1.yaml"
    snapshot = yaml.safe_load(path.read_text(encoding="utf-8"))
    snapshot["versions"][0].update(sha256=digest, availability="snapshot",
                                    snapshot_path="sources/processing/files/original.sql", byte_count=source.stat().st_size)
    path.write_text(yaml.safe_dump(snapshot), encoding="utf-8")
    scripts = asset_root / "scripts/rebuild/v1.sql"
    scripts.parent.mkdir(parents=True)
    scripts.write_bytes(source.read_bytes())
    text = {"text_id": "rebuild", "kind": "script", "title": "Rebuild", "script_versions": [{
        "version_id": "script_v1", "source_version_id": "src-v1", "code_path": "scripts/rebuild/v1.sql", "content_sha256": digest,
        "validation": {"status": "unexecuted"}}]}
    (asset_root / "texts/rebuild.md").write_text("---\n" + yaml.safe_dump(text) + "---\nOriginal script explanation", encoding="utf-8")
    (asset_root / "sources/processing/index.json").write_text(json.dumps({"ast": "x" * 50_000}), encoding="utf-8")
    units = asset_root / "sources/processing/units/unit.txt"
    units.parent.mkdir()
    units.write_text("Regenerable parsed unit", encoding="utf-8")
    (asset_root / "compilation_report.json").write_text(json.dumps({"changes": ["historical full raw"] * 100}), encoding="utf-8")
    write_asset_views(load_knowledge_assets(asset_root))
    return asset_root


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030"])
def test_delivery_script_reader_preserves_complex_evidence_and_encoding(asset_root, tmp_path, encoding):
    from plugins.db_kb.asset_queries import inspect_script
    from plugins.db_kb.catalog_files import CatalogFiles
    sql = ("-- 接听数/意向数：保留公式与别名差异\n"
           "CREATE TABLE app.output (cust_id STRING, score DOUBLE, flag INT);\n"
           "INSERT INTO app.output SELECT cust_id, pred, 0 FROM app.model;\n"
           "SELECT * FROM (\n"
           " SELECT CASE WHEN intents=0 THEN 0 ELSE calls/intents END AS intent_rate,\n"
           " ROW_NUMBER() OVER(PARTITION BY cust_id,product_id ORDER BY score DESC) AS rn\n"
           " FROM app.events WHERE amount >= 1000\n"
           ") ranked WHERE rn=1;\n")
    source = full_candidate(asset_root, sql.encode(encoding))
    output = tmp_path / "delivery"
    delivery.package_catalog_delivery(source, output)
    assets = load_knowledge_assets(output)
    result = inspect_script(assets, scripts=["script_v1"], construct_types=["window_dedup"])
    document = result["documents"]["script_v1"]
    assert document["source_version_id"] == "src-v1" and document["version_id"] == "script_v1"
    assert document["encoding"] == encoding
    assert document["logical_matches"][0]["dedup_status"] == "filtered_window"
    assert document["logical_matches"][0]["related_locations"][0]["line_range"] == [8, 8]
    read = CatalogFiles(assets).read_file(document["abs_path"])
    assert [row["text"] for row in read["lines"]] == sql.splitlines()
    assert read["next_query"] is None
    assert (output / document["code_path"]).read_bytes() == sql.encode(encoding)


def test_delivery_preserves_authoritative_bytes_sources_and_native_code(asset_root, tmp_path):
    source = full_candidate(asset_root)
    before = file_fingerprints(source)
    before_content = asset_content_fingerprint(load_knowledge_assets(source))
    output, manifest_path = tmp_path / "delivery", tmp_path / "audit/manifest.json"
    report = delivery.package_catalog_delivery(source, output, manifest_path=manifest_path)
    assert file_fingerprints(source) == before
    assert asset_content_fingerprint(load_knowledge_assets(output)) == before_content
    assert (output / "sources/processing/files/original.sql").read_bytes() == (source / "sources/processing/files/original.sql").read_bytes()
    assert (output / "scripts/rebuild/v1.sql").read_bytes() == (source / "scripts/rebuild/v1.sql").read_bytes()
    assert not (output / "sources/processing/index.json").exists()
    assert not (output / "sources/processing/units/unit.txt").exists()
    assert not (output / "compilation_report.json").exists()
    assert all((source / path).is_file() for path in ("sources/processing/index.json", "sources/processing/units/unit.txt", "compilation_report.json"))
    assert report["summary"]["input_bytes"] == report["summary"]["complete_package_bytes"] + report["summary"]["excluded_bytes"]
    assert set(file_fingerprints(output)) == {row["path"] for row in report["files"]}
    assert file_fingerprints(output) == {row["path"]: row["sha256"] for row in report["files"]}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["invariants"]["input_untouched"]
    assert report["source_snapshot_checks"][0]["source_version_id"] == "src-v1"
    assert report["script_version_checks"][0]["version_id"] == "script_v1"
    assert "not a claim" in report["accounting_note"]


def test_unknown_extension_paths_close_transitive_sidecar_dependencies(asset_root, tmp_path):
    source = full_candidate(asset_root)
    sidecar = source / "attachments/details.json"
    sidecar.parent.mkdir()
    sidecar.write_text(json.dumps({"next_path": "extra.txt"}), encoding="utf-8")
    (sidecar.parent / "extra.txt").write_text("Unknown extension dependency", encoding="utf-8")
    manifest = source / "kb.yaml"
    meta = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    meta["extensions"] = {"custom": {"business_document_ref": "attachments/details.json"}}
    manifest.write_text(yaml.safe_dump(meta), encoding="utf-8")
    output = tmp_path / "delivery"
    report = delivery.package_catalog_delivery(source, output)
    assert (output / "attachments/details.json").is_file()
    assert (output / "attachments/extra.txt").read_text(encoding="utf-8") == "Unknown extension dependency"
    assert report["summary"]["other_reference_bytes"] > 0


def test_explicit_workbench_dependency_overrides_default_exclusion(asset_root, tmp_path):
    source = full_candidate(asset_root)
    manifest = source / "kb.yaml"
    meta = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    meta["extensions"] = {"custom": {"required_index_ref": "sources/processing/index.json"}}
    manifest.write_text(yaml.safe_dump(meta), encoding="utf-8")
    output = tmp_path / "delivery"
    report = delivery.package_catalog_delivery(source, output)
    assert (output / "sources/processing/index.json").is_file()
    assert "sources/processing/index.json" not in {row["path"] for row in report["excluded_files"]}


@pytest.mark.parametrize("corrupt", ["snapshot_bytes", "missing_snapshot", "snapshot_hash", "byte_count"])
def test_missing_or_corrupt_source_snapshot_cannot_be_silently_dropped(asset_root, tmp_path, corrupt):
    source = full_candidate(asset_root)
    snapshot_file = source / "sources/processing/files/original.sql"
    if corrupt == "snapshot_bytes":
        snapshot_file.write_bytes(b"Changed original source")
    elif corrupt == "missing_snapshot":
        snapshot_file.unlink()
    else:
        path = source / "sources/snapshots/s1.yaml"
        meta = yaml.safe_load(path.read_text(encoding="utf-8"))
        if corrupt == "snapshot_hash":
            meta["versions"][0]["sha256"] = "0" * 64
        else:
            meta["versions"][0]["byte_count"] += 1
        path.write_text(yaml.safe_dump(meta), encoding="utf-8")
    output = tmp_path / "delivery"
    with pytest.raises(ValueError):
        delivery.package_catalog_delivery(source, output)
    assert not output.exists()


def test_package_never_replaces_existing_output_or_uses_nested_paths(asset_root, tmp_path):
    source = full_candidate(asset_root)
    output = tmp_path / "delivery"
    output.mkdir()
    (output / "mine.txt").write_text("Must remain", encoding="utf-8")
    with pytest.raises(ValueError, match="already exists"):
        delivery.package_catalog_delivery(source, output)
    with pytest.raises(ValueError, match="outside"):
        delivery.package_catalog_delivery(source, source / "nested-delivery")
    assert (output / "mine.txt").read_text(encoding="utf-8") == "Must remain"


def test_staging_copy_failure_does_not_publish_or_modify_input(asset_root, tmp_path, monkeypatch):
    source = full_candidate(asset_root)
    before = file_fingerprints(source)
    def fail(*args, **kwargs):
        raise OSError("Injected copy failure")
    monkeypatch.setattr(delivery.shutil, "copy2", fail)
    output = tmp_path / "delivery"
    with pytest.raises(OSError, match="Injected"):
        delivery.package_catalog_delivery(source, output)
    assert not output.exists() and file_fingerprints(source) == before
    assert not list(tmp_path.glob(".delivery.delivery-*"))


def test_manifest_failure_does_not_publish_partial_output(asset_root, tmp_path, monkeypatch):
    source = full_candidate(asset_root)
    before = file_fingerprints(source)
    def fail(*args, **kwargs):
        raise OSError("Injected audit write failure")
    monkeypatch.setattr(delivery, "_write_manifest", fail)
    output, report = tmp_path / "delivery", tmp_path / "audit/manifest.json"
    with pytest.raises(OSError, match="audit"):
        delivery.package_catalog_delivery(source, output, manifest_path=report)
    assert not output.exists() and not report.exists()
    assert file_fingerprints(source) == before


def test_external_extension_reference_is_not_read_or_copied(asset_root, tmp_path):
    source = full_candidate(asset_root)
    outside = tmp_path / "private.txt"
    outside.write_text("Outside Catalog", encoding="utf-8")
    manifest = source / "kb.yaml"
    meta = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    meta["extensions"] = {"custom": {"external_document_ref": str(outside)}}
    manifest.write_text(yaml.safe_dump(meta), encoding="utf-8")
    output = tmp_path / "delivery"
    report = delivery.package_catalog_delivery(source, output)
    assert not (output / "private.txt").exists()
    assert any(row["resolution"] == "external_path" for row in report["references"])
    assert outside.read_text(encoding="utf-8") == "Outside Catalog"


def test_pipeline_and_boundary_content_survive_packaging(tmp_path):
    _, source, _, _ = pipeline_bundle(tmp_path)
    write_asset_views(load_knowledge_assets(source))
    output = tmp_path / "delivery"
    report = delivery.package_catalog_delivery(source, output)
    assert (output / "graph/pipelines/pipe.json").is_file()
    original, delivered = load_knowledge_assets(source), load_knowledge_assets(output)
    assert original.pipeline_subgraphs == delivered.pipeline_subgraphs
    assert report["input_content_fingerprint"] == report["output_content_fingerprint"]
