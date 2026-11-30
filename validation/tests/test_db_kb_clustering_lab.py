"""Offline experiment integrity and comparisons, using only synthetic material."""
from copy import deepcopy

import pytest

from plugins.db_kb.processing import prepare_asset_processing
from plugins.db_kb.processing_contracts import file_fingerprints
from plugins.db_kb.clustering_lab import load_case, prepare_case, run_experiment
from plugins.db_kb.clustering_lab.contracts import read_json, validate_result, write_json
from plugins.db_kb.clustering_lab.embeddings import encode_case_profiles
from plugins.db_kb.clustering_lab.evaluation import evaluate
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features
from plugins.db_kb.clustering_lab.matrix import build_matrix
from plugins.db_kb.clustering_lab.review_cards import create_review_pack, summarize_responses, read_full_evidence, render_cards
from plugins.db_kb.clustering_lab.observations import describe_partition, render_observations


@pytest.fixture
def frozen(tmp_path):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "job.sql").write_text(
        "-- 汇总加工\nCREATE TABLE demo.stage (id INT);\n"
        "INSERT INTO demo.stage SELECT id FROM demo.raw;\n"
        "CREATE TABLE demo.report (id INT);\n"
        "INSERT INTO demo.report SELECT id FROM demo.stage;\n"
        "CREATE TABLE demo.archive (id INT);\n"
        "INSERT INTO demo.archive SELECT id FROM demo.report;\n", encoding="utf-8")
    (source / "guide.md").write_text(
        "# Stage\ndemo.stage prepares identifiers.\n# Report\ndemo.report aggregates identifiers.\n", encoding="utf-8")
    bundle = tmp_path / "bundle"
    prepare_asset_processing(source, bundle)
    return bundle


def test_freeze_regroups_fragments_and_keeps_sources_unchanged(frozen, tmp_path):
    before = file_fingerprints(frozen)
    root = tmp_path / "case"
    case = prepare_case(frozen, root)
    documents = [u for u in case["evidence_units"] if u["kind"] == "document"]
    assert len(documents) == 2 and len(case["documents"]) == 1
    assert len(case["target_node_ids"]) == 3 and len(case["tables"]) == 4
    assert set(case["documents"][0]["evidence_unit_ids"]) == {u["unit_id"] for u in documents}
    profile = next(p for p in case["business_profiles"] if p["object_kind"] == "document")
    assert "prepares" in profile["text"] and "aggregates" in profile["text"]
    assert "tasks" not in case and "processing_plan" not in case
    assert load_case(root) == case
    assert file_fingerprints(frozen) == before
    with pytest.raises(FileExistsError):
        prepare_case(frozen, root)
    with pytest.raises(ValueError, match="separate"):
        prepare_case(frozen, frozen / "case")


def test_observations_report_facts_and_reject_execution_boundary_drift(frozen, tmp_path):
    case = prepare_case(frozen, tmp_path / 'case')
    plan = read_json(frozen / 'processing_plan.json')
    report = describe_partition(case, case['baseline'], processing_plan=plan)
    assert report['quality_scored'] is False
    assert report['candidate']['clusters'] == report['execution']['core_tasks']
    assert '不计算区分度' in render_observations(report)
    plan['tasks'][0]['core_node_ids'] = []
    with pytest.raises(ValueError, match='changed the experiment'):
        describe_partition(case, case['baseline'], processing_plan=plan)


def test_stale_catalog_and_incompatible_baseline_are_rejected(frozen, tmp_path):
    baseline = read_json(frozen / "corpus_plan.json")
    baseline["tables"][next(iter(baseline["tables"]))]["role_hint"] = "different"
    write_json(tmp_path / "wrong.json", baseline)
    with pytest.raises(ValueError, match="different SQL facts"):
        prepare_case(frozen, tmp_path / "wrong_case", baseline_path=tmp_path / "wrong.json")
    index = read_json(frozen / "candidate_catalog/sources/processing/index.json")
    evidence = frozen / "candidate_catalog" / index["units"][0]["text_path"]
    evidence.write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="catalog changed"):
        prepare_case(frozen, tmp_path / "stale_case")


