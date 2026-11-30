from copy import deepcopy
import json

from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge, TextAsset
from plugins.db_kb.processing_planner import build_processing_tasks


def assets_for(tmp_path, node_ids, lineage=(), associations=(), texts=()):
    nodes = {nid: DataObjectNode({"node_id": nid, "object": {"fully_qualified_name": "dw." + nid},
                                 "fields": [{"field_id": "id", "name": "id"}]}) for nid in node_ids}
    edges = {f"e{i}": ObjectRelationEdge({"edge_id": f"e{i}", "kind": "lineage",
                                          "from_node_id": a, "to_node_id": b})
             for i, (a, b) in enumerate(lineage)}
    edges.update({f"a{i}": ObjectRelationEdge({"edge_id": f"a{i}", "kind": "association", "node_ids": list(pair)})
                  for i, pair in enumerate(associations)})
    return KnowledgeAssets(tmp_path, {"kb_id": "synthetic", "domains": {}}, nodes, edges,
                           {tid: TextAsset({"text_id": tid, "title": tid, "kind": kind}, "") for tid, kind in texts},
                           {}, {}, {}, {}, {})


def unit(uid, text, tables=(), text_id=None):
    return {"unit_id": uid, "source_version_id": "source_1", "locator": {"line_start": 1, "line_end": 1},
            "rel_path": uid + ".sql", "kind": "sql_statement", "text": text, "text_path": uid + ".txt",
            "char_count": len(text), "target_tables": ["dw." + table for table in tables], "text_id": text_id}


def corpus(*groups):
    return {"table_clusters": [{"cluster_id": f"cluster_{i}", "core_produced_tables": ["dw." + n for n in group]}
                               for i, group in enumerate(groups)], "tables": {}, "script_families": {},
            "document_routing": []}


def test_processing_tasks_cover_external_nodes_edges_and_shared_text_once(tmp_path):
    assets = assets_for(tmp_path, "SABZ", [("S", "A"), ("A", "B")], [("A", "Z")],
                        [("script_job", "script"), ("guide", "knowledge")])
    evidence = [unit("step", "select id from dw.S", "SAB", "script_job"),
                unit("notes", "Shared business explanation", "AB", "guide")]
    before = deepcopy((assets.nodes, assets.edges, assets.texts, evidence))
    result = build_processing_tasks(assets, corpus("AB"), evidence)
    tasks = {t["shard_id"]: t for t in result["tasks"]}
    for kind, records, key in (("nodes", assets.nodes, "owned_node_ids"),
                               ("edges", assets.edges, "owned_edge_ids"),
                               ("texts", assets.texts, "owned_text_ids")):
        owned = [a for task in tasks.values() for a in task[key]]
        assert len(owned) == len(set(owned))
        assert set(owned) == set(records) == set(result["ownership"][kind])
    assert result["ownership"]["edges"]["e0"] == result["ownership"]["nodes"]["A"]
    assert result["ownership"]["edges"]["e1"] == result["ownership"]["nodes"]["B"]
    assert result["ownership"]["edges"]["a0"] == result["ownership"]["nodes"]["A"]
    table_task = tasks[result["ownership"]["nodes"]["A"]]
    assert len(tasks) == 1 and set(table_task['core_node_ids']) == {'A', 'B'}
    assert set(table_task["owned_node_ids"]) == {"S", "A", "B", "Z"}
    assert "notes" in table_task["candidate_evidence_unit_ids"]
    text_task = tasks[result["ownership"]["texts"]["guide"]]
    assert text_task is table_task
    assert set(text_task['owned_text_ids']) == {'guide', 'script_job'}
    assert not any("domain_id" in task for task in tasks.values())
    assert (assets.nodes, assets.edges, assets.texts, evidence) == before


def test_context_reserve_and_read_stages_preserve_every_character(tmp_path):
    assets = assets_for(tmp_path, ["A"])
    evidence = [unit("long", '说明\n"quoted"\\value' * 500, ["A"]), unit("late", "Later evidence" * 60, ["A"])]
    task = build_processing_tasks(assets, corpus("A"), evidence, max_context_chars=1200, reserved_chars=200)["tasks"][0]
    actual_context_chars = len(json.dumps(task["initial_context"], ensure_ascii=False, separators=(",", ":")))
    assert task["initial_context_chars"] == actual_context_chars <= 1000
    assert task["workload"]["measure"] == "characters"
    assert task["workload"]["requires_staged_reading"]
    ranges = {u["unit_id"]: [] for u in evidence}
    for excerpt in task["initial_context"]["evidence"]:
        ranges[excerpt["unit_id"]].append((excerpt["offset"], len(excerpt["text"])))
    for stage in task["reading_stages"]:
        assert stage["content_chars"] == sum(r["max_chars"] for r in stage["requests"]) <= 1000
        for request in stage["requests"]:
            ranges[request["unit_id"]].append((request["offset"], request["max_chars"]))
    for u in evidence:
        offset = 0
        for start, length in sorted(ranges[u["unit_id"]]):
            assert start == offset
            offset += length
        assert offset == len(u["text"])
    assert set(task["candidate_evidence_unit_ids"]) == {"long", "late"}
    large_task = build_processing_tasks(
        assets, corpus("A"), [unit("huge", "x" * 200000, ["A"])],
        max_context_chars=100000, reserved_chars=4000,
    )["tasks"][0]
    assert all(0 < request["max_chars"] <= 64000
               for stage in large_task["reading_stages"] for request in stage["requests"])


