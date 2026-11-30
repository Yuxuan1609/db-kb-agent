"""Material-specific result samples remain traceable without workbook row extraction."""
import hashlib
import json
from zipfile import ZipFile

import pytest

from plugins.db_kb import corpus_organizer, probes, processing_evidence
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_documents import validate_inherited_material_roles


def test_prepare_recovers_material_format_and_excludes_non_business_content(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "load").write_text("CREATE TABLE ops.primary_table (id INT);", encoding="utf8")
    (source / "old.SQL.BAK").write_text("CREATE TABLE ops.orphan (id INT);", encoding="utf8")
    (source / "legacy.csv").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"old excel")
    (source / "bad.xlsx").write_bytes(b"broken container")
    (source / "workflow.txt").write_text(
        "下载流程\nimport pandas as pd\nclient = MSAP(\n'account-example',\n'secret-example')\n"
        "sql = f'''select id from catalog.ai.external_top where month = '{period}' '''\n"
        "query = f'select id from ai.dynamic_{part}'\n"
        "note = 'select id from ai.not_a_query'\n--------\nprint('business output')", encoding="utf8")
    inline_json = json.dumps({"result": "inline-result-only" * 600})
    (source / "transfer.ipynb").write_text(json.dumps({"cells": [{"cell_type": "code", "source": [
        f"json_raw = '''{inline_json}'''\n", "query = 'select id from ops.primary_table'"],
        "outputs": [{"text": "saved-result-only"}]}]}), encoding="utf8")
    with ZipFile(source / "whitelist.csv", "w") as book:
        namespace = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        book.writestr("xl/workbook.xml", f'<workbook {namespace}><sheets><sheet name="Terms"/></sheets></workbook>')
        book.writestr("xl/worksheets/sheet1.xml", f'<worksheet {namespace}><sheetData><row>'
                      '<c t="inlineStr"><is><t>retained term</t></is></c></row></sheetData></worksheet>')
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle, document_bindings={})
    catalog = bundle / "candidate_catalog"
    index = json.loads((catalog / processing_evidence.INDEX_PATH).read_text("utf8"))
    inventory = index["material_inventory"]
    assert set(inventory) == {p.name for p in source.iterdir()}
    assert inventory["old.SQL.BAK"]["reason"] == "backup"
    assert "old.SQL.BAK" not in index["source_files"]
    assert inventory["bad.xlsx"]["status"] == "no_units"
    assert inventory["legacy.csv"]["status"] == "unsupported"
    assert inventory["load"]["detected_format"] == ".sql"
    assert inventory["transfer.ipynb"]["unit_count"] == 1
    notebook = next(u for u in index["units"] if u["rel_path"] == "transfer.ipynb")
    assert notebook["locator"]["inline_references"] == [
        {"variable": "json_raw", "lines": [1, 1], "kind": "json", "chars": len(inline_json)}]
    assert inventory["whitelist.csv"]["detected_format"] == ".xlsx"
    assert inventory["whitelist.csv"]["unit_count"] == 1
    assert inventory["workflow.txt"]["unit_count"] == 2
    assert all(u["kind"] == "document" for u in index["units"] if u["rel_path"] == "workflow.txt")
    tables = {n.raw["object"]["fully_qualified_name"] for n in load_knowledge_assets(catalog).nodes.values()}
    assert tables == {"ops.primary_table", "ai.external_top"}
    assert any(u["target_tables"] == ["ai.external_top"] for u in index["units"] if u["rel_path"] == "workflow.txt")
    views = [processing_evidence.read_processing_evidence(catalog, u["unit_id"])["text"] for u in index["units"]]
    views.extend([probes.read_source_document(source / "workflow.txt")["content"],
                  (bundle / "corpus_plan.json").read_text("utf8")])
    delivered = "\n".join(views)
    assert not any(raw in delivered for raw in ("secret-example", "account-example", "saved-result-only", "inline-result-only"))
    assert "ops.primary_table" in delivered and "retained term" in delivered
    assert probes.probe_source_directory(source)["excluded_backup_files"] == ["old.SQL.BAK"]
    first = probes.probe_source_directory(source, page_size=3)
    second = probes.probe_source_directory(source, page_size=3, offset=first["next_offset"])
    assert first["canonical_file_count"] == 6 and second["next_offset"] is None
    assert first["canonical_files"] + second["canonical_files"] == probes.probe_source_directory(source)["canonical_files"]