def test_case_tamper_is_rejected(frozen, tmp_path):
    root = tmp_path / "case"
    case = prepare_case(frozen, root)
    path = root / case["evidence_units"][0]["text_path"]
    path.write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Evidence changed"):
        load_case(root)


def test_partition_contract_allows_overlapping_domains_not_shards(frozen, tmp_path):
    case = prepare_case(frozen, tmp_path / "case")
    a, b, c = case["target_node_ids"]
    result = {"clusters": [{"cluster_id": "one", "member_ids": [a, b, c], "rationale": "Connected workflow"}],
              "domain_candidates": [{"candidate_id": "d1", "node_ids": [a, b]},
                                    {"candidate_id": "d2", "node_ids": [b, c]}]}
    validate_result(result, case)
    result["clusters"].append({"cluster_id": "two", "member_ids": [b], "rationale": "Overlaps"})
    with pytest.raises(ValueError, match="one owner"):
        validate_result(result, case)
    result["clusters"].pop()
    result["clusters"][0]["member_ids"] = [a, b]
    with pytest.raises(ValueError, match="cover all"):
        validate_result(result, case)


def test_metrics_compare_members_not_labels_and_require_business_judgments(frozen, tmp_path):
    case = prepare_case(frozen, tmp_path / "case")
    result = deepcopy(case["baseline"])
    for i, cluster in enumerate(result["clusters"]):
        cluster["cluster_id"] = f"renamed_{i}"
    report = evaluate(case, result)
    assert report["baseline_comparison"]["adjusted_rand_index"] == 1
    assert report["baseline_comparison"]["split_pairs"] == 0
    assert report["business_judgments"]["status"] == "not_evaluated"
    assert report["business_judgments"]["accuracy"] is None
    assert report["sql_structure"]["external_edges_excluded"] > 0
    a, b, c = case["target_node_ids"]
    split = {"clusters": [{"cluster_id": "one", "member_ids": [a, b], "rationale": "Related"},
                          {"cluster_id": "two", "member_ids": [c], "rationale": "Different"}]}
    judgments = {"case_id": case["case_id"], "pairs": [
        {"left": a, "right": b, "expected": "together", "reason": "Reference process definition"},
        {"left": a, "right": c, "expected": "together", "reason": "Reference workflow"}]}
    evaluated = evaluate(case, split, judgments)["business_judgments"]
    assert evaluated["accuracy"] == .5 and len(evaluated["violations"]) == 1
    judgments["pairs"].append(deepcopy(judgments["pairs"][0]))
    with pytest.raises(ValueError, match="Duplicate"):
        evaluate(case, split, judgments)
    judgments["case_id"] = "other"
    with pytest.raises(ValueError, match="bind"):
        evaluate(case, split, judgments)


def test_runs_capture_failure_and_isolate_strategy_mutations(frozen, tmp_path):
    root = tmp_path / "case"
    case = prepare_case(frozen, root)
    before = file_fingerprints(root)

    def strategy(local_case, *, parameters, rng, features):
        local_case["tables"].clear()
        assert parameters == {"mode": "fixture"}
        assert features["status"] == "disabled"
        return local_case["baseline"]

    output = tmp_path / "success"
    run_experiment(root, output, strategy=strategy, algorithm_id="fixture", algorithm_version="test",
                   seed=42, parameters={"mode": "fixture"})
    manifest = read_json(output / "manifest.json")
    assert manifest["status"] == "completed" and manifest["seed"] == 42
    assert manifest["strategy_source_fingerprint"]
    assert read_json(output / "result.json")["case_id"] == case["case_id"]
    assert file_fingerprints(root) == before
    with pytest.raises(FileExistsError):
        run_experiment(root, output)

    def broken(case, **kwargs):
        return {"clusters": []}

    with pytest.raises(ValueError, match="cover all"):
        run_experiment(root, tmp_path / "failure", strategy=broken, algorithm_id="broken", algorithm_version="test")
    assert read_json(tmp_path / "failure/manifest.json")["status"] == "failed"
    assert not (tmp_path / "failure/result.json").exists()


class FakeEncoder:
    def __init__(self):
        self.texts = []

    def encode_clustering(self, texts):
        self.texts.extend(texts)
        return [[float(len(t)), 1.0] for t in texts]


