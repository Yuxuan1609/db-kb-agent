import json
import sys

import pytest

from plugins.db_kb.clustering_lab.contracts import file_hash, read_json
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.shard_materials import browse, main, sql_summary, write_material_index
from plugins.db_kb.shard_task_pack import FrozenTasks, make_pack


@pytest.fixture
def frozen_input(tmp_path):
    source = tmp_path / "source"
    for path in ("deliveryA", "deliveryB"):
        (source / path).mkdir(parents=True)
        (source / path / "sample.csv").write_text("name,balance\nsecret-row,99\n", encoding="utf-8")
    (source / "deliveryA/readme.md").write_text("# First\nExplanation\n# Second\nMore", encoding="utf-8")
    (source / "deliveryA/job.sql").write_text(
        "CREATE TABLE mart_ops.item (id INT);\n"
        "INSERT INTO edw_ops.item SELECT id FROM mart_ops.item;\n"
        "INSERT INTO mart_ops.month_202607 SELECT id FROM edw_ops.item; SELECT * FROM mart_ops.item;\n"
        "INSERT INTO mart_ops.other_{YYYYMM} SELECT id FROM edw_ops.item;\n",
        encoding="utf-8")
    (source / "deliveryB/report.sql").write_text(
        "INSERT INTO ops.report SELECT a.id FROM edw_ops.item a JOIN mart_ops.item b ON a.id=b.id;", encoding="utf-8")
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle, document_bindings={})
    return FrozenTasks(bundle)


def test_originals_then_slices_and_scoped_schema_fields(frozen_input, tmp_path):
    f = frozen_input
    nodes = {n.raw["object"]["fully_qualified_name"]: nid for nid, n in f.assets.nodes.items()}
    source, peer = nodes["mart_ops.item"], nodes["edw_ops.item"]
    csv = next(u for u in f.units.values() if u["format"] == "csv")
    # Byte-identical source registered at two paths can have two text identities.
    first, second = csv["text_ids"]
    docs = [tid for tid, t in f.assets.texts.items() if t.raw["kind"] == "knowledge" and tid not in (first, second)]
    sid = f.plan["ownership"]["nodes"][source]
    task = {"shard_id": sid, "owned_node_ids": [source], "readonly_node_ids": [peer],
            "owned_text_ids": [first], "readonly_text_ids": [second, *docs],
            "candidate_evidence_unit_ids": list(f.units),
            "schema_alignment": {"groups": [{"canonical_name": "mart_ops.item", "native_ids": [source, peer],
                                             "physical_names": ["mart_ops.item", "edw_ops.item"]}]}}
    write_material_index(tmp_path, f, task)
    index = read_json(tmp_path / "materials.json")
    summary = browse(index)
    assert summary["units"] == len(f.units)
    assert summary["candidate_chars"] == sum(u["char_count"] for u in f.units.values())
    assert summary["unique_source_bytes"] == sum(s["byte_count"] for s in f.sources.values())
    assert summary["by_format"]["csv"] == {"units": 1, "candidate_chars": csv["char_count"]}
    assert summary["by_text_role"]["shared"] == summary["by_format"]["csv"]
    assert sum(x["candidate_chars"] for x in summary["by_text_role"].values()) == summary["candidate_chars"]
    assert "secret-row" not in (tmp_path / "materials.json").read_text(encoding="utf-8")
    dirs = browse(index, path="deliveryA", kind="data")["originals"]
    assert len(dirs) == 1 and dirs[0]["original_paths"] == ["deliveryA/sample.csv"] and "units" not in dirs[0]
    assert browse(index, path="delivery")["originals"] == []
    file = browse(index, path="deliveryA/sample.csv")["originals"][0]
    assert [u["unit_id"] for u in file["units"]] == [csv["unit_id"]]
    assert browse(index, text_id=first)["text_asset"]["kind"] == "knowledge"
    matches = browse(index, table="EDW_OPS.ITEM", kind="ddl")
    assert matches["physical_tables"]["mart_ops.item"]["field_ids"] == ["id"]
    # This physical copy has its own unambiguous SELECT/JOIN references. Its
    # observed column is recovered without copying the other schema's DDL.
    assert matches["physical_tables"]["edw_ops.item"]["field_ids"] == ["id"]
    assert f.assets.nodes[peer].raw['fields'][0]['structural_origin'] == 'sql_observed'
    assert 'data_type' not in f.assets.nodes[peer].raw['fields'][0]
    assert matches["originals"][0]["units"][0]["ddl_tables"] == ["mart_ops.item"]
    month = browse(index, table="mart_ops.month_202607")
    assert month["originals"]
    assert not browse(index, table="mart_ops.month_202608")["originals"]


