"""Observable clustering/execution invariants, using synthetic public-safe data."""
from copy import deepcopy
import json
import random

import pytest

from plugins.db_kb.shard_clustering.deterministic import deterministic_strategy, make_strategy, resolve_parameters
from plugins.db_kb.processing import prepare_asset_processing, replan_asset_processing
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.processing_contracts import catalog_fingerprint, file_fingerprints
from plugins.db_kb.clustering_lab.case import prepare_case
from plugins.db_kb.clustering_lab.features import build_feature_set, project_features, restore_result
from plugins.db_kb.shard_clustering.integration import build_input, apply_to_corpus


def projection():
    objects = [{'object_id': t, 'kind': 'table', 'is_target': True} for t in 'abcd']
    objects += [{'object_id': d, 'kind': 'document', 'is_target': False} for d in ('guide1', 'guide2')]
    objects += [{'object_id': 'registry', 'kind': 'family', 'is_target': False}]
    rows = [{'object_id': 'registry', 'channel': 'S', 'value': {'relation': 'writes', 'object_ids': list('abcd')}}]
    for d, members in (('guide1', 'ab'), ('guide2', 'cd')):
        rows.append({'object_id': d, 'channel': 'T', 'value': {'relation': 'explicit_mention', 'object_ids': list(members)}})
    profiles = [{'profile_id': 'D:' + t, 'channel': 'D', 'object_id': t,
                 'text': '合同结算应付' if t in 'ab' else '设备检修工单'} for t in 'abcd']
    return {'target_node_ids': list('abcd'), 'objects': objects, 'rows': rows,
            'channels': ['S', 'D', 'T'], 'business_profiles': profiles}


def run(input, parameters=None, strategy=deterministic_strategy):
    return strategy(input, parameters=parameters or {}, rng=random.Random(0), features={'status': 'disabled'})


def members(result):
    return sorted(tuple(sorted(c['member_ids'])) for c in result['clusters'])


def test_business_documents_affect_boundaries_without_registry_forced_merge():
    inputs = projection()
    structural = deepcopy(inputs)
    structural.update(channels=['S'], business_profiles=[], rows=[r for r in inputs['rows'] if r['channel'] == 'S'])
    assert members(run(structural)) == [('a',), ('b',), ('c',), ('d',)]
    result = run(inputs)
    assert members(result) == [('a', 'b'), ('c', 'd')]
    assert sorted(d for c in result['clusters'] for d in c['document_ids']) == ['guide1', 'guide2']
    assert result['domain_candidates']


def test_order_invariance_and_explicit_rejection_of_unknown_controls():
    inputs = projection()
    before = deepcopy(inputs)
    result = run(inputs)
    assert inputs == before
    for key in ('objects', 'rows', 'business_profiles', 'target_node_ids'):
        inputs[key].reverse()
    assert run(inputs) == result
    for invalid in ({'target_clusters': 20}, {'merge_floor': 0}, {'sql_weight': float('nan')}):
        with pytest.raises(ValueError):
            resolve_parameters(invalid)
    with pytest.raises(ValueError, match='deterministic only'):
        deterministic_strategy(inputs, parameters={}, rng=random.Random(0), features={'status': 'available'})


def test_partitioner_can_be_replaced_without_rewriting_features_or_routing():
    calls = []

    def independent(signals, parameters):
        calls.append(signals['targets'])
        return [tuple(signals['targets'])], [], []

    result = run(projection(), strategy=make_strategy(partitioner=independent))
    assert calls == [list('abcd')]
    assert members(result) == [tuple('abcd')]
    assert result['clusters'][0]['document_ids'] == ['guide1', 'guide2']


def test_live_and_frozen_inputs_produce_same_memberships_and_replan_is_readonly(tmp_path):
    source = tmp_path / 'materials'
    source.mkdir()
    (source / 'pipeline.sql').write_text('CREATE TABLE demo.output(id INT);\nINSERT INTO demo.output SELECT id FROM demo.raw;\n', encoding='utf-8')
    (source / 'guide.md').write_text('# Overview\ndemo.output contains copied identifiers.\n# Steps\nRead demo.raw first.', encoding='utf-8')
    bundle = tmp_path / 'bundle'
    prepare_asset_processing(source, bundle, max_context_chars=4000, reserved_chars=500)
    before = file_fingerprints(bundle)
    case_root = tmp_path / 'case'
    case = prepare_case(bundle, case_root)
    bodies = {u['unit_id']: (case_root / u['text_path']).read_text(encoding='utf-8') for u in case['evidence_units']}
    features = build_feature_set(case, bodies)
    offline = restore_result(run(project_features(features, ['S', 'D', 'T', 'P'])), features)
    live = json.loads((bundle / 'clustering_result.json').read_text(encoding='utf-8'))['result']
    assert members(live) == members(offline)
    assert [c['document_ids'] for c in live['clusters']] == [c['document_ids'] for c in offline['clusters']]
    output = tmp_path / 'replanned'
    report = replan_asset_processing(bundle, output)
    assert report['llm_called'] is False and report['tasks'] == 1
    assert catalog_fingerprint(bundle / 'candidate_catalog') == catalog_fingerprint(output / 'candidate_catalog')
    assert file_fingerprints(bundle) == before
    old = json.loads((bundle / 'processing_plan.json').read_text(encoding='utf-8'))
    new = json.loads((output / 'processing_plan.json').read_text(encoding='utf-8'))
    assert old['ownership'] == new['ownership']
    assert set(new['ownership']['texts']) == set(load_knowledge_assets(output / 'candidate_catalog').texts)
    # Older catalogs carried this association only in the evidence manifest.
    assets = load_knowledge_assets(bundle / 'candidate_catalog')
    for text in assets.texts.values():
        text.raw.pop('processing_family_key', None)
    index = json.loads((bundle / 'candidate_catalog/sources/processing/index.json').read_text(encoding='utf-8'))
    units = [{**u, 'text': (bundle / 'candidate_catalog' / u['text_path']).read_text(encoding='utf-8')} for u in index['units']]
    corpus = json.loads((bundle / 'corpus_plan.json').read_text(encoding='utf-8'))
    legacy = build_input(assets, corpus, units, script_texts=index['script_texts'])
    assert {f['family_id']: f['evidence_unit_ids'] for f in legacy['families']} == {
        f['family_id']: f['evidence_unit_ids'] for f in case['families']}
    without_routing = deepcopy(live)
    for cluster in without_routing['clusters']:
        cluster['document_ids'] = []
    regenerated = apply_to_corpus(corpus, legacy, without_routing, {})
    assert regenerated['standalone_text_assets']
    assert all({'unit_id', 'rel_path', 'sheet_name', 'format', 'title', 'reason'} <= entry.keys()
               for entry in regenerated['standalone_text_assets'])