def test_partial_experiments_record_coverage_without_changing_production_bundle(frozen, tmp_path):
    root = tmp_path / 'case'
    case = prepare_case(frozen, root)
    before = file_fingerprints(frozen)
    first, second, third = case['target_node_ids']

    def partial(local, **kwargs):
        return {'clusters': [{'cluster_id': 'candidate', 'member_ids': [first, second],
                              'rationale': 'Partial experimental grouping'}],
                'unassigned_node_ids': [third]}

    judgments = {'case_id': case['case_id'], 'pairs': [
        {'left': first, 'right': second, 'expected': 'together', 'reason': 'Synthetic shared flow'},
        {'left': first, 'right': third, 'expected': 'separate', 'reason': 'Synthetic unresolved boundary'}]}
    with pytest.raises(ValueError):
        run_experiment(root, tmp_path / 'strict', strategy=partial, algorithm_id='fixture', algorithm_version='1')
    versions = {'fact_enrichment_version': 'fixture-1', 'phase2_eval_version': 'fixture-2',
                'experiment_round_id': 'fixture-round-1'}
    output = tmp_path / 'partial'
    report = run_experiment(root, output, strategy=partial, algorithm_id='fixture', algorithm_version='1',
                            allow_unassigned=True, judgments=judgments, experiment_metadata=versions)
    assert report['coverage'] == {'total_targets': 3, 'assigned_targets': 2,
                                  'unassigned_node_ids': [third], 'comparison_scope': 'assigned_targets'}
    assert report['baseline_comparison']['split_pairs'] >= 0
    assert report['baseline_comparison']['merged_pairs'] >= 0
    assert report['business_judgments']['pairs'] == 1
    assert report['business_judgments']['accuracy'] == 1.0
    assert len(report['business_judgments']['unassigned_pairs_excluded']) == 1
    assert read_json(output / 'result.json')['result']['unassigned_node_ids'] == [third]
    manifest = read_json(output / 'manifest.json')
    assert manifest['allow_unassigned'] is True and manifest['status'] == 'completed'
    assert {key: manifest[key] for key in versions} == versions
    assert file_fingerprints(frozen) == before


def test_experiment_versions_cannot_overwrite_audit_identity(frozen, tmp_path):
    root = tmp_path / 'case'
    prepare_case(frozen, root)
    output = tmp_path / 'invalid'
    for metadata in ({'algorithm_id': 'spoofed'}, {'experiment_round_id': 'partial'},
                     {'fact_enrichment_version': '', 'phase2_eval_version': '2', 'experiment_round_id': '1'}):
        with pytest.raises(ValueError, match='version identifiers'):
            run_experiment(root, output, experiment_metadata=metadata)
        assert not output.exists()


def test_experiment_cli_discovers_registered_candidates_and_requires_partial_opt_in(frozen, tmp_path, monkeypatch):
    from plugins.db_kb.shard_clustering import registry
    from scripts.run_clustering_experiment import main

    root = tmp_path / 'case'
    case = prepare_case(frozen, root)
    feature_path = tmp_path / 'features.json'
    bodies = {u['unit_id']: (root / u['text_path']).read_text(encoding='utf-8') for u in case['evidence_units']}
    write_json(feature_path, build_feature_set(case, bodies))

    def candidate(projection, **kwargs):
        targets = projection['target_node_ids']
        return {'clusters': [{'cluster_id': 'candidate', 'member_ids': targets[:-1],
                              'rationale': 'Synthetic candidate leaves one target for review'}],
                'unassigned_node_ids': targets[-1:]}

    monkeypatch.setattr(registry, '_strategies', registry.get_registered_strategies())
    registry.register_strategy(registry.StrategyDescriptor(
        'fixture_candidate', '1', candidate, lambda p: {'fusion': 'direct', **(p or {})}, allow_unassigned=True))
    common = ['--case', str(root), '--features', str(feature_path), '--algorithm', 'fixture_candidate']
    with pytest.raises(ValueError):
        main(['run-v1', *common, '--output', str(tmp_path / 'strict')])
    output = tmp_path / 'allowed'
    main(['run', *common, '--output', str(output), '--allow-unassigned'])
    manifest = read_json(output / 'manifest.json')
    assert manifest['algorithm_id'] == 'fixture_candidate' and manifest['allow_unassigned'] is True
    assert len(read_json(output / 'result.json')['result']['unassigned_node_ids']) == 1


