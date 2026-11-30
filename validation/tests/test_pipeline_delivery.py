"""New dispatches preserve local identities, read proof and exact producer scope."""
import pytest
import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.processing_contracts import compute_plan_id
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.shard_assembly import Assembly, run_assembly
from plugins.db_kb.shard_task_pack import make_pack, pack_input, serve_units
from test_db_kb_processing_compiler import _reseal_plan
from test_pipeline_compiler import pipeline_bundle
from test_shard_assembly import _replies, handoff


@pytest.fixture
def pipeline_dispatch(tmp_path):
    bundle, catalog, plan, ref = pipeline_bundle(tmp_path)
    node_path = catalog / "graph/nodes.yaml"
    nodes = yaml.safe_load(node_path.read_text(encoding="utf-8"))
    for node in nodes["nodes"]:
        if node["node_id"] != "pipe":
            node["object"] = {"type": "table", "fully_qualified_name": "ops." + node["node_id"]}
    node_path.write_text(yaml.safe_dump(nodes), encoding="utf-8")
    edge_path = catalog / "graph/edges.yaml"
    edges = yaml.safe_load(edge_path.read_text(encoding="utf-8"))
    edges["edges"] = [row for row in edges["edges"] if row["edge_id"] != "load"]
    edge_path.write_text(yaml.safe_dump(edges), encoding="utf-8")
    plan["ownership"]["edges"].pop("load")
    plan["tasks"][0]["owned_edge_ids"].remove("load")
    index_path = catalog / "sources/processing/index.json"
    index = read_json(index_path)
    index.setdefault("document_manifest", {"paths": {}})
    write_json(index_path, index)
    units = {unit["unit_id"]: unit for unit in index["units"]}
    for task in plan["tasks"]:
        task["readonly_node_ids"] = sorted(set(plan["ownership"]["nodes"]) - set(task["owned_node_ids"]))
        task["readonly_text_ids"] = sorted(set(plan["ownership"]["texts"]) - set(task["owned_text_ids"]))
        task["owned_tables"] = ["ops." + nid for nid in task["owned_node_ids"] if nid != "pipe"]
        task["candidate_evidence_unit_ids"] = sorted(units)
        task["workload"] = {"evidence_chars": sum(u["char_count"] for u in units.values())}
    _reseal_plan(bundle, catalog, plan)
    pack = tmp_path / "dispatch"
    make_pack(bundle, pack)
    return bundle, pack, ref, units


def replies_for(pack, uid):
    result = []
    for sid in ("main", "other"):
        reply = read_json(pack / "tasks" / sid / "return.template.json")
        for row in reply["nodes"] + reply["texts"]:
            row.update(status="observed", evidence=[uid])
        for rows in reply["pipeline_details"].values():
            for lid, row in rows.items():
                if row["status"] == "TODO":
                    row.update(status="observed", evidence=[uid], semantic={"summary": "Copies identifiers"})
        result.append(reply)
    return result


def test_pipeline_dispatch_compile_and_separate_structure_coverage(pipeline_dispatch, tmp_path):
    bundle, pack, ref, units = pipeline_dispatch
    run = Assembly(pack)
    main, other = replies_for(pack, ref["unit_id"])
    assert main["schema_version"] == "shard-delivery/3"
    assert set(main["pipeline_details"]["pipe"]) == {"input", "output", "step"}
    assert all(not row["evidence"] for row in main["edges"])
    context = read_json(pack / "tasks/main/context.json")
    assert context["classification"]["owned_tables"] == 1
    assert context["classification"]["owned_pipelines"] == 1
    assert {item["kind"] for item in context["work_items"]} >= {
        "pipeline", "pipeline_step", "pipeline_instance", "pipeline_connection"}
    with pytest.raises(ValueError, match="not been served"):
        run.validate(main)
    for sid in ("main", "other"):
        serve_units(pack, sid, [ref["unit_id"]])
    report = run.assemble([main, other])
    assert report == run.assemble([other, main, main])
    assert not report["exceptions"]
    assert report["pipeline_work"]["structural_edge_ids"] == ["pin", "pout"]
    assert report["observed_owner_edges_without_semantics"] == []
    files = []
    for reply in (main, other):
        path = pack / "returns" / (reply["shard_id"] + ".json")
        write_json(path, reply)
        files.append(path)
    output = tmp_path / "assembled"
    run_assembly(pack, files, output)
    loaded = load_knowledge_assets(output / "catalog")
    assert loaded.pipeline_subgraphs["pipe"]["records"]["step"]["semantic"]["summary"] == "Copies identifiers"