@pytest.mark.parametrize("name,body", [("old.sql.bak", "select 1"), ("downloader.txt", "import pandas as pd\n")])
def test_prior_primary_script_reclassified_as_excluded_or_python_requires_migration(tmp_path, name, body):
    from types import SimpleNamespace

    root = tmp_path / "prior"
    manifest = root / processing_evidence.INDEX_PATH
    manifest.parent.mkdir(parents=True)
    (root / name).write_text(body, encoding="utf8")
    manifest.write_text(json.dumps({"sources": [{"source_version_id": "v", "sha256": "abc", "snapshot_path": name}],
        "units": [{"kind": "sql_statement", "source_version_id": "v", "rel_path": name, "text_id": "legacy"}]}), encoding="utf8")
    with pytest.raises(ValueError, match="fresh candidate"):
        validate_inherited_material_roles(manifest, SimpleNamespace(texts={"legacy": object()}), {})


def test_review_results_separates_filename_hints_from_confirmed_roles(tmp_path):
    reference = tmp_path / "delivery" / "七月榜单.xlsx"
    reference.parent.mkdir()
    reference.write_bytes(b"opaque workbook")
    (tmp_path / "export_result.csv").write_bytes(b"records")
    (tmp_path / "字段字典.xlsx").write_bytes(b"business rules")
    key = reference.relative_to(tmp_path).as_posix()
    policy = {"metadata_only": {key: hashlib.sha256(reference.read_bytes()).hexdigest(), "old.xlsx": "0" * 64}}
    result = processing_evidence.review_result_files(tmp_path, policy)
    assert set(result["files"]) == {key, "export_result.csv"}
    assert result["files"][key]["status"] == "confirmed_reference"
    assert result["files"]["export_result.csv"]["status"] == "candidate"
    assert result["missing_policy_paths"] == ["old.xlsx"]
    reference.write_bytes(b"revised")
    assert processing_evidence.review_result_files(tmp_path, policy)["files"][key]["status"] == "version_changed"


def test_prepare_snapshots_result_samples_without_parsing_or_routing_them(tmp_path, monkeypatch):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "load.sql").write_text("CREATE TABLE ops.target (id INT);", encoding="utf-8")
    sample = b"example output workbook"
    digest = hashlib.sha256(sample).hexdigest()
    paths = ["first/report.xlsx", "copy/report.xlsx"]
    for rel in paths + ["dictionary/report.xlsx"]:
        path = source / rel
        path.parent.mkdir()
        path.write_bytes(sample if rel in paths else b"a different workbook")

    parsed_files = []
    def read_workbook(path, *, max_rows=None):
        parsed_files.append(path.read_bytes())
        return {"sheets": [{"sheet_name": "Fields", "sample_rows": [["id"]]}]}

    # There are three XLSX readers in the full pipeline (discovery, export, evidence).
    for module in (probes, corpus_organizer, processing_evidence):
        monkeypatch.setattr(module, "_read_xlsx_preview", read_workbook)
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle, document_bindings={},
                             material_policy={"metadata_only": dict.fromkeys(paths, digest)})
    catalog = bundle / "candidate_catalog"
    index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    assert set(parsed_files) == {b"a different workbook"}
    assert {unit["rel_path"] for unit in index["units"]} == {"dictionary/report.xlsx", "load.sql"}
    assert set(index["document_manifest"]["paths"]) == {"dictionary/report.xlsx"}
    assert set(index["metadata_only_materials"]) == set(paths)
    for entry in index["metadata_only_materials"].values():
        assert entry == {"source_version_id": "src_" + digest[:24], "sha256": digest, "byte_count": len(sample),
                         "role": "result_data", "processing": "metadata_only"}
    version = next(v for v in index["sources"] if v["sha256"] == digest)
    assert (catalog / version["snapshot_path"]).read_bytes() == sample
    occurrence = next(i for i in index["occurrences"] if i["source_version_id"] == version["source_version_id"])
    assert sorted(p["path"] for p in occurrence["occurrences"]) == sorted(paths)
    corpus = json.loads((bundle / "corpus_plan.json").read_text(encoding="utf-8"))
    assert not set(paths).intersection(d["rel_path"] for d in corpus["standalone_text_assets"] + corpus["document_routing"])