def test_embeddings_preserve_full_profiles_and_cache_by_model_revision(tmp_path):
    case = {"case_id": "test", "business_profiles": [
        {"profile_id": "long", "text": "begin-middle-end"}, {"profile_id": "missing", "text": ""}]}
    identity = {"provider": "fake", "model": "test", "revision": "r1", "task": "clustering",
                "dimensions": 2, "options": {}}
    provider = FakeEncoder()
    first = encode_case_profiles(case, tmp_path, provider=provider, identity=identity, chunk_chars=5)
    assert "".join(provider.texts) == "begin-middle-end"
    assert first["missing_profile_ids"] == ["missing"]
    assert first["chunks"][-1]["end"] == len("begin-middle-end")
    count = len(provider.texts)
    again = encode_case_profiles(case, tmp_path, provider=provider, identity=identity, chunk_chars=5)
    assert len(provider.texts) == count and again["cache_misses"] == 0
    revised = encode_case_profiles(case, tmp_path, provider=provider, identity={**identity, "revision": "r2"}, chunk_chars=5)
    assert revised["cache_hits"] == 0 and len(provider.texts) == 2 * count
    cache = next(tmp_path.glob("*.json"))
    record = read_json(cache)
    record["vector"] = [0, 0]
    write_json(cache, record)
    # Corruption is a failure; there is no silent sparse fallback.
    for revision in ("r1", "r2"):
        try:
            encode_case_profiles(case, tmp_path, provider=provider, identity={**identity, "revision": revision}, chunk_chars=5)
        except ValueError as exc:
            assert "checksum" in str(exc)
            break
    else:
        pytest.fail("Corrupt cache was accepted")


def test_embeddings_reject_partial_batches_and_nonfinite_vectors(tmp_path):
    case = {"case_id": "test", "business_profiles": [{"profile_id": "a", "text": "example"}]}
    identity = {"provider": "fake", "model": "test", "revision": "r1", "task": "clustering",
                "dimensions": 2, "options": {}}

    class Broken:
        def encode_clustering(self, texts):
            return [[float("nan"), 0]]

    with pytest.raises(ValueError, match="invalid vector"):
        encode_case_profiles(case, tmp_path, provider=Broken(), identity=identity)
    class Partial:
        def encode_clustering(self, texts):
            return []

    with pytest.raises(ValueError, match="batch length"):
        encode_case_profiles(case, tmp_path, provider=Partial(), identity=identity)
    identity["task"] = "search"
    with pytest.raises(ValueError, match="symmetric"):
        encode_case_profiles(case, tmp_path, provider=Broken(), identity=identity)
    assert encode_case_profiles(case, tmp_path)["status"] == "disabled"


def feature_fixture(frozen, tmp_path):
    root = tmp_path / "case"
    case = prepare_case(frozen, root)
    bodies = {u["unit_id"]: (root / u["text_path"]).read_text(encoding="utf-8") for u in case["evidence_units"]}
    return root, case, build_feature_set(case, bodies), bodies


def test_feature_channels_exclude_paths_before_embedding_and_hide_table_ids(frozen, tmp_path):
    import json
    root, case, _, bodies = feature_fixture(frozen, tmp_path)
    for unit in case["evidence_units"]:
        unit["rel_path"] = "路径独有词/文件独有词.sql"
        unit["rel_paths"] = [unit["rel_path"]]
    for family in case["families"]:
        family["metadata"]["files"] = ["路径独有词/文件独有词.sql"]
    for document in case["documents"]:
        document["rel_paths"] = ["路径独有词/文档文件独有词.md"]
    features = build_feature_set(case, bodies)
    structure = json.dumps(project_features(features, ["S"]), ensure_ascii=False)
    assert "demo.stage" not in structure and "node_demo" not in structure
    assert "路径独有词" not in structure and "汇总加工" not in structure
    assert '"baseline"' not in structure and '"native_id"' not in structure
    database = json.dumps(project_features(features, ["D"]), ensure_ascii=False)
    assert "汇总加工" in database and "demo.stage" in database
    assert "路径独有词" not in database and "prepares identifiers" not in database
    text = json.dumps(project_features(features, ["T"]), ensure_ascii=False)
    assert "prepares identifiers" in text and "路径独有词" not in text
    mentions = [r for r in project_features(features, ["S", "T"])["rows"]
                if r["channel"] == "T" and isinstance(r["value"], dict)]
    assert mentions and all(v.startswith("obj_") for r in mentions for v in r["value"]["object_ids"])
    paths = json.dumps(project_features(features, ["P"]), ensure_ascii=False)
    assert "路径独有词" in paths and "prepares identifiers" not in paths
    provider = FakeEncoder()
    identity = {"provider": "fake", "model": "test", "revision": "r1", "task": "clustering", "dimensions": 2, "options": {}}
    projection = project_features(features, ["D"])
    encoded = encode_case_profiles(projection, tmp_path / "cache", provider=provider, identity=identity)
    assert encoded["projection_id"] == projection["projection_id"]
    assert all("路径独有词" not in t for t in provider.texts)


