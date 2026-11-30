"""Manual session handoff through the real planner, evidence reader, M3 and loader."""
from copy import deepcopy

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import compute_plan_id
from plugins.db_kb.shard_assembly import Assembly, pack_status, run_assembly
from plugins.db_kb.shard_task_pack import make_pack, serve_units


@pytest.fixture
def handoff(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "load.sql").write_text("CREATE TABLE ops.a (id INT);\nCREATE TABLE ops.b (id INT);\n"
                                     "INSERT INTO ops.b SELECT id FROM ops.a;\n", encoding="utf-8")
    for name, text in (("before.md", "# Timing\nops.a feeds ops.b\n# Keys\nKeep id\n"),
                       ("after.md", "# Timing\nops.a feeds ops.b daily\n" + "daily " * 2100)):
        (source / name).write_text(text, encoding="utf-8")
    for folder in ("one", "two"):
        (source / folder).mkdir()
        (source / folder / "names.md").write_text("Same bytes, separate originals.", encoding="utf-8")
        (source / folder / "lookup.sql").write_text("SELECT * FROM ops.a;", encoding="utf-8")
    bundle, pack = tmp_path / "bundle", tmp_path / "pack"
    bindings = {p: {"doc_ref": "timing", "title": "Timing"} for p in ("before.md", "after.md")}
    prepare_asset_processing(source, bundle, document_bindings=bindings)
    plan = read_json(bundle / "processing_plan.json")
    index = read_json(bundle / plan["evidence_manifest"])
    units = {u["unit_id"]: u for u in index["units"]}
    assets = load_knowledge_assets(bundle / "candidate_catalog")
    by_name = {n.raw["object"]["fully_qualified_name"]: nid for nid, n in assets.nodes.items()}
    # Freeze exactly two participants irrespective of the clustering tie-break.
    tasks = []
    for sid, owned, other in (("A", "ops.a", "ops.b"), ("B", "ops.b", "ops.a")):
        tasks.append({"shard_id": sid, "kind": "tables", "owned_node_ids": [by_name[owned]],
                      "readonly_node_ids": [by_name[other]], "owned_edge_ids": sorted(assets.edges) if sid == "B" else [],
                      "owned_text_ids": sorted(assets.texts) if sid == "A" else [],
                      "readonly_text_ids": sorted(assets.texts) if sid == "B" else [],
                      "owned_tables": [owned], "candidate_evidence_unit_ids": sorted(units)})
    plan["tasks"] = tasks
    plan["ownership"] = {kind: {target: t["shard_id"] for t in tasks for target in t[key]} for kind, key in
                         (("nodes", "owned_node_ids"), ("edges", "owned_edge_ids"), ("texts", "owned_text_ids"))}
    plan["plan_id"] = compute_plan_id(plan)
    write_json(bundle / "processing_plan.json", plan)
    make_pack(bundle, pack)
    return pack, units, by_name


def _replies(pack, units):
    replies = []
    for sid in ("A", "B"):
        reply = read_json(pack / "tasks" / sid / "return.template.json")
        for row in reply["nodes"] + reply["edges"] + reply["texts"]:
            row.update(status="observed", evidence=[next(iter(units))])
        replies.append(reply)
    return replies