@pytest.mark.parametrize("path,expected_error", [
    ("report.xlsx", "source changed"), ("missing.xlsx", "missing from snapshot"),
])
def test_changed_or_missing_metadata_only_file_requires_reconfirmation(tmp_path, path, expected_error):
    source = tmp_path / "source"
    source.mkdir()
    (source / "report.xlsx").write_bytes(b"new result")
    bundle = tmp_path / "bundle"
    with pytest.raises(ValueError, match=expected_error):
        prepare_asset_processing(source, bundle, document_bindings={},
                                 material_policy={"metadata_only": {path: "0" * 64}})
    assert not bundle.exists()


@pytest.mark.parametrize("old_bindings", [None, {}], ids=["old-fragment-id", "document-id"])
def test_metadata_only_rejects_previous_primary_identity(tmp_path, old_bindings):
    source = tmp_path / "source"
    source.mkdir()
    (source / "load.sql").write_text("CREATE TABLE ops.target (id INT);", encoding="utf-8")
    material = source / "result.md"
    material.write_text("# Generated rows\nSample", encoding="utf-8")
    prior = tmp_path / "prior"
    prepare_asset_processing(source, prior, document_bindings=old_bindings)
    catalog = prior / "candidate_catalog"
    index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    text_id = next(u["text_id"] for u in index["units"] if u["rel_path"] == material.name)
    with pytest.raises(ValueError, match="inherited primary TextAssets") as err:
        prepare_asset_processing(source, tmp_path / "next", candidate_catalog=catalog, document_bindings={},
                                 material_policy={"metadata_only": {material.name: hashlib.sha256(material.read_bytes()).hexdigest()}})
    assert text_id in str(err.value) and material.name in str(err.value)
    assert text_id in load_knowledge_assets(catalog).texts and not (tmp_path / "next").exists()


def test_metadata_only_preserves_primary_with_another_binding_and_incidental_citation(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "load.sql").write_text("CREATE TABLE ops.target (id INT);", encoding="utf-8")
    result, dictionary = "result.md", "dictionary.md"
    for name in (result, dictionary):
        (source / name).write_text("# Fields\n" + name, encoding="utf-8")
    binding = {"doc_ref": "joint-document", "title": "Fields"}
    old = tmp_path / "old"
    prepare_asset_processing(source, old, document_bindings={result: binding, dictionary: binding})
    catalog = old / "candidate_catalog"
    old_index = json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))
    tid = old_index["document_manifest"]["paths"][result]["text_id"]
    unit = next(u for u in old_index["units"] if u["rel_path"] == result)
    # Another historical asset merely cites a result row as supporting evidence.
    (catalog / "texts/history.md").write_text(
        "---\ntext_id: history\nkind: knowledge\ntitle: Historical note\nevidence:\n"
        f"  - source_version_id: {unit['source_version_id']}\n"
        f"    locator: {json.dumps(unit['locator'])}\n---\nHistorical content", encoding="utf-8")
    new = tmp_path / "new"
    prepare_asset_processing(source, new, candidate_catalog=catalog, document_bindings={dictionary: binding},
                             material_policy={"metadata_only": {result: old_index["source_files"][result]}})
    inherited = load_knowledge_assets(new / "candidate_catalog")
    assert {tid, "history"} <= inherited.texts.keys()
    assert inherited.texts["history"].body.strip() == "Historical content"
