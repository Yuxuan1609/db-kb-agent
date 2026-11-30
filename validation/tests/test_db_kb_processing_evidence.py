"""Key-path checks for captured evidence, independent of live models or databases."""
from __future__ import annotations

import json
from pathlib import Path
import zipfile

import pytest
import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_evidence import (
    build_processing_evidence, read_processing_evidence, validate_evidence_ref,
)
from plugins.db_kb.probes import build_table_first_corpus_plan


def _material(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    sql = (
        "CREATE TABLE dw.result (id INT PRIMARY KEY, amount DECIMAL(10,2) NOT NULL);\n"
        "INSERT INTO dw.result SELECT src.id, src.amount FROM ods.source src;\n"
    )
    (source / "schema.sql").write_text(sql, encoding="utf-8")
    (source / "copies").mkdir()
    (source / "copies/schema.sql").write_text(sql, encoding="utf-8")
    (source / "guide.md").write_text(
        "# Output\ndw.result is the output.\n# Rules\n" + "detail " * 1600 + "last-evidence",
        encoding="utf-8",
    )
    (source / "unhandled.bin").write_bytes(b"opaque binary source")
    return source


def test_snapshot_sources_units_fields_and_script_assets_load(tmp_path):
    source = _material(tmp_path)
    before = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    catalog = tmp_path / "catalog"
    result = build_processing_evidence(
        source, catalog, corpus_plan=build_table_first_corpus_plan(source),
        node_ids_by_table={"dw.result": "result", "ods.source": "source"},
    )
    assert {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()} == before
    assert len(result["sources"]) == 3
    assert sum(len(item["occurrences"]) for item in result["occurrences"]) == 4
    assert {item["code"] for item in result["diagnostics"]} == {"unsupported_format"}
    fields = result["fields_by_table"]["dw.result"]
    assert [(f["field_id"], f["data_type"]) for f in fields] == [("id", "INT"), ("amount", "DECIMAL(10,2)")]
    assert fields[0]["role"] == "primary_key"
    assert all(f["nullable"] is False for f in fields)
    assert all(t["raw"]["evidence"] for t in result["script_texts"])
    assert all(v["validation"]["status"] == "unexecuted" for t in result["script_texts"] for v in t["raw"]["script_versions"])

    (catalog / "graph").mkdir()
    (catalog / "texts").mkdir()
    (catalog / "catalog.yaml").write_text("catalog_id: evidence-test\nformat_version: '0.2'\ndomains: {}\n", encoding="utf-8")
    (catalog / "graph/nodes.yaml").write_text(yaml.safe_dump({"nodes": [
        {"node_id": "result", "fields": fields}, {"node_id": "source", "fields": []},
    ]}), encoding="utf-8")
    (catalog / "graph/edges.yaml").write_text("edges: []\n", encoding="utf-8")
    for text in result["script_texts"] + result["text_assets"]:
        raw = text["raw"]
        (catalog / "texts" / (raw["text_id"] + ".md")).write_text(
            "---\n" + yaml.safe_dump(raw) + "---\n" + text["body"], encoding="utf-8",
        )
    assets = load_knowledge_assets(catalog)
    assert len(assets.source_versions) == 3
    assert len(assets.texts) == len(result["script_texts"]) + len(result["text_assets"])
    assert assets.metadata["domains"] == {}

    # Later source changes cannot alter a frozen task's reads.
    unit = next(u for u in result["units"] if u["kind"] == "document" and u["char_count"] > 10000)
    (source / "guide.md").write_text("changed after snapshot", encoding="utf-8")
    parts, offset = [], 0
    while offset is not None:
        response = read_processing_evidence(catalog, unit["unit_id"], offset=offset, max_chars=800)
        parts.append(response["text"])
        offset = response["next_offset"]
    assert "".join(parts).endswith("last-evidence")
    assert sum(map(len, parts)) == unit["char_count"]


def test_registered_locators_bounded_lines_and_tamper_detection(tmp_path):
    source = _material(tmp_path)
    catalog = tmp_path / "catalog"
    result = build_processing_evidence(source, catalog)
    unit = next(u for u in result["units"] if u["kind"] == "sql_statement")
    ref = {"source_version_id": unit["source_version_id"], "locator": unit["locator"], "unit_id": unit["unit_id"]}
    assert validate_evidence_ref(catalog, ref) == ref
    assert validate_evidence_ref(catalog, {"source_version_id": ref["source_version_id"], "locator": {"lines": [1, 2]}})
    for invalid in (
        {**ref, "unit_id": "unit_missing"},
        {"source_version_id": ref["source_version_id"], "locator": {"lines": [1, 99]}},
        {"source_version_id": "missing", "locator": {"lines": [1, 1]}},
    ):
        with pytest.raises(ValueError):
            validate_evidence_ref(catalog, invalid)
    source_record = next(s for s in result["sources"] if s["source_version_id"] == ref["source_version_id"])
    (catalog / source_record["snapshot_path"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash mismatch"):
        validate_evidence_ref(catalog, ref)


def test_office_natural_units_keep_full_text_and_registered_anchors(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "unreadable.xlsx").write_bytes(b"invalid office archive")
    with zipfile.ZipFile(source / "notes.docx", "w") as archive:
        archive.writestr("word/document.xml", (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            '<w:p><w:r><w:t>First paragraph</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Last paragraph</w:t></w:r></w:p>'
            '</w:body></w:document>'
        ))
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(source / "dictionary.xlsx", "w") as archive:
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{main_ns}" xmlns:r="{rel_ns}"><sheets><sheet name="Fields" r:id="rId1"/></sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships><Relationship Id="rId1" Type="{rel_ns}/worksheet" Target="worksheets/sheet9.xml"/></Relationships>')
        rows = "".join(f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>row-{i}</t></is></c></row>' for i in range(1, 51))
        archive.writestr("xl/worksheets/sheet9.xml", f'<worksheet xmlns="{main_ns}"><sheetData>{rows}</sheetData></worksheet>')
    catalog = tmp_path / "catalog"
    result = build_processing_evidence(source, catalog)
    assert len(result["units"]) == 2
    assert any(d["rel_path"] == "unreadable.xlsx" and d["code"] == "extraction_failed" for d in result["diagnostics"])
    for unit in result["units"]:
        ref = {"source_version_id": unit["source_version_id"], "locator": unit["locator"]}
        assert validate_evidence_ref(catalog, ref) == ref
        body = read_processing_evidence(catalog, unit["unit_id"])["text"]
        assert ("row-50" if unit["format"] == "xlsx" else "Last paragraph") in body
    assert json.loads((catalog / "sources/processing/index.json").read_text(encoding="utf-8"))["units"] == result["units"]
