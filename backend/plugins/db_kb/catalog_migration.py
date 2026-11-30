"""Build a separately published logical Catalog from immutable frozen inputs."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile

from .asset_loader import load_knowledge_assets
from .asset_mutations import (_copy_inputs, _disk_signature, asset_content_fingerprint,
                              clone_assets, collect_catalog_lock_diffs, validate_candidate_references)
from .asset_views import write_asset_views
from .logical_assets import apply_logical_migration, unique_rows
from .reactive_graph import persist_assets_to_disk


def deduplicate_evidence(value):
    """Remove exact duplicates only within the same evidence/locator scope."""
    removed = 0
    if isinstance(value, list):
        for child in value:
            removed += deduplicate_evidence(child)
    elif isinstance(value, dict):
        for key, child in list(value.items()):
            removed += deduplicate_evidence(child)
            if key in {'evidence', 'anchors'} and isinstance(child, list):
                kept = unique_rows(child)
                removed += len(child) - len(kept)
                value[key] = kept
    return removed


def migrate_catalog(source, output, *, rules=None, node_groups=None, edge_groups=None,
                    text_groups=None, catalog_id=None, report_path=None):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output == source or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('Migration output must be a separate Catalog directory')
    if output.exists():
        raise FileExistsError(f'Migration output already exists: {output}')
    if report_path is not None and Path(report_path).resolve().is_relative_to(source):
        raise ValueError('Migration report cannot change the frozen input')
    baseline = load_knowledge_assets(source)
    signature = _disk_signature(source)
    before = asset_content_fingerprint(baseline)
    candidate = clone_assets(baseline)
    if rules:
        rules = deepcopy(rules)
        # Accept the existing material-scoped alignment configuration unchanged.
        if rules.get('version') == 'schema-alignment-1':
            from .schema_alignment import resolve_alignment
            rules = {'schema_equivalences': resolve_alignment(rules)['groups']}
        from .catalog_api import _validate_meta
        _validate_meta(rules)
        candidate.metadata.setdefault('meta', {}).update(rules)
    report = apply_logical_migration(candidate, node_groups=node_groups,
                                     edge_groups=edge_groups, text_groups=text_groups)
    duplicates = sum(deduplicate_evidence(record.raw) for records in
                     (candidate.nodes, candidate.edges, candidate.texts) for record in records.values())
    duplicates += sum(deduplicate_evidence(graph) for graph in candidate.pipeline_subgraphs.values())
    from .pipeline_graph import structural_fingerprint
    for graph in candidate.pipeline_subgraphs.values():
        graph['structure_fingerprint'] = structural_fingerprint(graph)
    candidate.metadata['catalog_id'] = candidate.metadata['kb_id'] = catalog_id or baseline.catalog_id + '_logical_v1'
    candidate.metadata.setdefault('meta', {})['logical_migration'] = {
        'version': 'logical-migration/1', 'source_catalog_id': baseline.catalog_id,
        'source_catalog_fingerprint': before}
    candidate.rebuild_reactive_indices()
    validate_candidate_references(candidate)
    report.update(source_catalog_id=baseline.catalog_id, catalog_id=candidate.catalog_id,
                  source_catalog_fingerprint=before, duplicate_evidence_items_removed=duplicates,
                  counts_before={'nodes': len(baseline.nodes), 'edges': len(baseline.edges), 'texts': len(baseline.texts)},
                  counts_after={'nodes': len(candidate.nodes), 'edges': len(candidate.edges), 'texts': len(candidate.texts)},
                  source_versions_preserved=baseline.source_versions == candidate.source_versions)
    diffs = collect_catalog_lock_diffs(baseline, candidate)
    if diffs:
        report.update(status='pending_user_confirmation', lock_diffs=diffs)
        if report_path:
            path = Path(report_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        raise ValueError('Controlled migration changes locked content; review the complete lock proposal before publication')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f'.{output.name}.migration-', dir=output.parent) as temporary:
        stage = Path(temporary) / 'catalog'
        _copy_inputs(source, stage)
        candidate.root = stage
        persist_assets_to_disk(candidate, clean_retired=True)
        cold = load_knowledge_assets(stage)
        validate_candidate_references(cold)
        write_asset_views(cold)
        if _disk_signature(source) != signature:
            raise ValueError('Frozen Catalog changed during migration')
        report.update(status='published_candidate', catalog_fingerprint=asset_content_fingerprint(cold),
                      output_root=str(output), frozen_input_unchanged=True)
        stage.replace(output)
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report