def test_core_dispatch_keeps_deferred_assets_readonly_through_compile(handoff, tmp_path):
    full, units, names = handoff
    bundle = tmp_path / "bundle"
    plan = read_json(bundle / "processing_plan.json")
    for task in plan["tasks"]:
        task["core_node_ids"] = [names["ops.b"]] if task["shard_id"] == "B" else []
    plan["plan_id"] = compute_plan_id(plan)
    write_json(bundle / "processing_plan.json", plan)
    pack = tmp_path / "core_dispatch"
    make_pack(bundle, pack, scope="core")
    status = pack_status(pack, validate=True)
    assert status["expected_shards"] == 1 and set(status["tasks"]) == {"B"}
    assert status["deferred_shards"] == ["A"] and not (pack / "tasks/A").exists()
    assert read_json(pack / "deferred_tasks.json")["tasks"]["A"]["owned_node_ids"] == [names["ops.a"]]
    uid = next(uid for uid, unit in units.items() if unit["rel_path"] == "before.md")
    with pytest.raises(ValueError, match="Unknown shard"):
        serve_units(pack, "A", [uid])
    run = Assembly(pack)
    with pytest.raises(ValueError, match="dispatch scope"):
        run.validate({**_replies(full, units)[0], "plan_id": plan["plan_id"]})

    reply = read_json(pack / "tasks/B/return.template.json")
    serve_units(pack, "B", [uid])
    for row in reply["nodes"] + reply["edges"]:
        row.update(status="observed", evidence=[uid])
    reply["documents"] = [{"source_name": "before.md", "unit_id": uid, "scope": "", "claim_key": "timing",
                           "statement": "Keep for its owner", "basis": "direct", "links": []}]
    file = pack / "returns/B.json"
    write_json(file, reply)
    output = tmp_path / "core_catalog"
    run_assembly(pack, [file], output)
    report = read_json(output / "assembly.json")
    assert report["missing_shards"] == [] and report["deferred_shards"] == ["A"]
    assert [p["shard_id"] for p in report["patches"]] == ["B"]
    item, = report["contributions"]
    assert item["deferred_owner"] == "A" and item["document"]["unit_id"] == uid
    compiled = load_knowledge_assets(output / "catalog")
    assert compiled.texts[item["text_id"]].raw == run.assets.texts[item["text_id"]].raw
    manifest = read_json(pack / "manifest.json")
    manifest["tasks"].clear()
    write_json(pack / "manifest.json", manifest)
    with pytest.raises(ValueError, match="frozen dispatch scope"):
        pack_status(pack)


def test_global_assembly_real_owner_patch_reload_order_and_replay(handoff, tmp_path):
    pack, units, names = handoff
    replies = _replies(pack, units)
    path = "before.md"
    uids = [uid for uid, u in units.items() if u["rel_path"] == path]
    assert len(uids) >= 2
    for i, reply in enumerate(replies):
        serve_units(pack, reply["shard_id"], list(units))
        reply["documents"] = [{"source_name": path, "unit_id": uids[i], "scope": "", "claim_key": f"q{i}",
                               "statement": f"Finding {i}", "basis": "direct", "links": [
            {"target_type": "field", "target_id": names["ops.b"] + "#field.id", "role": "describes"}]}]
    run = Assembly(pack)
    report = run.assemble(replies)
    assert not report["exceptions"] and not report["missing_shards"]
    assert report == run.assemble(replies[::-1]) == run.assemble([*replies, replies[0]])
    assert len(report["contributions"]) == 2
    paths = []
    for reply in replies:
        p = pack / "returns" / (reply["shard_id"] + ".json")
        write_json(p, reply)
        paths.append(p)
    out = tmp_path / "assembled"
    run_assembly(pack, paths, out)
    compiled = load_knowledge_assets(out / "catalog")
    doc = run.frozen.documents[path]
    assert doc["text_id"] == run.frozen.documents["after.md"]["text_id"] and doc["versions"] != run.frozen.documents["after.md"]["versions"]
    assert len(compiled.texts[doc["text_id"]].raw["claims"]) == 2
    field_links = compiled.node_detail(names["ops.b"])["blocks"]["mounts"]["field_links"]["id"]
    assert doc["text_id"] in {link["text_id"] for link in field_links}
    with pytest.raises(ValueError, match="Missing shard"):
        run_assembly(pack, paths[:1], tmp_path / "incomplete")
    assert not (tmp_path / "incomplete").exists()


