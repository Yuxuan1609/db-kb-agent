from copy import deepcopy

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import asset_content_fingerprint
from plugins.db_kb.catalog_migration import deduplicate_evidence, migrate_catalog
from plugins.db_kb.logical_assets import resolve_field, resolve_node


def test_separate_candidate_preserves_input_and_aliases(asset_root, tmp_path):
    output = tmp_path / 'logical'
    original = load_knowledge_assets(asset_root)
    before = asset_content_fingerprint(original)
    report = migrate_catalog(asset_root, output, node_groups=[{
        'target_node_id': 'shipment', 'source_node_ids': ['calendar'],
        'identity_note': 'Synthetic reviewed logical copies'}],
        report_path=tmp_path / 'migration.json')
    assert report['status'] == 'published_candidate'
    assert report['counts_after']['nodes'] == 2
    assert report['frozen_input_unchanged']
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == before
    candidate = load_knowledge_assets(output)
    assert resolve_node(candidate, 'calendar') == 'shipment'
    assert resolve_field(candidate, 'calendar', 'id') == ('shipment', 'id')
    assert (output / 'INDEX.md').is_file()


def test_locked_migration_publishes_no_partial_output(asset_root, tmp_path):
    import yaml
    path = asset_root / 'graph/nodes.yaml'
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    data['nodes'][1]['verification'] = {'verified_by': 'user_confirm', 'locked': True}
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    before = asset_content_fingerprint(load_knowledge_assets(asset_root))
    output = tmp_path / 'pending'
    with pytest.raises(ValueError, match='locked content'):
        migrate_catalog(asset_root, output, node_groups=[{
            'target_node_id': 'shipment', 'source_node_ids': ['calendar'], 'identity_note': 'Reviewed'}],
            report_path=tmp_path / 'pending.json')
    assert not output.exists()
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == before


def test_migration_cannot_overwrite_input_or_existing_output(asset_root, tmp_path):
    with pytest.raises(ValueError, match='separate'):
        migrate_catalog(asset_root, asset_root / 'nested')
    output = tmp_path / 'existing'
    output.mkdir()
    with pytest.raises(FileExistsError):
        migrate_catalog(asset_root, output)


def test_evidence_dedup_keeps_distinct_scopes_and_claims():
    ref = {'source_version_id': 's', 'locator': {'lines': [1, 2]}}
    raw = {'evidence': [deepcopy(ref), deepcopy(ref)], 'fields': [
        {'field_id': 'x', 'evidence': [deepcopy(ref)]},
        {'field_id': 'y', 'evidence': [{**deepcopy(ref), 'locator': {'lines': [2, 3]}}]}],
        'claims': [{'claim_id': 'a'}, {'claim_id': 'b'}]}
    assert deduplicate_evidence(raw) == 1
    assert raw['fields'][0]['evidence'] == [ref]
    assert len(raw['claims']) == 2