def test_sql_trace_absolute_lines_no_cross_statement_or_receipt(frozen_input):
    f = frozen_input
    context = {"evidence": {}}
    for uid, u in f.units.items():
        source = f.sources[u["source_version_id"]]
        context["evidence"][uid] = {**u, "snapshot_path": source["snapshot_path"], "sha256": source["sha256"]}
    sql = [u for u in f.units.values() if u["kind"] == "sql_statement"]
    single = next(u for u in sql if u["locator"]["statement_index"] == 2)
    report = sql_summary(f.catalog, single["unit_id"], context)
    assert report["statement"]["target_table"] == "edw_ops.item"
    assert report["static_writes"][0]["start_line"] == 2 and report["static_writes"][0]["reads"] == ["mart_ops.item"]
    shared = next(u for u in sql if u["locator"]["statement_index"] == 3)
    report = sql_summary(f.catalog, shared["unit_id"], context)
    assert report["statement"]["target_table"] == "mart_ops.month_{YYYYMM}"
    assert report["static_writes"][0]["physical_target"] == "mart_ops.month_202607"
    assert "SELECT * FROM mart_ops.item" not in (f.catalog / shared["text_path"]).read_text(encoding="utf-8")
    param = next(u for u in sql if u["locator"]["statement_index"] == 5)
    report = sql_summary(f.catalog, param["unit_id"], context)
    assert report["statement"]["target_table"] == "mart_ops.other_{YYYYMM}"
    assert report["static_writes"][0]["physical_target"] == "mart_ops.other_{YYYYMM}"
    with pytest.raises(ValueError, match="in this shard"):
        sql_summary(f.catalog, "unknown", context)
    with pytest.raises(ValueError, match="SQL evidence"):
        sql_summary(f.catalog, next(u["unit_id"] for u in f.units.values() if u["format"] == "csv"), context)
    (f.catalog / context["evidence"][single["unit_id"]]["text_path"]).write_text("Changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Frozen evidence changed"):
        sql_summary(f.catalog, single["unit_id"], context)


def test_cli_shows_result_metadata_outside_shard_scope(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "job.sql").write_text("CREATE TABLE ops.target (id INT);", encoding="utf-8")
    result = source / "out.csv"
    result.write_text("name,value\nprivate-row,7\n", encoding="utf-8")
    bundle, pack = tmp_path / "bundle", tmp_path / "pack"
    prepare_asset_processing(source, bundle, document_bindings={},
                            material_policy={"metadata_only": {"out.csv": file_hash(result)}})
    make_pack(bundle, pack)
    sid = next(iter(read_json(pack / "manifest.json")["tasks"]))

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["shard_materials", str(pack), sid, *args])
        main()
        return json.loads(capsys.readouterr().out)

    summary = invoke()
    assert "csv" not in summary["by_format"] and summary["package_result_data"]["paths"] == 1
    assert invoke("--kind", "data")["originals"] == []
    records = invoke("--kind", "result_data", "--path", "out.csv")["materials"]
    assert records["out.csv"] == {"processing": "metadata_only", "role": "result_data",
                                  "source_version_id": "src_" + file_hash(result)[:24], "sha256": file_hash(result),
                                  "byte_count": result.stat().st_size}
    index_path = pack / "tasks" / sid / "materials.json"
    assert "private-row" not in index_path.read_text(encoding="utf-8")
    sql_uid = next(iter(read_json(pack / "tasks" / sid / "context.json")["evidence"]))
    assert invoke("--sql", sql_uid)["statement"]["op_type"] == "CREATE_TABLE"
    assert not list((pack / "reads").glob("*/*.json"))
    index_path.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as rejected:
        invoke("--path", ".")
    assert rejected.value.code == 1