def test_read_scope_coverage_conflicts_and_locatable_issues(handoff):
    pack, units, names = handoff
    run = Assembly(pack)
    a, b = _replies(pack, units)
    with pytest.raises(ValueError, match="not been served"):
        run.validate(a)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    invalid = deepcopy(a)
    invalid["nodes"][0]["node_id"] = "unknown"
    with pytest.raises(ValueError, match="coverage mismatch"):
        run.validate(invalid)
    invalid = deepcopy(a)
    next(r for r in invalid["nodes"] if r["node_id"] == names["ops.b"])["semantic"]["title"] = "Other"
    with pytest.raises(ValueError, match="readonly"):
        run.validate(invalid)
    invalid = deepcopy(a)
    invalid["boundaries"] = [{"kind": "uncertain", "detail": "No way to locate me", "evidence": []}]
    with pytest.raises(ValueError, match="anchor"):
        run.validate(invalid)
    uid = next(uid for uid, u in units.items() if u["rel_path"] == "before.md")
    a["boundaries"] = [{"kind": "internal_input", "node_id": names["ops.a"], "detail": "Missing producer", "evidence": []},
                       {"kind": "uncertain", "detail": "Unspecified cutoff", "evidence": [uid]}]
    for sid, reply in (("A", a), ("B", b)):
        reply["documents"] = [{"source_name": "before.md", "unit_id": uid, "scope": "in force", "claim_key": "cutoff",
                               "statement": sid, "basis": "direct", "links": []}]
    duplicate = next(uid for uid, u in units.items() if "one/names.md" in u["rel_paths"])
    a["documents"].append({**a["documents"][0], "unit_id": duplicate, "source_name": "names.md"})
    report = run.assemble([a, b])
    issues = {i["code"]: i for i in report["exceptions"]}
    assert issues.keys() == {"claim_conflict", "ambiguous_document", "missing_producer", "uncertain_boundary"}
    assert issues["missing_producer"]["locations"]["tables"][0]["table_name"] == "ops.a"
    assert names["ops.b"] in issues["missing_producer"]["downstream_predecessors"]
    loc = issues["uncertain_boundary"]["locations"]["files"][0]
    assert loc["original_filename"] == "before.md" and loc["original_path"] and loc["locator"]
    assert all("issue_id" in d for d in report["contributions"])
    with pytest.raises(ValueError, match="explicit revision"):
        run.assemble([a, {**a, "documents": []}, b])


def test_full_dispatch_notes_are_free_text_and_never_compiled(handoff):
    pack, units, names = handoff
    dispatch = read_json(pack / "manifest.json")
    assert len(dispatch["tasks"]) == 2 and (pack / "TASKS.md").is_file()
    run = Assembly(pack)
    a, b = _replies(pack, units)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    before = run.assemble([a, b])
    (pack / "notes" / "A.md").write_text("这里的分片边界看不清。\n原始脚本还需复核。", encoding="utf-8")
    assert set(before["observed_owner_edges_without_semantics"]) == set(run.assets.edges)
    write_json(pack / "returns" / "A.json", a)
    write_json(pack / "reviews" / "A.json", {"plan_id": dispatch["plan_id"], "shard_id": "A",
               "verdict": "待判断", "reason": "Review the shared input", "related_shards": ["B"]})
    status = pack_status(pack, validate=True)
    assert status["tasks"]["A"]["iteration_note"] == "notes/A.md"
    assert status["tasks"]["B"]["status"] == "missing" and status["tasks"]["A"]["status"] == "validated"
    assert sum(c["total"] for c in status["categories"].values()) == 2
    assert before == run.assemble([b, a])
    # An observed producer of a different input does not resolve an unspecified boundary.
    held = next(r for r in b["nodes"] if r["node_id"] == names["ops.b"])
    held["semantic"] = {"title": "Dependent"}
    b["boundaries"].append({"kind": "internal_input", "node_id": names["ops.b"], "detail": "Unidentified input",
                            "evidence": [], "hold_assets": [{"kind": "nodes", "id": names["ops.b"]}]})
    report = run.assemble([a, b])
    assert report["exceptions"][0]["code"] == "unconfirmed_producer"
    assert not any(p["nodes_semantic"] for p in report["patches"])
    b["boundaries"][0]["expected_upstream_id"] = names["ops.a"]
    report = run.assemble([a, b])
    assert not report["exceptions"] and report["boundaries"][0]["status"] == "explained"
    assert any(p["nodes_semantic"] for p in report["patches"])