def test_matrix_keeps_domain_contrast_input_identical_and_is_not_a_run(frozen, tmp_path):
    _, case, features, _ = feature_fixture(frozen, tmp_path)
    matrix = build_matrix(case, features)
    trials = {t["trial_id"]: t for t in matrix["trials"]}
    assert matrix["status"] == "design_only"
    assert matrix["controls"]["holdout_pack_id"] is None
    assert trials["E"]["projection_id"] == trials["F"]["projection_id"]
    assert trials["E"]["fusion"] != trials["F"]["fusion"]
    assert [trials[k]["channels"] for k in "ABCD"] == [["S"], ["S", "D"], ["S", "T"], ["S", "D", "T"]]
    assert all(t["status"] == "planned" for t in trials.values())


def test_controlled_runner_supplies_only_projection_and_restores_ids(frozen, tmp_path):
    root, case, features, _ = feature_fixture(frozen, tmp_path)
    trial = build_matrix(case, features)["trials"][0]

    def opaque_strategy(projection, *, parameters, rng, features):
        assert "baseline" not in projection and "tables" not in projection
        assert parameters["fusion"] == "direct"
        assert all(n.startswith("obj_") for n in projection["target_node_ids"])
        return {"clusters": [{"cluster_id": "probe", "member_ids": projection["target_node_ids"], "rationale": "Synthetic contract probe"}]}

    output = tmp_path / "controlled"
    run_experiment(root, output, strategy=opaque_strategy, algorithm_id="probe", feature_set=features, trial=trial)
    result = read_json(output / "result.json")["result"]
    assert set(result["clusters"][0]["member_ids"]) == set(case["target_node_ids"])
    assert read_json(output / "manifest.json")["input_scope"] == "controlled_projection"
    wrong_vectors = encode_case_profiles(project_features(features, ["D"]), "unused")
    with pytest.raises(ValueError, match="different channel projection"):
        run_experiment(root, tmp_path / "wrong", strategy=opaque_strategy, algorithm_id="probe",
                       feature_set=features, trial=trial, features=wrong_vectors)
    pending = build_matrix(case, features)["trials"][1]
    with pytest.raises(ValueError, match="Resolve the planned"):
        run_experiment(root, tmp_path / "pending", strategy=opaque_strategy, algorithm_id="probe",
                       feature_set=features, trial=pending)


def card_fixture(case, root):
    document = case["documents"][0]
    family = case["families"][0]
    uid = document["evidence_unit_ids"][0]
    unit = next(u for u in case["evidence_units"] if u["unit_id"] == uid)
    return {"case_id": case["case_id"], "cards": [{
        "scenario_id": "pilot_1", "title": "Guide and preparation", "question": "How should these be organized?",
        "scope": "Only the listed workflow and guide", "left": {"label": "A", "description": "Preparation SQL", "family_ids": [family["family_id"]]},
        "right": {"label": "B", "description": "Source guide", "document_ids": [document["document_id"]]},
        "excerpts": [{"unit_id": uid, "start": 0, "end": unit["char_count"], "label": "Guide body"}]}]}


