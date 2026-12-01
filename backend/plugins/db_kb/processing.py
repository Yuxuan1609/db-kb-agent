"""Offline preparation and CLI for table-centred M0-M3 asset processing.

The bundle is an immutable candidate input plus task/patch contracts. No LLM
is called and no active workspace or source material is modified.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile

import yaml

from core.config_loader import get_section
from .asset_loader import load_knowledge_assets, resolve_catalog_manifest
from .corpus_organizer import export_corpus_baseline_bundle
from .processing_contracts import (
    SCHEMA_VERSION, PLAN_SCHEMA_VERSION, canonical_hash, catalog_fingerprint, compute_plan_id,
    make_patch_template, stable_id, validate_processing_plan,
)


def _json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


class PipelineMigrationPending(ValueError):
    """Unresolved old conclusions must survive disposal of a failed stage."""

    def __init__(self, migration):
        self.migration = deepcopy(migration)
        super().__init__('Pipeline migration requires resolution')


def _yaml(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _write_text(root: Path, raw: dict, body: str, path: Path | None = None) -> None:
    path = path or root / "texts" / f"{raw['text_id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n" + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False) + "---\n" + body,
        encoding="utf-8",
    )


def _merge_unique(left: list, right: list) -> list:
    result = deepcopy(left)
    known = {canonical_hash(item) for item in result}
    for item in right:
        key = canonical_hash(item)
        if key not in known:
            result.append(deepcopy(item))
            known.add(key)
    return result


def _bootstrap_catalog(fresh_root: Path, target: Path, existing: Path | None) -> None:
    """Inherit existing identities; new identities depend on objects, not shards."""
    fresh = load_knowledge_assets(fresh_root)
    if existing is not None:
        shutil.copytree(existing, target)
        prior = load_knowledge_assets(target)
        metadata = deepcopy(prior.metadata)
        nodes = {k: deepcopy(v.raw) for k, v in prior.nodes.items()}
        edges = {k: deepcopy(v.raw) for k, v in prior.edges.items()}
    else:
        target.mkdir(parents=True)
        metadata = deepcopy(fresh.metadata)
        metadata["domains"] = {}
        nodes, edges = {}, {}
    by_fqn = {n.get("object", {}).get("fully_qualified_name"): nid for nid, n in nodes.items()}
    remap = {}
    for old_id, record in sorted(fresh.nodes.items()):
        raw = deepcopy(record.raw)
        fqn = raw["object"]["fully_qualified_name"]
        node_id = by_fqn.get(fqn) or stable_id("node", fqn)
        remap[old_id] = node_id
        if node_id not in nodes:
            raw.update(node_id=node_id, domain_ids=[])
            # The source probes do not establish a deployment environment.
            raw["object"].pop("environment", None)
            nodes[node_id] = raw
            by_fqn[fqn] = node_id
    present = {
        (e["kind"], e.get("from_node_id"), e.get("to_node_id"))
        for e in edges.values() if e["kind"] == "lineage"
    }
    for record in fresh.edges.values():
        raw = deepcopy(record.raw)
        raw["from_node_id"] = remap[raw["from_node_id"]]
        raw["to_node_id"] = remap[raw["to_node_id"]]
        key = (raw["kind"], raw["from_node_id"], raw["to_node_id"])
        if key not in present:
            raw["edge_id"] = stable_id("edge", key)
            edges[raw["edge_id"]] = raw
            present.add(key)
    manifest_path = resolve_catalog_manifest(target) or target / "catalog.yaml"
    _yaml(manifest_path, metadata)
    _yaml(target / "graph/nodes.yaml", {"nodes": [nodes[k] for k in sorted(nodes)]})
    _yaml(target / "graph/edges.yaml", {"edges": [edges[k] for k in sorted(edges)]})
    (target / "sources/snapshots").mkdir(parents=True, exist_ok=True)
    (target / "texts").mkdir(exist_ok=True)


def _attach_field_evidence(root: Path, evidence: dict) -> None:
    from .reactive_graph import normalize_verification_record

    assets = load_knowledge_assets(root)
    nodes = {nid: deepcopy(record.raw) for nid, record in assets.nodes.items()}
    table_nodes = {n.get("object", {}).get("fully_qualified_name"): n for n in nodes.values()}
    for table, fields in evidence["fields_by_table"].items():
        if table not in table_nodes:
            continue
        node = table_nodes[table]
        known = {f["field_id"]: f for f in node.get("fields", [])}
        for field in fields:
            if field["field_id"] not in known:
                known[field["field_id"]] = deepcopy(field)
            else:
                old = known[field["field_id"]]
                merged = _merge_unique(old.get("evidence", []), field.get("evidence", []))
                verification = normalize_verification_record(old.get('verification'))
                if verification and verification['locked'] and merged != old.get('evidence', []):
                    evidence.setdefault('diagnostics', []).append({
                        'code': 'locked_field_evidence_preserved', 'node_id': node['node_id'],
                        'field_id': field['field_id'],
                        'message': 'Inherited locked field retained; new evidence remains in the evidence store for review.',
                    })
                else:
                    old["evidence"] = merged
        node["fields"] = list(known.values())
    for unit in evidence["units"]:
        ref = {"source_version_id": unit["source_version_id"], "locator": unit["locator"]}
        for table in unit.get("target_tables", []):
            if table in table_nodes:
                node = table_nodes[table]
                node["evidence"] = _merge_unique(node.get("evidence", []), [ref])
    _yaml(root / "graph/nodes.yaml", {"nodes": [nodes[n] for n in sorted(nodes)]})


def _bind_text_evidence(root: Path, evidence: dict) -> None:
    """Bind original/script identity before registering steps or column facts."""
    assets = load_knowledge_assets(root)
    # Preserve script-family identity; code hashes only help match legacy assets.
    script_by_hash = {}
    script_by_family = {}
    inherited_by_evidence = {}

    def evidence_key(ref: dict) -> str:
        # unit_id is a reading convenience; source and locator identify evidence.
        return canonical_hash({k: ref.get(k) for k in ("source_version_id", "locator")})

    for text in assets.texts.values():
        family = text.raw.get("processing_family_key")
        if family:
            script_by_family.setdefault(family, set()).add(text.text_id)
        for version in text.raw.get("script_versions", []):
            script_by_hash.setdefault(version["content_sha256"], set()).add(text.text_id)
        if text.raw.get("kind") != "script":
            for ref in text.raw.get("evidence", []):
                inherited_by_evidence.setdefault(evidence_key(ref), set()).add(text.text_id)
    paths_by_id = {}
    for path in (root / "texts").glob("*.md"):
        front = path.read_text(encoding="utf-8").split("---", 2)
        if len(front) == 3:
            paths_by_id[yaml.safe_load(front[1])["text_id"]] = path
    id_map = {}
    texts = {tid: {"raw": deepcopy(t.raw), "body": t.body} for tid, t in assets.texts.items()}
    entries = [*evidence.get("script_texts", []), *evidence.get("text_assets", [])]
    # Builders may expose all text kinds in text_assets; process each ID once.
    entries = list({e["raw"]["text_id"]: e for e in entries}.values())
    for entry in entries:
        raw = deepcopy(entry["raw"])
        old_id = raw["text_id"]
        family = entry.get("family_key")
        if family:
            raw["processing_family_key"] = family
        matches = {old_id} if old_id in texts else set(script_by_family.get(family, set()))
        if not matches and raw.get("kind") == "script":
            matches = {
                text_id for v in raw.get("script_versions", [])
                for text_id in script_by_hash.get(v["content_sha256"], set())
                if assets.texts[text_id].raw.get("processing_family_key") in (None, family)
            }
        if not matches and raw.get("kind") != "script":
            matches = {
                text_id for ref in raw.get("evidence", [])
                if evidence_key(ref) in inherited_by_evidence
                for text_id in inherited_by_evidence[evidence_key(ref)]
            }
        if len(matches) > 1:
            raise ValueError("Source matches multiple inherited text assets; select a canonical text identity first")
        text_id = next(iter(matches), old_id)
        id_map[old_id] = text_id
        raw["text_id"] = text_id
        if text_id in texts:
            existing = texts[text_id]["raw"]
            if family:
                existing.setdefault("processing_family_key", family)
            existing["evidence"] = _merge_unique(existing.get("evidence", []), raw.get("evidence", []))
            hashes = {v["content_sha256"] for v in existing.get("script_versions", [])}
            versions = [v for v in raw.get("script_versions", []) if v["content_sha256"] not in hashes]
            if versions:
                existing.setdefault("script_versions", []).extend(versions)
        else:
            texts[text_id] = {"raw": raw, "body": entry["body"]}
    for text_id, entry in texts.items():
        _write_text(root, entry["raw"], entry["body"], paths_by_id.get(text_id))
    for unit in evidence["units"]:
        if unit.get("text_id") in id_map:
            unit["text_id"] = id_map[unit["text_id"]]
        if "text_ids" in unit:
            unit["text_ids"] = sorted({id_map.get(tid, tid) for tid in unit["text_ids"]})
    for entry in entries:
        entry["raw"]["text_id"] = id_map.get(entry["raw"]["text_id"], entry["raw"]["text_id"])
    document_owners = {}
    for path, document in evidence.get("document_manifest", {}).get("paths", {}).items():
        document["text_id"] = id_map.get(document["text_id"], document["text_id"])
        if document_owners.setdefault(document["text_id"], document["doc_ref"]) != document["doc_ref"]:
            raise ValueError(f"Distinct originals resolve to one inherited text at {path}; an explicit migration is required")
    _json(root / "sources/processing/index.json", evidence)


def prepare_asset_processing(
    source_dir: str | Path, output_dir: str | Path, *,
    candidate_catalog: str | Path | None = None,
    catalog_id: str = "stage2_processing_catalog",
    catalog_title: str | None = None,
    max_shard_tables: int | None = None,
    require_readable: bool = False,
    max_context_chars: int | None = None,
    reserved_chars: int | None = None,
    embedding_adapter=None,
    clustering_strategy=None, clustering_parameters: dict | None = None,
    algorithm_id: str | None = None, algorithm_version: str | None = None,
    schema_alignment: dict | None = None, clustering_algorithm: str | None = None,
    max_execution_shards: int | None = None,
    document_bindings: dict | None = None,
    material_policy: dict | None = None, fixed_partition: dict | None = None,
    business_annotations: list[dict] | None = None,
    ownership_plan: dict | None = None,
) -> dict:
    """Prepare M0-M2 in a fresh bundle. Existing catalogs are inherited read-only."""
    from .processing_evidence import build_processing_evidence, INDEX_PATH, metadata_only_files

    source, output = Path(source_dir).resolve(), Path(output_dir).resolve()
    prior = Path(candidate_catalog).resolve() if candidate_catalog else None
    if not source.is_dir():
        raise ValueError(f"Source directory does not exist: {source}")
    if catalog_title is not None and (not isinstance(catalog_title, str) or not catalog_title.strip()):
        raise ValueError("catalog_title must be a nonempty string")
    if output.exists():
        raise ValueError("Preparation requires a fresh output directory")
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("Processing output and source must be separate directories")
    if prior is not None and (output.is_relative_to(prior) or prior.is_relative_to(output)):
        raise ValueError("Processing output must be separate from inherited catalog")
    config = get_section("knowledge", "processing", default={}) or {}
    parameters = {
        "max_shard_tables": max_shard_tables if max_shard_tables is not None else config.get("max_shard_tables", 12),
        "max_context_chars": max_context_chars if max_context_chars is not None else config.get("max_context_chars", 24000),
        "reserved_chars": reserved_chars if reserved_chars is not None else config.get("reserved_chars", 4000),
        "max_execution_shards": max_execution_shards if max_execution_shards is not None else config.get('max_execution_shards', 50),
    }
    for key, value in parameters.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < (0 if key == "reserved_chars" else 1):
            raise ValueError(f"Invalid processing parameter: {key}")
    if parameters["reserved_chars"] >= parameters["max_context_chars"]:
        raise ValueError("reserved_chars must leave space for evidence")
    metadata_only = metadata_only_files(material_policy)
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".processing-", dir=output.parent)).resolve()
    try:
        bootstrap = stage / "bootstrap"
        export_corpus_baseline_bundle(
            source, bootstrap, catalog_id=catalog_id,
            consolidate_clusters=False, derive_domains=False,
            embedding_adapter=embedding_adapter,
            metadata_only_paths=frozenset(metadata_only),
        )
        corpus = json.loads((bootstrap / "corpus_plan.json").read_text(encoding="utf-8"))
        catalog = stage / "candidate_catalog"
        _bootstrap_catalog(bootstrap / "candidate_catalog", catalog, prior)
        if catalog_title is not None:
            manifest_path = resolve_catalog_manifest(catalog)
            metadata = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            _yaml(manifest_path, {**metadata, "title": catalog_title.strip()})
        initial = load_knowledge_assets(catalog)
        if prior is not None:
            from .processing_documents import validate_inherited_material_roles
            validate_inherited_material_roles(catalog / INDEX_PATH, initial, metadata_only)
        evidence = build_processing_evidence(
            source, catalog, corpus_plan=corpus,
            material_policy=material_policy,
            node_ids_by_table={n.raw["object"]["fully_qualified_name"]: nid for nid, n in initial.nodes.items()
                               if n.raw.get("object", {}).get("fully_qualified_name")},
        )
        if document_bindings is not None:
            from .processing_documents import bind_document_assets
            bind_document_assets(evidence, document_bindings)
            for path, doc in evidence["document_manifest"]["paths"].items():
                previous = initial.texts.get(doc["text_id"])
                if previous and path not in document_bindings and not any(
                    ref.get("source_version_id") in doc["versions"] for ref in previous.raw.get("evidence", [])
                ):
                    raise ValueError(f"Original content changed at {path}; confirm its document binding before reuse")
        _bind_text_evidence(catalog, evidence)
        from .processing_steps import bind_required_consumers, register_steps
        bind_required_consumers(evidence, material_policy)
        assets = load_knowledge_assets(catalog)
        units = []
        for unit in evidence["units"]:
            path = (catalog / unit["text_path"]).resolve()
            if not path.is_relative_to(catalog):
                raise ValueError("Evidence text path escapes catalog")
            units.append({**unit, "text": path.read_text(encoding="utf-8")})
        register_steps(catalog, evidence, units)
        from .processing_facts import enrich_sql_facts
        enrich_sql_facts(catalog, evidence, units)
        _attach_field_evidence(catalog, evidence)
        _json(catalog / INDEX_PATH, evidence)
        assets = load_knowledge_assets(catalog)
        if require_readable and not evidence["units"]:
            report = {"status": "no_readable_materials", "evidence_units": 0}
            _json(stage / "preparation_report.json", report)
        else:
            report = _plan_prepared(stage, assets, corpus, evidence, units, parameters,
                                strategy=clustering_strategy,
                                clustering_parameters=clustering_parameters if clustering_parameters is not None else config.get('clustering', {}),
                                algorithm_id=algorithm_id, algorithm_version=algorithm_version,
                                schema_alignment=schema_alignment if schema_alignment is not None else config.get('schema_alignment'),
                                algorithm=clustering_algorithm or config.get('clustering_algorithm'),
                                fixed_partition=fixed_partition, business_annotations=business_annotations,
                                ownership_plan=ownership_plan, build_pipelines=True,
                                plan_version=PLAN_SCHEMA_VERSION)
        # Only remove our disposable bootstrap, after checking its resolved scope.
        if not bootstrap.resolve().is_relative_to(stage):
            raise ValueError("Unexpected bootstrap path")
        shutil.rmtree(bootstrap)
        stage.rename(output)
        return {**report, "bundle_root": str(output), "candidate_catalog": str(output / "candidate_catalog")}
    except PipelineMigrationPending as exc:
        pending = {'schema_version': 'pipeline-migration-review/1', 'status': 'pending',
                   'source_dir': str(source), 'inherited_catalog': str(prior) if prior else None,
                   'unpublished_bundle': str(output), 'migration': exc.migration}
        review = output.with_name(output.name + '.migration_pending.' + canonical_hash(pending)[:16] + '.json')
        payload = json.dumps(pending, ensure_ascii=False, indent=2)
        try:
            with review.open('x', encoding='utf-8') as stream:
                stream.write(payload)
        except FileExistsError:
            if review.read_text(encoding='utf-8') != payload:
                raise ValueError(f'Migration review output collision: {review}') from exc
        raise ValueError(f'Pipeline migration requires resolution; review saved to {review}') from exc
    finally:
        if stage.exists():
            if not stage.is_relative_to(output.parent) or not stage.name.startswith(".processing-"):
                raise ValueError("Unexpected preparation staging directory")
            shutil.rmtree(stage)


def _bind_business_annotations(rows, source_files, tasks, assets):
    """Bind material-specific operator statements to frozen originals and physical names."""
    kinds = {'external_producer', 'manual_configuration', 'version_group', 'window', 'ambiguous_definition'}
    seen = set()
    for row in rows:
        required = ('annotation_id', 'reviewer', 'source', 'statement')
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k].strip() for k in required):
            raise ValueError('Business annotation requires identity, reviewer, source and statement')
        if row['annotation_id'] in seen or row.get('kind') not in kinds:
            raise ValueError(f"Duplicate or unsupported business annotation: {row['annotation_id']}")
        seen.add(row['annotation_id'])
        if (not isinstance(row.get('tables'), list) or not row['tables']
                or any(not isinstance(n, str) or '.' not in n for n in row['tables'])):
            raise ValueError('Business annotation requires specific qualified tables')
        originals = row.get('originals')
        if (not isinstance(originals, dict) or not originals
                or any(not isinstance(digest, str) or source_files.get(path) != digest for path, digest in originals.items())):
            raise ValueError(f"Business annotation has missing or changed originals: {row['annotation_id']}")
    for task in tasks:
        names = {assets.nodes[n].raw['object'].get('fully_qualified_name')
                 for n in task['owned_node_ids'] + task['readonly_node_ids']}
        matches = [r for r in rows if names.intersection(r['tables'])]
        if matches:
            task['business_annotations'] = matches


def _project_catalog_pipelines(stage, catalog, assets, corpus, evidence):
    from .pipeline_graph import build_pipeline_graph

    projected = build_pipeline_graph(
        {nid: node.raw for nid, node in assets.nodes.items()},
        {eid: edge.raw for eid, edge in assets.edges.items()}, corpus, evidence,
        previous_subgraphs=assets.pipeline_subgraphs,
        text_assets={tid: text.raw for tid, text in assets.texts.items()}, metadata=assets.metadata)
    _json(stage / 'pipeline_migration.json', projected['migration'])
    if projected['migration']['pending']:
        # Do not relabel an unresolved old compressed dependency as direct.
        # The fresh bundle is not published and the original is untouched.
        raise PipelineMigrationPending(projected['migration'])
    metadata = deepcopy(assets.metadata)
    if projected['subgraphs']:
        metadata['required_capabilities'] = sorted(set(metadata.get('required_capabilities', [])) | {'pipeline_subgraph/1'})
    _yaml(resolve_catalog_manifest(catalog), metadata)
    _yaml(catalog / 'graph/nodes.yaml', {'nodes': list(projected['nodes'].values())})
    _yaml(catalog / 'graph/edges.yaml', {'edges': list(projected['edges'].values())})
    for node_id, graph in projected['subgraphs'].items():
        _json(catalog / f'graph/pipelines/{node_id}.json', graph)
    return load_knowledge_assets(catalog)


def _plan_prepared(stage, assets, corpus, evidence, units, parameters, *, strategy=None,
                   clustering_parameters=None, algorithm_id=None, algorithm_version=None,
                   schema_alignment=None, algorithm=None, fixed_partition=None, business_annotations=None,
                   ownership_plan=None, build_pipelines=False, plan_version=None):
    from .processing_planner import build_processing_tasks
    from .shard_clustering.integration import MACRO_ALGORITHMS, build_input, cluster_assets, apply_to_corpus

    catalog = stage / 'candidate_catalog'
    is_macro = (algorithm in MACRO_ALGORITHMS) or (algorithm_id in MACRO_ALGORITHMS)
    documents_only = bool(units) and not assets.nodes and all(u['kind'] == 'document' for u in units)
    if is_macro and documents_only and strategy is None:
        from .shard_clustering.registry import DEFAULT_ALGORITHM_ID
        algorithm, algorithm_id, algorithm_version = DEFAULT_ALGORITHM_ID, None, None
        clustering_parameters = {}
        is_macro = False
    if ownership_plan is not None and ownership_plan.get('plan_id') != compute_plan_id(ownership_plan):
        raise ValueError('Inherited ownership plan content does not match plan_id')
    cluster_units = [u for u in units if u["kind"] != "sql_step"]
    _json(stage / 'initial_corpus_plan.json', corpus)
    if build_pipelines and is_macro:
        assets = _project_catalog_pipelines(stage, catalog, assets, corpus, evidence)
        _json(stage / 'pipeline_classification_input.json', build_input(
            assets, corpus, cluster_units, script_texts=evidence.get('script_texts', [])))
    cluster_limit = parameters.get('max_execution_shards', 50)
    capacity_mode = is_macro and (clustering_parameters or {}).get('hard_char_limit') is not None
    if capacity_mode:
        # A count-based merge here would undo the capacity split for large inputs.
        cluster_limit = max(cluster_limit, len(assets.nodes))
    context, result, clustering = cluster_assets(assets, corpus, units if is_macro else cluster_units, strategy=strategy,
                                                parameters=clustering_parameters,
                                                algorithm_id=algorithm_id, algorithm_version=algorithm_version,
                                                script_texts=evidence.get('script_texts', []), schema_alignment=schema_alignment,
                                                algorithm=algorithm, max_clusters=cluster_limit,
                                                fixed_partition=fixed_partition)
    if capacity_mode:
        parameters = {**parameters, 'max_execution_shards': max(parameters.get('max_execution_shards', 50),
                                                                len(result['clusters']))}
    if documents_only:
        clustering['material_scope'] = 'documents_only'
    corpus = apply_to_corpus(corpus, context, result, clustering)
    node_owner_basis = None
    if is_macro:
        from .clustering_lab.operational import attach_sources
        selected, decisions = attach_sources(
            assets, result['clusters'], units, ownership_plan or {'ownership': {'nodes': {}}})
        planned = build_processing_tasks(
            assets, corpus, units, clustering_result=result,
            step_worklists=bool(evidence.get("sql_step_index_version")),
            macro_partition=True, noncore_owner_overrides=selected,
            text_owner_overrides=clustering.get('text_owner_overrides'), **parameters)
        node_owner_basis = {}
        for row in decisions:
            actual = planned['ownership']['nodes'][row['node_id']]
            candidates = {c['shard_id'] for c in row['candidates']}
            node_owner_basis[row['node_id']] = {
                'owner_shard_id': actual,
                'basis': 'proven_consumer_attachment' if actual in candidates else 'unproven_maintenance_fallback',
                'business_consumption_verified': actual in candidates,
                'proven_candidate_shards': sorted(candidates),
                'unknown_proofs': row['unknown_proofs'],
                'table': row['table'],
            }
        for task in planned['tasks']:
            task_basis = {
                nid: node_owner_basis[nid]
                for nid in task['owned_node_ids']
                if nid in node_owner_basis
            }
            if task_basis:
                task['node_owner_basis'] = task_basis
    else:
        planned = build_processing_tasks(assets, corpus, units, clustering_result=result,
                                         step_worklists=bool(evidence.get("sql_step_index_version")),
                                         inherited_plan=ownership_plan if not build_pipelines else None, **parameters)
        if build_pipelines:
            inherited = ownership_plan or planned
            assets = _project_catalog_pipelines(stage, catalog, assets, corpus, evidence)
            planned = build_processing_tasks(assets, corpus, units, clustering_result=result,
                                             step_worklists=bool(evidence.get('sql_step_index_version')),
                                             inherited_plan=inherited, **parameters)
            _json(stage / 'pipeline_classification_input.json', build_input(
                assets, corpus, cluster_units, script_texts=evidence.get('script_texts', [])))
    alignment = clustering.get('schema_alignment')
    if alignment:
        for task in planned['tasks']:
            visible = set(task['owned_node_ids']) | set(task['readonly_node_ids'])
            task['schema_alignment'] = {
                'config_id': alignment['config_id'],
                'groups': [g for g in alignment['groups'] if visible.intersection(g['native_ids'])],
                'schema_config': alignment['config'],
                'name_policy': 'Canonical names are logical grouping keys. Query physical names from asset objects; endpoint availability may differ.'}
    if plan_version == PLAN_SCHEMA_VERSION or assets.pipeline_subgraphs:
        from .sql_materials import plan_sql_read, plan_sql_versions
        by_unit = {u['unit_id']: u for u in units}
        for task in planned['tasks']:
            reading, ranges = {}, {}
            for uid in task.get('primary_evidence_unit_ids', []):
                unit = by_unit[uid]
                facts = unit.get('sql_structure')
                if facts:
                    initialization = bool(facts['writes']) and all(
                        row.get('write_role') == 'initialization' or
                        (row['op_type'] == 'CREATE_TABLE' and not row['query_block_ids'])
                        for row in facts['writes'])
                    read = plan_sql_read(unit['text'], facts, purpose='structure' if initialization else 'transformation')
                else:
                    read = {'required_ranges': [[0, len(unit['text'])]] if unit['text'] else [],
                            'supports': 'inspection_only', 'fallback': 'No SQL range index; use the natural unit.',
                            'planned_chars': len(unit['text'])}
                ranges[uid], reading[uid] = read['required_ranges'], read
            reading = plan_sql_versions(by_unit, reading, group_mode='write_target')
            ranges = {uid: row['required_ranges'] for uid, row in reading.items()}
            task['primary_evidence_unit_ids'] = sorted(task.get('primary_evidence_unit_ids', []),
                key=lambda uid: ('version_diff' in reading[uid], uid))
            task['required_evidence_ranges'] = ranges
            task['reading_plan'] = reading
            task['planned_range_chars'] = sum(end - start for spans in ranges.values() for start, end in spans)
            workload = task.setdefault('workload', {})
            workload['primary_whole_unit_chars'] = workload.get('primary_chars', sum(by_unit[uid]['char_count'] for uid in ranges))
            workload['primary_chars'] = task['planned_range_chars']
            workload['whole_unit_fallback_count'] = sum(bool(read.get('fallback')) for read in reading.values())
            if 'evidence_chars' in workload:
                workload['on_demand_chars'] = workload['evidence_chars'] - task['planned_range_chars']
    plan = {
            "schema_version": plan_version or (PLAN_SCHEMA_VERSION if assets.pipeline_subgraphs else SCHEMA_VERSION),
            "candidate_catalog": "candidate_catalog",
            "evidence_manifest": "candidate_catalog/sources/processing/index.json",
            "baseline_fingerprint": catalog_fingerprint(catalog),
            "source_fingerprint": evidence["source_fingerprint"],
            "parameters": planned['parameters'],
            "clustering": clustering,
            "tasks": planned["tasks"],
            "ownership": planned["ownership"],
            **({'pipeline_ownership': planned['pipeline_ownership']} if 'pipeline_ownership' in planned else {}),
            **({'node_owner_basis': node_owner_basis} if node_owner_basis is not None else {}),
            "diagnostics": [*corpus.get("diagnostics", []), *evidence.get("diagnostics", []), *planned.get("diagnostics", [])],
        }
    if business_annotations is not None:
        if not isinstance(business_annotations, list):
            raise ValueError("Business annotations must be a list")
        _bind_business_annotations(business_annotations, evidence['source_files'], plan['tasks'], assets)
        plan['business_annotations'] = business_annotations
    plan["plan_id"] = compute_plan_id(plan)
    validate_processing_plan(plan, assets)
    _json(stage / "processing_plan.json", plan)
    _json(stage / "corpus_plan.json", corpus)
    _json(stage / 'clustering_result.json', {'case_id': context['case_id'], 'manifest': clustering, 'result': result})
    for task in plan["tasks"]:
        _json(stage / "shards" / f"{task['shard_id']}_dossier.json", task)
        _json(stage / "patch_templates" / f"{task['shard_id']}.json", make_patch_template(plan, task["shard_id"]))
    report = {
            "schema_version": plan['schema_version'], "plan_id": plan["plan_id"],
            "nodes": len(assets.nodes), "edges": len(assets.edges), "texts": len(assets.texts),
            "sources": len(assets.source_versions), "evidence_units": len(units),
            "tasks": len(plan["tasks"]), "diagnostics": plan["diagnostics"],
            "core_clusters": len(result['clusters']), "clustering": clustering,
            "pipelines": len(assets.pipeline_subgraphs),
            "domain_processing": "deferred", "llm_called": False,
        }
    _json(stage / "preparation_report.json", report)
    return report


def replan_asset_processing(bundle_root, output_dir, *, clustering_parameters=None, **options):
    """Re-use a verified frozen catalog; never reparse sources or execute a model."""
    from .clustering_lab.contracts import contained, read_json, separate, file_hash

    bundle, output = Path(bundle_root).resolve(), separate(output_dir, bundle_root)
    if output.exists():
        raise ValueError('Replanning requires a fresh output directory')
    old = read_json(bundle / 'processing_plan.json')
    catalog = contained(bundle, old['candidate_catalog'])
    if old.get('plan_id') != compute_plan_id(old) or catalog_fingerprint(catalog) != old['baseline_fingerprint']:
        raise ValueError('Frozen processing bundle changed')
    evidence = read_json(contained(bundle, old['evidence_manifest']))
    if canonical_hash(evidence['source_files']) != old['source_fingerprint'] or evidence['source_fingerprint'] != old['source_fingerprint']:
        raise ValueError('Frozen source fingerprint mismatch')
    for source in evidence['sources']:
        if file_hash(contained(catalog, source['snapshot_path'])) != source['sha256']:
            raise ValueError('Source snapshot changed')
    units = []
    for unit in evidence['units']:
        path = contained(catalog, unit['text_path'])
        if file_hash(path) != unit['text_sha256']:
            raise ValueError('Evidence changed')
        units.append({**unit, 'text': path.read_text(encoding='utf-8')})
    parameters = {key: old['parameters'][key] for key in ('max_shard_tables', 'max_context_chars', 'reserved_chars')}
    parameters['max_execution_shards'] = options.pop('max_execution_shards', old['parameters'].get('max_execution_shards', 50))
    previous_alignment = old.get('clustering', {}).get('schema_alignment') or {}
    options.setdefault('schema_alignment', previous_alignment.get('config'))
    options.setdefault('algorithm', old.get('clustering', {}).get('algorithm_id'))
    options.setdefault('business_annotations', old.get('business_annotations'))
    options.setdefault('plan_version', old['schema_version'])
    from .shard_clustering.integration import MACRO_ALGORITHMS
    if old['schema_version'] == PLAN_SCHEMA_VERSION and options.get('algorithm') not in MACRO_ALGORITHMS:
        options.setdefault('ownership_plan', old)
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.processing-', dir=output.parent)).resolve()
    try:
        shutil.copytree(catalog, stage / 'candidate_catalog')
        report = _plan_prepared(stage, load_knowledge_assets(stage / 'candidate_catalog'),
                                read_json(bundle / 'corpus_plan.json'), evidence, units, parameters,
                                clustering_parameters=clustering_parameters, **options)
        if catalog_fingerprint(catalog) != old['baseline_fingerprint']:
            raise ValueError('Input catalog changed during replanning')
        stage.rename(output)
        return {**report, 'bundle_root': str(output)}
    finally:
        if stage.exists():
            if not stage.is_relative_to(output.parent) or not stage.name.startswith(".processing-"):
                raise ValueError("Unexpected preparation staging directory")
            shutil.rmtree(stage)


def main() -> None:
    from .shard_clustering.registry import get_registered_strategies

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    review = sub.add_parser("review-results", help="Review result-file candidates before preparation, using names and hashes")
    review.add_argument("source", type=Path)
    review.add_argument("--material-policy", type=Path)
    review.add_argument("--name-term", action="append", help="Substring of the original filename; can be repeated")
    review.add_argument("--output", type=Path, help="Write the review inventory to a new JSON file outside the source")
    refresh = sub.add_parser('refresh-views', help='Regenerate derived views for an unchanged compiled Catalog')
    refresh.add_argument('catalog', type=Path)
    prepare = sub.add_parser("prepare", help="prepare an offline M0-M2 bundle")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("output", type=Path)
    prepare.add_argument("--candidate-catalog", type=Path)
    prepare.add_argument("--ownership-plan", type=Path, help="Frozen prior plan whose physical asset owners are retained")
    prepare.add_argument("--assembly", action="store_true", help="Allocate document-level TextAssets for shard returns")
    prepare.add_argument("--document-bindings", type=Path, help="Confirmed original paths mapped to {doc_ref, title}")
    prepare.add_argument("--material-policy", type=Path, help="Material-specific metadata-only source paths and SHA256 digests")
    prepare.add_argument("--max-shard-tables", type=int)
    prepare.add_argument("--max-context-chars", type=int)
    prepare.add_argument("--reserved-chars", type=int)
    prepare.add_argument('--clustering-parameters', type=Path, help='Deterministic strategy parameters JSON')
    replan = sub.add_parser('replan', help='Replace task boundaries using a frozen catalog, no LLM')
    replan.add_argument('bundle', type=Path)
    replan.add_argument('output', type=Path)
    replan.add_argument('--clustering-parameters', type=Path)
    for command in (prepare, replan):
        command.add_argument('--fixed-partition', type=Path, help='Freeze reviewed anchor_v2 core groups for a controlled replay')
        command.add_argument('--business-annotations', type=Path, help='Reviewed material-specific statements bound to exact original hashes')
        command.add_argument('--schema-alignment', type=Path, help='Material-scoped migration/equivalent schema JSON')
        command.add_argument('--algorithm', choices=sorted(get_registered_strategies()),
                             help='Registered strategy; production requires complete core coverage')
        command.add_argument('--max-execution-shards', type=int)
    read = sub.add_parser("read-evidence", help="read a bounded range of registered evidence")
    read.add_argument("bundle", type=Path)
    read.add_argument("unit_id")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--max-chars", type=int, default=8000)
    compile_cmd = sub.add_parser("compile", help="validate and compile synthetic/agent patches (M3)")
    compile_cmd.add_argument("bundle", type=Path)
    compile_cmd.add_argument("output", type=Path)
    compile_cmd.add_argument("patches", type=Path, nargs="+")
    compile_cmd.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    if args.command == 'refresh-views':
        from .processing_compiler import refresh_compiled_views
        result = refresh_compiled_views(args.catalog)
    elif args.command == "review-results":
        from .processing_evidence import review_result_files
        policy = json.loads(args.material_policy.read_text(encoding="utf-8-sig")) if args.material_policy else None
        result = review_result_files(args.source, policy, args.name_term)
        if args.output:
            if args.output.exists() or args.output.resolve().is_relative_to(args.source.resolve()):
                parser.error("Choose a new review file outside the source directory")
            _json(args.output, result)
            result = {"output": str(args.output.resolve()), "files": len(result["files"])}
    elif args.command == 'replan':
        options = {}
        if args.fixed_partition:
            options['fixed_partition'] = json.loads(args.fixed_partition.read_text(encoding='utf-8-sig'))
        if args.business_annotations:
            options['business_annotations'] = json.loads(args.business_annotations.read_text(encoding='utf-8-sig'))
        if args.schema_alignment:
            options['schema_alignment'] = json.loads(args.schema_alignment.read_text(encoding='utf-8'))
        if args.algorithm:
            options['algorithm'] = args.algorithm
        if args.max_execution_shards is not None:
            options['max_execution_shards'] = args.max_execution_shards
        result = replan_asset_processing(args.bundle, args.output,
                                        clustering_parameters=json.loads(args.clustering_parameters.read_text(encoding='utf-8')) if args.clustering_parameters else None,
                                        **options)
    elif args.command == "prepare":
        result = prepare_asset_processing(
            args.source, args.output, candidate_catalog=args.candidate_catalog,
            ownership_plan=json.loads(args.ownership_plan.read_text(encoding='utf-8-sig')) if args.ownership_plan else None,
            max_shard_tables=args.max_shard_tables, max_context_chars=args.max_context_chars,
            reserved_chars=args.reserved_chars,
            clustering_parameters=json.loads(args.clustering_parameters.read_text(encoding='utf-8')) if args.clustering_parameters else None,
            schema_alignment=json.loads(args.schema_alignment.read_text(encoding='utf-8')) if args.schema_alignment else None,
            clustering_algorithm=args.algorithm, max_execution_shards=args.max_execution_shards,
            fixed_partition=json.loads(args.fixed_partition.read_text(encoding='utf-8-sig')) if args.fixed_partition else None,
            business_annotations=json.loads(args.business_annotations.read_text(encoding='utf-8-sig')) if args.business_annotations else None,
            document_bindings=(json.loads(args.document_bindings.read_text(encoding="utf-8-sig"))
                               if args.document_bindings else {} if args.assembly else None),
            material_policy=json.loads(args.material_policy.read_text(encoding="utf-8-sig")) if args.material_policy else None,
        )
    elif args.command == "read-evidence":
        from .processing_evidence import read_processing_evidence
        result = read_processing_evidence(args.bundle / "candidate_catalog", args.unit_id,
                                          offset=args.offset, max_chars=args.max_chars)
    else:
        from .processing_compiler import compile_semantic_patches
        patches = [json.loads(p.read_text(encoding="utf-8")) for p in args.patches]
        result = compile_semantic_patches(args.bundle, patches, args.output, preview=args.preview)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