@pytest.mark.parametrize("case,match", [
    ("downgrade", "shard-delivery/3"), ("missing", "coverage mismatch"),
    ("owner", "ownership coverage"), ("readonly", "readonly_unchecked"),
    ("structure_semantic", "structural"), ("unread_step", "read evidence"), ("wrong_version", "own source version"),
])
def test_pipeline_contract_cannot_downgrade_or_bypass_work(pipeline_dispatch, case, match):
    _, pack, ref, units = pipeline_dispatch
    run = Assembly(pack)
    main, _ = replies_for(pack, ref["unit_id"])
    serve_units(pack, "main", [ref["unit_id"]])
    if case == "downgrade":
        main["schema_version"] = "shard-delivery/2"
    elif case == "missing":
        main["pipeline_details"]["pipe"].pop("input")
    elif case == "owner":
        main["pipeline_details"]["raw"] = {}
    elif case == "readonly":
        main["pipeline_details"]["pipe"]["step"].update(status="readonly_unchecked", semantic={})
    elif case == "structure_semantic":
        main["edges"][0]["semantic"] = {"summary": "Invented independent edge task"}
    elif case == "unread_step":
        main["pipeline_details"]["pipe"]["step"]["evidence"] = []
    elif case == "wrong_version":
        uid = next(uid for uid, unit in units.items() if unit["source_version_id"] != ref["source_version_id"])
        serve_units(pack, "main", [uid])
        main["pipeline_details"]["pipe"]["step"]["evidence"] = [uid]
    with pytest.raises(ValueError, match=match):
        run.validate(main)


def test_local_shortfall_and_macro_path_do_not_close_producer_gap(pipeline_dispatch):
    _, pack, ref, units = pipeline_dispatch
    main, other = replies_for(pack, ref["unit_id"])
    for sid in ("main", "other"):
        serve_units(pack, sid, [ref["unit_id"]])
    main["boundaries"] = [{"kind": "internal_input", "node_id": "result", "expected_upstream_id": "raw",
                           "evidence": [], "detail": "Need the actual producer path"}]
    main["pipeline_details"]["pipe"]["step"].update(status="insufficient", semantic={},
                                                     detail="Need the source expression", evidence=[])
    run = Assembly(pack)
    pending = run.assemble([main, other])
    assert {item["code"] for item in pending["exceptions"]} == {"missing_producer", "insufficient_pipeline_evidence"}
    item = next(item for item in pending["exceptions"] if item["code"] == "insufficient_pipeline_evidence")
    assert item["local_id"] == "step" and item["locations"]["files"][0]["original_filename"] == "job.sql"
    main["pipeline_details"]["pipe"]["step"].update(status="observed", evidence=[ref["unit_id"]],
                                                     semantic={"summary": "Copies identifiers"})
    complete = run.assemble([main, other])
    assert not complete["exceptions"] and complete["boundaries"][0]["status"] == "explained"
    main["boundaries"][0]["source_version_id"] = next(unit["source_version_id"] for unit in units.values()
                                                       if unit["source_version_id"] != ref["source_version_id"])
    scoped = run.assemble([main, other])
    assert scoped["boundaries"][0]["status"] == "pending"
    assert scoped["exceptions"][0]["code"] == "missing_producer"


def test_pipeline_node_hold_also_holds_local_semantics(pipeline_dispatch):
    _, pack, ref, _ = pipeline_dispatch
    main, other = replies_for(pack, ref["unit_id"])
    for sid in ("main", "other"):
        serve_units(pack, sid, [ref["unit_id"]])
    main["boundaries"] = [{"kind": "uncertain", "node_id": "pipe", "evidence": [ref["unit_id"]],
                           "detail": "Review the version scope", "hold_assets": [{"kind": "nodes", "id": "pipe"}]}]
    report = Assembly(pack).assemble([main, other])
    assert not any(patch["pipeline_details"] for patch in report["patches"])


def test_new_pack_format_cannot_be_downgraded(pipeline_dispatch, tmp_path):
    manifest = read_json(tmp_path / "dispatch/manifest.json")
    manifest["format"] = "shard-delivery/2"
    write_json(tmp_path / "dispatch/manifest.json", manifest)
    with pytest.raises(ValueError, match="frozen plan version"):
        pack_input(tmp_path / "dispatch")