def test_global_topology_hints_include_real_cycles_and_late_sources(tmp_path):
    assets = assets_for(tmp_path, ["S", "M1", "M2", "R", "D", "X", "Y", "U", "H"],
                        [("S", "M1"), ("M1", "M2"), ("M2", "R"), ("D", "R"),
                         ("X", "Y"), ("Y", "X"), ("Y", "R"), ("H", "H")], [("U", "R")])
    result = build_processing_tasks(assets, corpus(), [])
    hints = {name: hint for task in result["tasks"] for name, hint in task["topology_hints"].items()}
    assert hints["dw.D"]["was_right_shifted_source"] is True
    assert hints["dw.D"]["downstream_terminal_tables"] == ["dw.R"]
    assert hints["dw.X"]["in_cycle_scc"] is True
    assert hints["dw.X"]["cycle_peers"] == ["dw.Y"]
    assert hints["dw.X"]["downstream_terminal_tables"] == ["dw.R"]
    assert hints["dw.R"]["downstream_terminal_tables"] == []
    assert hints["dw.U"]["downstream_terminal_tables"] == []
    assert hints["dw.H"]["terminal_scc_ids"] and hints["dw.H"]["downstream_terminal_tables"] == []


def test_workload_never_splits_an_accepted_cluster(tmp_path):
    ids = [f"n{i:02}" for i in range(24)]
    assets = assets_for(tmp_path, ids)
    evidence = [unit(n, "x" * 1800, [n]) for n in ids]
    plan = corpus(ids)
    result = build_processing_tasks(assets, plan, evidence, max_context_chars=2200, reserved_chars=200)
    assert len(result["tasks"]) == 1
    assert set(result['tasks'][0]['core_node_ids']) == set(ids)
    assert result['tasks'][0]['reading_stages']
    larger = build_processing_tasks(assets, plan, evidence, max_shard_tables=100, max_context_chars=200000)
    assert larger['ownership'] == result['ownership']
    assets.nodes = dict(reversed(list(assets.nodes.items())))
    plan["table_clusters"][0]["core_produced_tables"].reverse()
    repeated = build_processing_tasks(assets, plan, list(reversed(evidence)), max_context_chars=2200, reserved_chars=200)
    assert repeated == result


def test_shared_dependencies_and_text_have_one_writer_without_merging_clusters(tmp_path):
    assets = assets_for(tmp_path, ['S', 'A', 'B'], [('S', 'A'), ('S', 'B')], texts=[('guide', 'knowledge')])
    result = build_processing_tasks(assets, corpus('A', 'B'), [unit('shared', 'shared guide', 'AB', 'guide')])
    assert len(result['tasks']) == 2
    owner = result['ownership']['nodes']['S']
    other = next(t for t in result['tasks'] if t['shard_id'] != owner)
    assert 'S' in other['readonly_node_ids']
    assert sum('guide' in t['owned_text_ids'] for t in result['tasks']) == 1
    assert sum('guide' in t['readonly_text_ids'] for t in result['tasks']) == 1
    assert all('shared' in t['candidate_evidence_unit_ids'] for t in result['tasks'])


def test_unrouted_fragments_are_regrouped_by_source_sheet(tmp_path):
    assets = assets_for(tmp_path, [], texts=[('p1', 'knowledge'), ('p2', 'knowledge')])
    result = build_processing_tasks(assets, corpus(), [unit('u1', 'First section', text_id='p1'),
                                                      unit('u2', 'Second section', text_id='p2')])
    assert len(result['tasks']) == 1
    assert result['tasks'][0]['owned_text_ids'] == ['p1', 'p2']
    assert set(result['tasks'][0]['candidate_evidence_unit_ids']) == {'u1', 'u2'}


def test_external_tables_without_parsed_edges_attach_by_script_family(tmp_path):
    assets = assets_for(tmp_path, ['S', 'A', 'B'])
    plan = corpus('A', 'B')
    plan['script_families'] = {'job': {'read_tables': ['dw.S'], 'written_tables': ['dw.A', 'dw.B'], 'files': ['job.sql']}}
    result = build_processing_tasks(assets, plan, [unit('sql', 'source inputs', 'SAB')])
    assert len(result['tasks']) == 2
    assert result['ownership']['nodes']['A'] != result['ownership']['nodes']['B']
    assert sum('S' in t['owned_node_ids'] for t in result['tasks']) == 1
    assert sum('S' in t['readonly_node_ids'] for t in result['tasks']) == 1
