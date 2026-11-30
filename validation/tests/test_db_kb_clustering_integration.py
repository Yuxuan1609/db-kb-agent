"""Production integration remains stricter than exploratory candidate evaluation."""
from copy import deepcopy

import pytest

from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets
from plugins.db_kb.shard_clustering import registry
from plugins.db_kb.shard_clustering.integration import cluster_assets


def _inputs(tmp_path):
    nodes = {
        node_id: DataObjectNode({
            'node_id': node_id, 'object': {'fully_qualified_name': 'dw.' + node_id},
            'fields': [], 'evidence': [],
        })
        for node_id in ('first', 'second')
    }
    assets = KnowledgeAssets(tmp_path, {'domains': {}}, nodes, {}, {}, {}, {}, {}, {}, {})
    corpus = {
        'tables': {'dw.' + node_id: {'table_lifecycle': 'core_produced'} for node_id in nodes},
        'table_lifecycle': {'core_produced': ['dw.' + node_id for node_id in nodes]},
        'script_families': {}, 'compressed_lineage_edges': [],
    }
    return assets, corpus, []


def _complete_strategy(projection, *, parameters, rng, features):
    return {
        'clusters': [{'cluster_id': 'custom_group', 'member_ids': list(projection['target_node_ids']),
                      'rationale': 'One complete synthetic processing group.'}],
        'decisions': [], 'domain_candidates': [],
    }


def test_frozen_anchor_control_checks_physical_inventory(tmp_path):
    inputs = _inputs(tmp_path)
    _, baseline, _ = cluster_assets(*inputs, algorithm='deterministic_dual_view')
    groups = {c['cluster_id']: ['dw.' + n for n in c['member_ids']] for c in baseline['clusters']}
    _, replay, manifest = cluster_assets(*inputs, algorithm='anchor_relation_profile',
                                         fixed_partition={'core_groups': groups})
    assert {c['cluster_id']: c['member_ids'] for c in replay['clusters']} == {
        c['cluster_id']: c['member_ids'] for c in baseline['clusters']}
    assert manifest['fixed_partition_fingerprint']
    next(iter(groups.values())).append('dw.retired')
    with pytest.raises(ValueError, match='inventory changed'):
        cluster_assets(*inputs, algorithm='anchor_relation_profile', fixed_partition={'core_groups': groups})


def test_business_context_is_material_bound_and_scoped_to_physical_tables(tmp_path):
    from plugins.db_kb.processing import _bind_business_annotations
    assets, _, _ = _inputs(tmp_path)
    tasks = [{'owned_node_ids': [n], 'readonly_node_ids': []} for n in ('first', 'second')]
    annotation = {'annotation_id': 'manual-a', 'reviewer': 'operator', 'source': 'handover',
                  'statement': 'Loaded once by hand', 'kind': 'manual_configuration',
                  'tables': ['dw.first'], 'originals': {'setup.sql': 'a' * 64}}
    _bind_business_annotations([annotation], {'setup.sql': 'a' * 64}, tasks, assets)
    assert tasks[0]['business_annotations'] == [annotation]
    assert 'business_annotations' not in tasks[1]
    with pytest.raises(ValueError, match='changed originals'):
        _bind_business_annotations([annotation], {'setup.sql': 'b' * 64}, tasks, assets)


def test_builtin_discovery_keeps_deterministic_default_and_production_contract(tmp_path):
    available = registry.get_registered_strategies()
    assert {'deterministic_dual_view', 'topology_refinement', 'anchor_relation_profile'} <= available.keys()
    assert registry.get_strategy().algorithm_id == 'deterministic_dual_view'
    assert available['anchor_relation_profile'].allow_unassigned is True
    available.clear()
    assert registry.get_strategy('anchor_relation_profile').allow_unassigned is True

    inputs = _inputs(tmp_path)
    _, default, default_manifest = cluster_assets(*inputs)
    _, explicit, explicit_manifest = cluster_assets(*inputs, algorithm='deterministic_dual_view')
    assert default == explicit and default_manifest == explicit_manifest
    assert default_manifest['production_contract'] == 'complete_unique_ownership'
    assert default_manifest['strategy']['registered'] is True


def test_registered_worktree_strategy_uses_its_parameter_contract_and_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, '_strategies', registry.get_registered_strategies())
    resolved = []

    def parameters(supplied):
        resolved.append(deepcopy(supplied))
        return {'threshold': 0.4, **(supplied or {})}

    descriptor = registry.StrategyDescriptor('synthetic_extension', '2', _complete_strategy, parameters)
    registry.register_strategy(descriptor)
    with pytest.raises(ValueError, match='already registered'):
        registry.register_strategy(descriptor)
    _, result, manifest = cluster_assets(*_inputs(tmp_path), algorithm='synthetic_extension',
                                          parameters={'threshold': 0.5})
    assert resolved == [{'threshold': 0.5}]
    assert result['clusters'][0]['member_ids'] == ['first', 'second']
    assert manifest['algorithm_id'] == 'synthetic_extension' and manifest['algorithm_version'] == '2'
    assert manifest['parameters'] == {'threshold': 0.5}
    assert manifest['strategy']['source_fingerprint']
    with pytest.raises(ValueError, match='identity/version'):
        cluster_assets(*_inputs(tmp_path), algorithm='synthetic_extension', algorithm_version='1')


@pytest.mark.parametrize('declare_unassigned', [False, True])
def test_production_rejects_incomplete_experimental_results(tmp_path, declare_unassigned):
    def candidate(projection, **kwargs):
        result = _complete_strategy(projection, **kwargs)
        missing = result['clusters'][0]['member_ids'].pop()
        if declare_unassigned:
            result['unassigned_node_ids'] = [missing]
        return result

    with pytest.raises(ValueError, match='Production clustering requires complete core-table coverage'):
        cluster_assets(*_inputs(tmp_path), strategy=candidate,
                       algorithm_id='experimental_candidate', algorithm_version='1')


def test_injected_strategy_identity_and_production_overlap_validation(tmp_path):
    with pytest.raises(ValueError, match='explicit identity and version'):
        cluster_assets(*_inputs(tmp_path), strategy=_complete_strategy)

    def overlapping(projection, **kwargs):
        result = _complete_strategy(projection, **kwargs)
        result['clusters'].append({**result['clusters'][0], 'cluster_id': 'second_group'})
        return result

    with pytest.raises(ValueError, match='exactly one owner'):
        cluster_assets(*_inputs(tmp_path), strategy=overlapping, algorithm_id='overlap', algorithm_version='1')


def test_phase3_candidate_is_discoverable_but_cannot_publish_its_deferred_tables(tmp_path):
    with pytest.raises(ValueError, match='experiment pipeline first'):
        cluster_assets(*_inputs(tmp_path), algorithm='anchor_relation_profile',
                       parameters={'ddl_attach_floor': 1.0})