def test_cards_quote_exact_source_and_keep_all_unanswered_or_uncertain(frozen, tmp_path):
    root, case, _, bodies = feature_fixture(frozen, tmp_path)
    selections = card_fixture(case, root)
    output = tmp_path / "cards"
    pack = create_review_pack(root, selections, output)
    excerpt = pack["cards"][0]["excerpts"][0]
    assert excerpt["text"] == bodies[excerpt["unit_id"]]
    responses = read_json(output / "responses.json")
    status = summarize_responses(pack, responses, case)
    assert status["total_cards"] == 1 and status["pending_ids"] == ["pilot_1"] and status["accuracy"] is None
    answer = responses["answers"][0]
    answer.update(business_relation="related", execution_boundary="uncertain", confidence="low",
                  evidence_sufficiency="partial", reason="Need the calling workflow", missing_context="Calling script")
    status = summarize_responses(pack, responses, case)
    assert status["uncertain_or_insufficient_ids"] == ["pilot_1"]
    assert not status["confident_execution_judgment_ids"]
    # Related business does not force a joint execution boundary.
    answer.update(execution_boundary="separate", confidence="high", evidence_sufficiency="sufficient")
    assert summarize_responses(pack, responses, case)["confident_execution_judgment_ids"] == ["pilot_1"]
    responses["answers"] = []
    with pytest.raises(ValueError, match="retain all"):
        summarize_responses(pack, responses, case)


def test_review_cards_reject_injected_quotes_labels_and_stale_responses(frozen, tmp_path):
    root, case, _, _ = feature_fixture(frozen, tmp_path)
    selections = card_fixture(case, root)
    broken = deepcopy(selections)
    broken["cards"][0]["excerpts"][0]["text"] = "An invented quote"
    with pytest.raises(ValueError, match="not supplied quotes"):
        create_review_pack(root, broken, tmp_path / "bad_quote")
    broken = deepcopy(selections)
    broken["cards"][0]["expected"] = "together"
    with pytest.raises(ValueError, match="answer labels"):
        create_review_pack(root, broken, tmp_path / "bad_label")
    pack = create_review_pack(root, selections, tmp_path / "cards")
    responses = read_json(tmp_path / "cards/responses.json")
    responses["pack_id"] = "stale"
    with pytest.raises(ValueError, match="another review pack"):
        summarize_responses(pack, responses, case)


def test_partial_review_keeps_soft_preference_without_inventing_confidence(frozen, tmp_path):
    root, case, _, _ = feature_fixture(frozen, tmp_path)
    pack = create_review_pack(root, card_fixture(case, root), tmp_path / "cards")
    responses = read_json(tmp_path / "cards/responses.json")
    answer = responses["answers"][0]
    answer.update(business_relation="related", execution_boundary="either", execution_preference="separate",
                  preference_strength="slight", reason="Independent processes whose outputs merge later")
    status = summarize_responses(pack, responses, case)
    assert status["recorded_ids"] == status["partial_ids"] == ["pilot_1"]
    assert status["missing_fields"]["pilot_1"] == ["confidence", "evidence_sufficiency"]
    assert status["execution_preferences"] == [{"scenario_id": "pilot_1", "direction": "separate", "strength": "slight"}]
    assert not status["confident_execution_judgment_ids"] and status["accuracy"] is None
    assert answer["confidence"] is None and answer["evidence_sufficiency"] is None
    answer["execution_boundary"] = "separate"
    with pytest.raises(ValueError, match="Soft preference"):
        summarize_responses(pack, responses, case)


def test_evidence_appendix_contains_full_units_without_external_links(frozen, tmp_path):
    root, case, _, bodies = feature_fixture(frozen, tmp_path)
    selection = card_fixture(case, root)
    selection["cards"][0]["excerpts"][0]["end"] = 5
    output = tmp_path / "cards"
    pack = create_review_pack(root, selection, output)
    uid = pack["cards"][0]["excerpts"][0]["unit_id"]
    assert pack["cards"][0]["excerpts"][0]["text"] == bodies[uid][:5]
    assert bodies[uid] in (output / "full_evidence.md").read_text("utf-8")
    assert bodies[uid] in (output / "review_cards.md").read_text("utf-8")
    assert "\\" not in render_cards(pack).split("[查看完整证据单元](<")[1].split(">)")[0]
    unit = next(u for u in case["evidence_units"] if u["unit_id"] == uid)
    (root / unit["text_path"]).write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Evidence changed"):
        read_full_evidence(root, pack)