def test_paged_read_requires_all_pages_before_citation(handoff):
    pack, units, _ = handoff
    uid = next(uid for uid, unit in units.items() if unit["char_count"] > 12000)
    first, = serve_units(pack, "A", [uid], page=1)
    assert len(first["text"]) == 12000 and not (pack / "reads" / "A" / f"{uid}.json").exists()
    for page in range(2, first["pages"] + 1):
        serve_units(pack, "A", [uid], page=page)
    assert (pack / "reads" / "A" / f"{uid}.json").is_file()


def test_exact_sql_occurrences_and_cited_page_range(handoff, tmp_path):
    pack, units, _ = handoff
    run = Assembly(pack)
    sql = next(u for u in units.values() if "one/lookup.sql" in u["rel_paths"])
    resolve = lambda path: run.document_candidates({"source_name": path, "unit_id": sql["unit_id"]})
    assert len(resolve("lookup.sql")) == 2
    assert len(resolve("one/lookup.sql")) == len(resolve("two/lookup.sql")) == 1
    assert resolve("one/lookup.sql") != resolve("two/lookup.sql")

    uid = next(uid for uid, u in units.items() if u["char_count"] > 12000)
    serve_units(pack, "A", [uid], page=1)
    a, _ = _replies(pack, units)
    from plugins.db_kb.shard_reads import serve_ranges
    request = {"unit_id": uid, "char_range": [3, 30]}
    citation = serve_ranges(pack, "A", [request])[0]["citation"]
    assert citation == request
    for row in a["nodes"] + a["edges"] + a["texts"]:
        row["evidence"] = [citation]
    doc = {"source_name": "after.md", "unit_id": uid, "char_range": [11900, 12001], "scope": "",
           "claim_key": "timing", "statement": "daily", "basis": "direct", "links": []}
    a["documents"] = [doc]
    with pytest.raises(ValueError, match="range has not been served"):
        run.validate(a)
    del doc["char_range"]
    with pytest.raises(ValueError, match=r"Recorded .*\[0, 12000\].*documents"):
        run.validate(a)
    doc["char_range"] = [1, 30]
    p = pack / "returns/A.json"
    write_json(p, a)
    out = tmp_path / "range"
    run_assembly(pack, [p], out, preview=True)
    patch = read_json(out / "assembly.json")["patches"][0]
    assert patch["texts_draft"][0]["claims"][0]["evidence"][0]["char_range"] == [1, 30]


def test_owner_gaps_disputes_and_named_upstreams(handoff):
    pack, units, names = handoff
    run = Assembly(pack)
    a, b = _replies(pack, units)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    uid = next(iter(units))
    owner = next(r for r in a["nodes"] if r["node_id"] == names["ops.a"])
    owner.update(status="insufficient", detail="No owner proof")
    readonly = next(r for r in a["nodes"] if r["node_id"] == names["ops.b"])
    readonly.update(status="readonly_unchecked", evidence=[])
    a["edges"][0].update(status="disputed", detail="This link contradicts the cited step")
    eid = a["edges"][0]["edge_id"]
    b["edges"][0]["semantic"] = {"title": "must be held"}
    b["boundaries"] = [{"kind": "external_source", "detail": "ops.a is outside my shard",
                        "node_id": names["ops.b"], "evidence": [uid]},
                       {"kind": "external_source", "detail": "The model platform writes the score file",
                        "node_id": names["ops.a"], "evidence": [uid],
                        "producer_name": "model platform", "producer_kind": "external_platform"}]
    report = run.assemble([a, b])
    codes = {e["code"]: e for e in report["exceptions"]}
    assert set(codes) == {"insufficient_evidence", "disputed_edge", "registered_upstream"}
    assert codes["registered_upstream"]["registered_upstream_owners"] == {names["ops.a"]: "A"}
    assert codes["insufficient_evidence"]["observed_elsewhere"]
    assert all(eid not in p["edges_semantic"] for p in report["patches"])
    assert "external_platform" in {r["status"] for r in report["boundaries"]}
    owner.update(status="readonly_unchecked", evidence=[])
    with pytest.raises(ValueError, match="readonly"):
        run.validate(a)


