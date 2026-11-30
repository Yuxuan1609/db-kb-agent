"""A complete candidate is the transaction and lock-confirmation boundary."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from plugins.db_kb import asset_mutations as mutations
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import DataObjectNode
from plugins.db_kb.pipeline_graph import structural_fingerprint
from plugins.db_kb.processing_contracts import catalog_fingerprint
from plugins.db_kb.reactive_graph import format_lock_diff_question, persist_assets_to_disk
from test_pipeline_compiler import pipeline_bundle


def test_semantic_fingerprint_ignores_location_and_derived_indexes(asset_root):
    original = load_knowledge_assets(asset_root)
    copy = mutations.clone_assets(original)
    copy.root = asset_root.parent / "elsewhere"
    copy.search_texts[("node", "shipment")] = "stale index"
    copy.lineage_adj_in = {}
    assert mutations.asset_content_fingerprint(original) == mutations.asset_content_fingerprint(copy)
    copy.nodes["shipment"].raw["title"] = "Independent clone"
    assert "title" not in original.nodes["shipment"].raw
    assert mutations.asset_content_fingerprint(original) != mutations.asset_content_fingerprint(copy)


def test_commit_returns_cold_candidate_without_mutating_input(asset_root):
    original = load_knowledge_assets(asset_root)
    before = mutations.asset_content_fingerprint(original)
    source = (asset_root / "sources/snapshots/s1.yaml").read_bytes()
    candidate = mutations.clone_assets(original)
    candidate.nodes["shipment"].raw["business_definition"] = "Recorded shipment details"
    committed = mutations.commit_candidate(original, candidate, expected_fingerprint=before)
    assert committed.root == asset_root
    assert committed.nodes["shipment"].raw["business_definition"] == "Recorded shipment details"
    assert load_knowledge_assets(asset_root).nodes["shipment"].raw == committed.nodes["shipment"].raw
    assert mutations.asset_content_fingerprint(original) == before
    assert (asset_root / "sources/snapshots/s1.yaml").read_bytes() == source
    assert (asset_root / "INDEX.md").is_file()
    assert not list(asset_root.parent.glob(f".{asset_root.name}.backup-*"))


def test_deleted_text_file_does_not_reappear_on_reload(asset_root):
    # Text identity is not required to match its old filename.
    (asset_root / "texts/metric.md").rename(asset_root / "texts/old-filename.md")
    original = load_knowledge_assets(asset_root)
    candidate = mutations.clone_assets(original)
    del candidate.texts["metric"]
    committed = mutations.commit_candidate(original, candidate)
    assert not committed.texts
    assert not list((asset_root / "texts").glob("*.md"))
    assert not load_knowledge_assets(asset_root).texts


@pytest.mark.parametrize("change", ["domain", "entry", "field_mapping", "text_link"])
def test_invalid_reference_never_changes_disk_or_memory(asset_root, change):
    original = load_knowledge_assets(asset_root)
    memory_before, disk_before = mutations.asset_content_fingerprint(original), catalog_fingerprint(asset_root)
    candidate = mutations.clone_assets(original)
    if change == "domain":
        candidate.metadata["domains"]["dispatch"]["node_ids"] = ["missing"]
    elif change == "entry":
        candidate.metadata["domains"]["dispatch"].update(node_ids=["calendar"], entry_node_ids=["shipment"])
    elif change == "field_mapping":
        candidate.edges["lineage-shipment"].raw["field_mappings"] = [{"from_field": "missing", "to_field": "id"}]
    else:
        candidate.texts["metric"].raw["links"][0]["target_id"] = "missing"
    with pytest.raises(ValueError):
        mutations.commit_candidate(original, candidate)
    assert catalog_fingerprint(asset_root) == disk_before
    assert mutations.asset_content_fingerprint(original) == memory_before


def test_whole_change_waits_for_all_lock_confirmation(asset_root):
    initial = load_knowledge_assets(asset_root)
    initial.nodes["shipment"].raw["fields"][0]["verification"] = {"locked": True, "note": "Confirmed key"}
    persist_assets_to_disk(initial)
    original = load_knowledge_assets(asset_root)
    disk_before = catalog_fingerprint(asset_root)
    candidate = mutations.clone_assets(original)
    candidate.nodes["shipment"].raw["fields"][0]["comment"] = "Changed key meaning"
    candidate.texts["metric"].body = "A related update in the same transaction"
    diffs = mutations.collect_catalog_lock_diffs(original, candidate)
    assert [diff["target_path"] for diff in diffs] == ["shipment#field.id"]
    with pytest.raises(mutations.LockedCatalogError) as error:
        mutations.commit_candidate(original, candidate)
    assert error.value.diffs == diffs
    assert catalog_fingerprint(asset_root) == disk_before
    committed = mutations.commit_candidate(original, candidate, confirmed_lock_diffs=diffs)
    assert committed.nodes["shipment"].raw["fields"][0]["comment"] == "Changed key meaning"
    assert "same transaction" in committed.texts["metric"].body
    assert "same transaction" not in original.texts["metric"].body


def test_lock_collection_covers_top_level_mount_and_script_version_changes(asset_root):
    original = load_knowledge_assets(asset_root)
    original.texts["metric"].raw["verification"] = {"locked": True, "note": "Confirmed mounts"}
    original.texts["metric"].raw["script_versions"] = [
        {"version_id": "v1", "code_path": "scripts/a.sql", "verification": {"locked": True}}
    ]
    candidate = mutations.clone_assets(original)
    candidate.texts["metric"].raw["links"] = []
    candidate.texts["metric"].raw["script_versions"] = []
    paths = {diff["target_path"] for diff in mutations.collect_catalog_lock_diffs(original, candidate)}
    assert paths == {"metric", "metric#version.v1"}


def test_lock_question_previews_are_bounded_but_confirmation_binds_full_content(asset_root):
    original = load_knowledge_assets(asset_root)
    original.texts["metric"].raw["verification"] = {"locked": True, "note": "Long confirmed description"}
    original.texts["metric"].body = "Very long protected contents. " * 10_000
    candidate = mutations.clone_assets(original)
    candidate.texts["metric"].body += "Changed only at the end"
    diffs = mutations.collect_catalog_lock_diffs(original, candidate)
    question = format_lock_diff_question("metric", diffs)
    assert "Long confirmed description" in question
    assert "preview" in question and len(question) < 2500
    assert diffs[0]["before_fingerprint"] != diffs[0]["after_fingerprint"]
    previous_after = diffs[0]["after_fingerprint"]
    candidate.texts["metric"].body += "Another hidden suffix"
    revised = mutations.collect_catalog_lock_diffs(original, candidate)
    assert revised[0]["after_fingerprint"] != previous_after


def test_stale_expected_fingerprint_or_external_disk_write_rejected(asset_root):
    original = load_knowledge_assets(asset_root)
    candidate = mutations.clone_assets(original)
    candidate.nodes["shipment"].raw["title"] = "Proposed"
    with pytest.raises(mutations.StaleCatalogError):
        mutations.commit_candidate(original, candidate, expected_fingerprint="old")
    external = mutations.clone_assets(original)
    external.nodes["shipment"].raw["title"] = "Written externally"
    persist_assets_to_disk(external)
    with pytest.raises(mutations.StaleCatalogError, match="disk"):
        mutations.commit_candidate(original, candidate)
    assert load_knowledge_assets(asset_root).nodes["shipment"].raw["title"] == "Written externally"


@pytest.mark.parametrize("failure", ["write", "cold_load", "views", "publish"])
def test_failure_in_any_stage_preserves_original(asset_root, monkeypatch, failure):
    original = load_knowledge_assets(asset_root)
    disk_before, memory_before = catalog_fingerprint(asset_root), mutations.asset_content_fingerprint(original)
    candidate = mutations.clone_assets(original)
    candidate.nodes["shipment"].raw["title"] = "Candidate"
    def fail(*args, **kwargs):
        raise OSError("Injected failure")
    if failure == "write":
        monkeypatch.setattr(mutations, "persist_assets_to_disk", fail)
    elif failure == "cold_load":
        real_load = mutations.load_knowledge_assets
        def load(path):
            if Path(path) != asset_root:
                return fail()
            return real_load(path)
        monkeypatch.setattr(mutations, "load_knowledge_assets", load)
    elif failure == "views":
        monkeypatch.setattr("plugins.db_kb.asset_views.write_asset_views", fail)
    else:
        real_replace, count = mutations._replace_directory, 0
        def replace(source, target):
            nonlocal count
            count += 1
            if count == 2:
                return fail()
            return real_replace(source, target)
        monkeypatch.setattr(mutations, "_replace_directory", replace)
    with pytest.raises(OSError, match="Injected"):
        mutations.commit_candidate(original, candidate)
    assert catalog_fingerprint(asset_root) == disk_before
    assert mutations.asset_content_fingerprint(original) == memory_before
    assert not list(asset_root.parent.glob(f".{asset_root.name}.candidate-*"))


def test_concurrent_change_during_staging_is_not_overwritten(asset_root, monkeypatch):
    original = load_knowledge_assets(asset_root)
    candidate = mutations.clone_assets(original)
    candidate.nodes["shipment"].raw["title"] = "Candidate"
    def concurrent_write(*args, **kwargs):
        external = mutations.clone_assets(original)
        external.nodes["shipment"].raw["title"] = "Concurrent update"
        persist_assets_to_disk(external)
    monkeypatch.setattr("plugins.db_kb.asset_views.write_asset_views", concurrent_write)
    with pytest.raises(mutations.StaleCatalogError, match="preparing"):
        mutations.commit_candidate(original, candidate)
    assert load_knowledge_assets(asset_root).nodes["shipment"].raw["title"] == "Concurrent update"
    assert "title" not in original.nodes["shipment"].raw


def test_interrupted_directory_swap_recovers_original(asset_root):
    import shutil
    before = catalog_fingerprint(asset_root)
    parent = asset_root.parent
    temporary = parent / f".{asset_root.name}.candidate-recovery"
    temporary.mkdir()
    stage = temporary / "catalog"
    shutil.copytree(asset_root, stage)
    backup = parent / f".{asset_root.name}.backup-recovery"
    asset_root.rename(backup)
    mutations._write_journal(mutations._journal_path(asset_root), {
        "root": str(asset_root), "backup": str(backup), "stage": str(stage), "candidate_fingerprint": "new",
    })
    mutations.recover_catalog_transaction(asset_root)
    assert catalog_fingerprint(asset_root) == before
    assert not temporary.exists() and not backup.exists()
    assert not mutations._journal_path(asset_root).exists()


def test_pipeline_semantic_candidate_is_written_and_structure_is_guarded(tmp_path):
    _, catalog, _, _ = pipeline_bundle(tmp_path)
    original = load_knowledge_assets(catalog)
    candidate = mutations.clone_assets(original)
    candidate.pipeline_subgraphs["pipe"]["records"]["step"]["semantic"] = {"summary": "New step explanation"}
    committed = mutations.commit_candidate(original, candidate)
    assert committed.pipeline_subgraphs["pipe"]["records"]["step"]["semantic"]["summary"] == "New step explanation"
    changed = mutations.clone_assets(committed)
    changed.pipeline_subgraphs["pipe"]["records"]["input"]["external_node_id"] = "result"
    changed.pipeline_subgraphs["pipe"]["structure_fingerprint"] = structural_fingerprint(changed.pipeline_subgraphs["pipe"])
    with pytest.raises(ValueError, match="frozen"):
        mutations.commit_candidate(committed, changed)
    added = mutations.clone_assets(committed)
    added.nodes["new_pipe"] = DataObjectNode({"node_id": "new_pipe", "fields": [], "object": {"type": "temp_pipeline"}})
    with pytest.raises(ValueError, match="controlled"):
        mutations.commit_candidate(committed, added)


def test_source_version_changes_are_never_an_online_mutation(asset_root):
    original = load_knowledge_assets(asset_root)
    candidate = mutations.clone_assets(original)
    candidate.source_versions["src-v1"].raw["sha256"] = "changed"
    with pytest.raises(ValueError, match="immutable"):
        mutations.commit_candidate(original, candidate, structural_migration=True)


def test_competing_process_lock_rejects_before_mutation(asset_root):
    original = load_knowledge_assets(asset_root)
    before = catalog_fingerprint(asset_root)
    with mutations._process_lock(asset_root):
        with pytest.raises(mutations.StaleCatalogError, match="in progress"):
            mutations.commit_candidate(original, mutations.clone_assets(original))
    assert catalog_fingerprint(asset_root) == before


def test_missing_recovery_backup_does_not_destroy_last_candidate(asset_root):
    import shutil
    temporary = asset_root.parent / f".{asset_root.name}.candidate-last-copy"
    temporary.mkdir()
    stage = temporary / "catalog"
    asset_root.rename(stage)
    backup = asset_root.parent / f".{asset_root.name}.backup-missing"
    mutations._write_journal(mutations._journal_path(asset_root), {
        "root": str(asset_root), "backup": str(backup), "stage": str(stage),
        "candidate_fingerprint": "new", "had_original": True,
    })
    with pytest.raises(mutations.StaleCatalogError, match="lost its original backup"):
        mutations.recover_catalog_transaction(asset_root)
    assert stage.is_dir() and mutations._journal_path(asset_root).is_file()
    # Restore the synthetic fixture after proving recovery retained its data.
    stage.rename(asset_root)
    shutil.rmtree(temporary)
    mutations._journal_path(asset_root).unlink()


def test_controlled_external_identity_migration_publishes_all_pipeline_references(tmp_path):
    _, catalog, _, _ = pipeline_bundle(tmp_path)
    original = load_knowledge_assets(catalog)
    candidate = mutations.clone_assets(original)
    node = candidate.nodes.pop("raw")
    node.raw["node_id"] = "raw_alias"
    candidate.nodes["raw_alias"] = node
    for edge in candidate.edges.values():
        if edge.raw.get("from_node_id") == "raw":
            edge.raw["from_node_id"] = "raw_alias"
    for text in candidate.texts.values():
        for link in text.raw.get("links", []):
            if link.get("target_type") == "node" and link.get("target_id") == "raw":
                link["target_id"] = "raw_alias"
    graph = candidate.pipeline_subgraphs["pipe"]
    graph["records"]["input"]["external_node_id"] = "raw_alias"
    graph["boundaries"][0]["external_node_id"] = "raw_alias"
    graph["structure_fingerprint"] = structural_fingerprint(graph)
    committed = mutations.commit_candidate(original, candidate, structural_migration=True)
    assert committed.pipeline_subgraphs["pipe"]["boundaries"][0]["external_node_id"] == "raw_alias"
    assert committed.edges["pin"].raw["from_node_id"] == "raw_alias"
    assert "raw" in original.nodes and "raw_alias" not in original.nodes