@pytest.mark.parametrize("version", ["shard-delivery/1", "shard-delivery/2"])
def test_old_plan_dispatch_still_replays_delivery_one_and_two(handoff, tmp_path, version):
    _, units, _ = handoff
    bundle = tmp_path / "bundle"
    plan = read_json(bundle / "processing_plan.json")
    plan["schema_version"] = "1.0"
    plan["plan_id"] = compute_plan_id(plan)
    write_json(bundle / "processing_plan.json", plan)
    pack = tmp_path / "legacy_dispatch"
    make_pack(bundle, pack)
    manifest = read_json(pack / "manifest.json")
    manifest["format"] = version
    write_json(pack / "manifest.json", manifest)
    replies = _replies(pack, units)
    for reply in replies:
        reply["schema_version"] = version
        assert "pipeline_details" not in reply
        serve_units(pack, reply["shard_id"], list(units))
    report = Assembly(pack).assemble(replies)
    assert not report["exceptions"] and {p["schema_version"] for p in report["patches"]} == {"1.0"}


@pytest.mark.parametrize("statement,status", [
    ("INSERT INTO ops.config VALUES (1);", "manual_table_init"),
    ("INSERT INTO ops.config SELECT 1;", "pending"),
])
def test_manual_initialization_allows_values_but_retains_transform_conflict(tmp_path, statement, status):
    source, bundle, pack = (tmp_path / name for name in ("source", "bundle", "dispatch"))
    source.mkdir()
    (source / "configuration.sql").write_text("CREATE TABLE ops.config (id INT);\n" + statement, encoding="utf-8")
    prepare_asset_processing(source, bundle, document_bindings={})
    make_pack(bundle, pack)
    run = Assembly(pack)
    nid, = run.node_names["ops.config"]
    sid = run.plan["ownership"]["nodes"][nid]
    uid, = run.direct_writes[nid]
    serve_units(pack, sid, [uid])
    reply = run.frozen.template(sid)
    for row in reply["nodes"] + reply["edges"] + reply["texts"]:
        row.update(status="observed", evidence=[uid])
    reply["boundaries"] = [{"kind": "external_source", "node_id": nid,
                            "detail": "The operator initializes this configuration once",
                            "producer_kind": "manual_table_init", "producer_name": "operator",
                            "action": "One-time table initialization", "evidence": [uid]}]
    report = run.assemble([reply], partial=True)
    assert report["boundaries"][0]["status"] == status
    if status == "pending":
        assert report["exceptions"][0]["code"] == "producer_evidence_conflict"


def test_runtime_parameter_is_versioned_and_not_a_table_producer(pipeline_dispatch):
    _, pack, ref, _ = pipeline_dispatch
    main, other = replies_for(pack, ref["unit_id"])
    for sid in ("main", "other"):
        serve_units(pack, sid, [ref["unit_id"]])
    boundary = {"kind": "uncertain", "node_id": "pipe", "local_id": "step",
                "source_version_id": ref["source_version_id"], "producer_kind": "manual_runtime_param",
                "producer_name": "operator", "action": "Set the cutoff before execution",
                "detail": "This version reads an operator supplied cutoff", "evidence": [ref["unit_id"]]}
    main["boundaries"] = [boundary]
    run = Assembly(pack)
    report = run.assemble([main, other])
    assert report["boundaries"][0]["status"] == "manual_runtime_param" and not report["exceptions"]
    boundary["local_id"] = "input"
    with pytest.raises(ValueError, match="requires a step"):
        run.validate(main)


def test_pipeline_verified_conflict_keeps_its_owner_and_original_location(pipeline_dispatch, tmp_path):
    bundle, _, ref, _ = pipeline_dispatch
    catalog = bundle / "candidate_catalog"
    graph_path = catalog / "graph/pipelines/pipe.json"
    graph = read_json(graph_path)
    graph["records"]["step"]["semantic"] = {"summary": "Reviewed explanation", "basis": "verified", "evidence": [ref]}
    write_json(graph_path, graph)
    plan = read_json(bundle / "processing_plan.json")
    _reseal_plan(bundle, catalog, plan)
    pack = tmp_path / "verified_dispatch"
    make_pack(bundle, pack)
    files = []
    for reply in replies_for(pack, ref["unit_id"]):
        serve_units(pack, reply["shard_id"], [ref["unit_id"]])
        path = pack / "returns" / (reply["shard_id"] + ".json")
        write_json(path, reply)
        files.append(path)
    output = tmp_path / "verified_output"
    run_assembly(pack, files, output)
    conflicts = [item for item in read_json(output / "assembly.json")["exceptions"] if item["code"] == "verified_conflict"]
    assert conflicts and all(item["owner"] == "main" for item in conflicts)
    assert {item["original_filename"] for conflict in conflicts for item in conflict["locations"]["files"]} == {"job.sql"}