def test_reviewed_boundary_and_rankings_with_distinct_subjects(handoff):
    pack, units, names = handoff
    run = Assembly(pack)
    a, b = _replies(pack, units)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    uid = next(uid for uid, u in units.items() if u["rel_path"] == "before.md")
    for reply, node, rule in ((a, names["ops.a"], "weighted ranks"), (b, names["ops.b"], "total score")):
        subject = {"target_type": "field", "target_id": node + "#field.id"}
        reply["documents"] = [{"source_name": "before.md", "unit_id": uid, "scope": "", "claim_key": "rank_0",
                               "statement": rule, "basis": "direct", "subject": subject,
                               "links": [{**subject, "role": "describes"}]}]
    b["boundaries"] = [{"kind": "external_source", "node_id": names["ops.a"], "detail": "Source unknown",
                        "evidence": [uid], "hold_assets": [{"kind": "nodes", "id": names["ops.a"]}]}]
    a["boundaries"] = deepcopy(b["boundaries"])
    owner = next(r for r in a["nodes"] if r["node_id"] == names["ops.a"])
    owner["semantic"] = {"title": "Score"}
    offline = run.assemble([a, b])
    assert len({x["claim_id"] for x in offline["contributions"]}) == 2
    problem, = offline["exceptions"]
    assert offline["boundaries"][0]["reporting_shards"] == ["A", "B"]
    review = {"plan_id": run.plan["plan_id"], "decisions": [
        {"issue_id": problem["issue_id"], "action": "confirm_external", "source": "operator handoff",
         "reviewer": "owner", "reason": "AI platform export"}]}
    assert not any(p["nodes_semantic"] for p in offline["patches"])
    answered = run.assemble([a, b], review=review)
    assert not answered["exceptions"] and answered["reviewed"][0]["issue"] == problem
    assert answered["contributions"] == offline["contributions"]
    assert names["ops.a"] in next(p for p in answered["patches"] if p["shard_id"] == "A")["nodes_semantic"]


def test_claim_cutoff_equivalence_and_scoped_offline_review(handoff, tmp_path):
    pack, units, _ = handoff
    run = Assembly(pack)
    a, b = _replies(pack, units)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    uid = next(uid for uid, u in units.items() if u["rel_path"] == "before.md")
    claim = {"source_name": "before.md", "unit_id": uid, "scope": "现行", "claim_key": "截止时点",
             "statement": "17:00 截止", "basis": "direct", "links": []}
    a["documents"] = [claim]
    b["documents"] = [{**claim, "scope": "当前有效", "claim_key": "结束时间", "statement": "下午五点截止"}]
    first = run.assemble([b, a])
    assert not first["exceptions"]
    assert len({c["claim_id"] for c in first["contributions"]}) == 1
    a["documents"][0]["assertion"] = {"question_id": "截止时点", "condition_id": "现行",
                                      "value_type": "time_of_day", "value": "17:00"}
    assert not run.assemble([a, b])["exceptions"]
    b["documents"][0]["statement"] = "18:00 截止"
    report = run.assemble([a, b])
    problem, = report["exceptions"]
    winner = next(c for c in problem["alternatives"] if c["shard_id"] == "A")["id"]
    assert all(not p["texts_draft"] for p in report["patches"])
    decision = {"issue_id": problem["issue_id"], "action": "select_contribution", "contribution_id": winner,
                "reviewer": "business owner", "source": "handoff note", "reason": "confirmed for this version"}
    review = {"plan_id": run.plan["plan_id"], "decisions": [decision]}
    paths = [pack / "returns/A.json", pack / "returns/B.json"]
    for path, reply in zip(paths, (a, b)):
        write_json(path, reply)
    out = tmp_path / "reviewed"
    run_assembly(pack, paths, out, review=review)
    reviewed = read_json(out / "assembly.json")
    assert not reviewed["exceptions"] and reviewed["reviewed"][0]["decision"] == decision
    assert reviewed["patches"][0]["texts_draft"][0]["claims"][0]["statement"] == "17:00 截止"
    with pytest.raises(ValueError, match="stale"):
        run.assemble([a, b], review={**review, "decisions": [{**decision, "issue_id": "stale"}]})
    b["documents"][0].update(source_name="after.md", unit_id=next(u for u in units if units[u]["rel_path"] == "after.md"))
    separate = run.assemble([a, b])
    assert not separate["exceptions"] and len({c["claim_id"] for c in separate["contributions"]}) == 2


def test_frozen_producer_annotations_stop_at_exact_table_and_preserve_contradiction(handoff, tmp_path):
    _, units, names = handoff
    bundle, pack = tmp_path / "bundle", tmp_path / "annotated"
    plan = read_json(bundle / "processing_plan.json")
    index = read_json(bundle / plan["evidence_manifest"])
    operator = {"statement": "Established from the handoff", "reviewer": "owner",
                "source": "handoff meeting", "originals": {"load.sql": index["source_files"]["load.sql"]}}
    plan["business_annotations"] = [
        {**operator, "annotation_id": "manual-A", "kind": "manual_configuration", "tables": ["ops.a"]},
        {**operator, "annotation_id": "external-A-other-schema", "kind": "external_producer", "tables": ["other.a"]},
        {**operator, "annotation_id": "external-B", "kind": "external_producer", "tables": ["ops.b"]}]
    plan["plan_id"] = compute_plan_id(plan)
    write_json(bundle / "processing_plan.json", plan)
    make_pack(bundle, pack)
    run = Assembly(pack)
    a, b = _replies(pack, units)
    for sid in ("A", "B"):
        serve_units(pack, sid, list(units))
    uid = next(iter(units))
    for reply, name in [(a, "ops.a"), (b, "ops.b")]:
        reply["boundaries"] = [{"kind": "internal_input", "node_id": names[name],
                                "detail": "Find the producer", "evidence": [uid]}]
    report = run.assemble([a, b])
    cases = {r["node_id"]: r for r in report["boundaries"]}
    assert cases[names["ops.a"]]["status"] == "manual_table_init"
    assert [n["annotation_id"] for n in cases[names["ops.a"]]["business_annotations"]] == ["manual-A"]
    issue, = report["exceptions"]
    assert issue["code"] == "producer_evidence_conflict"
    assert {f["original_filename"] for f in issue["locations"]["files"]} >= {"load.sql"}
    assert issue["producer_annotations"][0]["annotation_id"] == "external-B"


def test_catalog_prefix_on_writer_keeps_manual_producer_pending(tmp_path):
    source, bundle, pack = (tmp_path / name for name in ("source", "bundle", "pack"))
    source.mkdir()
    (source / "load.sql").write_text("CREATE TABLE ops.b (id INT);\nINSERT INTO hive.ops.b SELECT 1;", encoding="utf-8")
    prepare_asset_processing(source, bundle, document_bindings={})
    make_pack(bundle, pack)
    run = Assembly(pack)
    nid, = run.node_names["ops.b"]
    sid = run.plan["ownership"]["nodes"][nid]
    reply = run.frozen.template(sid)
    uid, = run.catalog_qualified_writes[nid]
    serve_units(pack, sid, [uid])
    for row in reply["nodes"] + reply["edges"] + reply["texts"]:
        row.update(status="observed", evidence=[uid])
    reply["boundaries"] = [{"kind": "external_source", "node_id": nid, "detail": "Manual file upload",
                            "producer_kind": "manual_data_transport", "producer_name": "operator",
                            "action": "Manual file upload", "evidence": [uid]}]
    result = run.assemble([reply], partial=True)
    assert result["boundaries"][0]["status"] == "pending"
    assert result["boundaries"][0]["possible_catalog_qualified_write_units"] == [uid]
