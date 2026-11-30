from __future__ import annotations

from collections import OrderedDict, defaultdict
from copy import deepcopy
from pathlib import Path
import hashlib
import re
import threading
from typing import Any
import yaml

from plugins.db_kb.asset_model import (
    DataObjectNode,
    KnowledgeAssets,
    ObjectRelationEdge,
    SourceVersion,
    TextAsset,
)

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_EDGE_KINDS = {"association", "lineage"}
_LINK_ROLES = {"describes", "constrains", "exemplifies", "supersedes"}
_VALIDATION_STATUSES = {
    "unexecuted",
    "static_checked",
    "sample_validated",
    "target_validated",
}
_BASIS_VALUES = {
    "verified",
    "direct",
    "inferred",
    "pending",
    "conflict",
    "unknown",
    "inferred_from_join",
}
_POSITION_STAGES = {
    "upstream",
    "reference",
    "intermediate",
    "result",
    "unknown",
}


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

# Repeated cold validation/loads often read the same large graph YAML. Cache only
# parsing, keyed by the full input bytes; all Catalog validation still runs.
_YAML_CACHE_MIN_BYTES = 256 * 1024
_YAML_CACHE_MAX_BYTES = 12 * 1024 * 1024
_YAML_CACHE_MAX_ENTRIES = 8
_YAML_PARSE_CACHE: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()
_YAML_CACHE_LOCK = threading.Lock()


def _yaml(path: Path) -> dict[str, Any]:
    payload = path.read_bytes()
    cacheable = _YAML_CACHE_MIN_BYTES <= len(payload) <= _YAML_CACHE_MAX_BYTES
    key = hashlib.sha256(payload).hexdigest() if cacheable else None
    if key is not None:
        with _YAML_CACHE_LOCK:
            cached = _YAML_PARSE_CACHE.get(key)
            if cached is not None:
                _YAML_PARSE_CACHE.move_to_end(key)
        if cached is not None:
            # Callers mutate their records; the cached parse must stay private.
            return deepcopy(cached[1])
    value = yaml.load(payload.decode("utf-8"), Loader=_YAML_LOADER)
    if not isinstance(value, dict):
        raise ValueError(f"Expected mapping: {path}")
    if key is not None:
        snapshot = deepcopy(value)
        with _YAML_CACHE_LOCK:
            _YAML_PARSE_CACHE[key] = (len(payload), snapshot)
            _YAML_PARSE_CACHE.move_to_end(key)
            while (len(_YAML_PARSE_CACHE) > _YAML_CACHE_MAX_ENTRIES
                   or sum(row[0] for row in _YAML_PARSE_CACHE.values()) > _YAML_CACHE_MAX_BYTES):
                _YAML_PARSE_CACHE.popitem(last=False)
    return value


def _records(rows, key: str, factory, path: Path):
    if not isinstance(rows, list):
        raise ValueError(f"{key} must be a list: {path}")
    result = {}
    for index, raw in enumerate(rows):
        if not isinstance(raw, dict):
            raise ValueError(f"{key}[{index}] must be a mapping: {path}")
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"Missing or invalid {key} at {key}[{index}]: {path}")
        if value in result:
            raise ValueError(f"Duplicate {key}: {value}")
        result[value] = factory(raw)
    return result


def _search_dump(raw: dict[str, Any], body: str = "") -> str:
    text = yaml.dump(raw, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False)
    return f"{text}\n{body}" if body else text


def _validate_domain_ids(
    raw: dict[str, Any], label: str, metadata: dict[str, Any], path: Path
) -> None:
    values = raw.get("domain_ids", [])
    if not isinstance(values, list):
        raise ValueError(f"domain_ids for {label} must be a list: {path}")
    domains = metadata.get("domains", {})
    for index, domain in enumerate(values):
        if not isinstance(domain, str) or not domain:
            raise ValueError(
                f"domain_ids[{index}] for {label} must be a non-empty string: {path}"
            )
        if domain not in domains:
            raise ValueError(f"Unknown domain {domain} for {label}: {path}")


def _validate_basis(raw: dict[str, Any], label: str, path: Path) -> None:
    if "basis" not in raw:
        return
    basis = raw["basis"]
    if not isinstance(basis, str) or basis not in _BASIS_VALUES:
        raise ValueError(
            f"Invalid basis {basis!r} for {label}; must be one of "
            f"{sorted(_BASIS_VALUES)}: {path}"
        )


def _validate_optional_str(
    raw: dict[str, Any], key: str, label: str, path: Path
) -> None:
    if key not in raw:
        return
    value = raw[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"{key} for {label} must be a non-empty string: {path}"
        )


def _validate_effect_outlook(
    raw: dict[str, Any], label: str, path: Path
) -> None:
    if "effect_outlook" not in raw:
        return
    outlook = raw["effect_outlook"]
    if isinstance(outlook, str):
        if not outlook.strip():
            raise ValueError(
                f"effect_outlook for {label} must be a non-empty string or mapping: {path}"
            )
        return
    if isinstance(outlook, dict):
        text = outlook.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(
                f"effect_outlook.text for {label} must be a non-empty string: {path}"
            )
        _validate_basis(outlook, f"{label} effect_outlook", path)
        return
    raise ValueError(
        f"effect_outlook for {label} must be a non-empty string or mapping: {path}"
    )


def _validate_position(raw: dict[str, Any], label: str, path: Path) -> None:
    if "position" not in raw:
        return
    pos = raw["position"]
    if not isinstance(pos, dict):
        raise ValueError(f"position for {label} must be a mapping: {path}")
    stage = pos.get("stage")
    if not isinstance(stage, str) or stage not in _POSITION_STAGES:
        raise ValueError(
            f"Invalid position.stage {stage!r} for {label}; must be one of "
            f"{sorted(_POSITION_STAGES)}: {path}"
        )
    _validate_basis(pos, f"{label} position", path)


def _validate_evidence(value, label: str, path: Path) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list: {path}")
    source_ids = []
    for index, ref in enumerate(value):
        if not isinstance(ref, dict):
            raise ValueError(f"{label}[{index}] must be a mapping: {path}")
        source_id = ref.get("source_version_id")
        if not isinstance(source_id, str) or not source_id:
            raise ValueError(
                f"{label}[{index}].source_version_id must be a non-empty string: {path}"
            )
        if not isinstance(ref.get("locator"), dict):
            raise ValueError(f"{label}[{index}].locator must be a mapping: {path}")
        source_ids.append(source_id)
    return source_ids


def _validate_edge(
    edge: ObjectRelationEdge, nodes: dict[str, DataObjectNode], path: Path
) -> None:
    raw = edge.raw
    edge_id = edge.edge_id
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _EDGE_KINDS:
        raise ValueError(
            f"Invalid edge {edge_id}: kind must be 'association' or 'lineage', "
            f"got {kind!r}: {path}"
        )
    if kind == "association":
        node_ids = raw.get("node_ids")
        if not isinstance(node_ids, list) or len(node_ids) < 2:
            raise ValueError(
                f"Invalid edge {edge_id}: node_ids must be a list of at least "
                f"two node ids: {path}"
            )
        seen = set()
        for index, node_id in enumerate(node_ids):
            if not isinstance(node_id, str) or not node_id:
                raise ValueError(
                    f"Invalid edge {edge_id}: node_ids[{index}] must be a "
                    f"non-empty string: {path}"
                )
            if node_id in seen:
                raise ValueError(
                    f"Invalid edge {edge_id}: duplicate node id {node_id!r} "
                    f"in node_ids: {path}"
                )
            seen.add(node_id)
    else:
        for field in ("from_node_id", "to_node_id"):
            value = raw.get(field)
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"Invalid edge {edge_id}: {field} must be a non-empty "
                    f"string: {path}"
                )
    if "transformation_id" in raw:
        transformation_id = raw["transformation_id"]
        if not isinstance(transformation_id, str) or not transformation_id:
            raise ValueError(
                f"Invalid edge {edge_id}: transformation_id must be a "
                f"non-empty string: {path}"
            )
    missing = edge.endpoints - set(nodes)
    if missing:
        raise ValueError(
            f"Unknown node reference {sorted(missing)} for edge {edge_id}: {path}"
        )
    _validate_basis(raw, f"edge {edge_id}", path)
    _validate_effect_outlook(raw, f"edge {edge_id}", path)
    if "field_mappings" in raw:
        mappings = raw["field_mappings"]
        if not isinstance(mappings, list):
            raise ValueError(
                f"field_mappings for edge {edge_id} must be a list: {path}"
            )
        for index, mapping in enumerate(mappings):
            if not isinstance(mapping, dict):
                raise ValueError(
                    f"field_mappings[{index}] for edge {edge_id} must be a mapping: {path}"
                )
            _validate_basis(
                mapping, f"edge {edge_id} field_mappings[{index}]", path
            )
            _validate_optional_str(
                mapping, "note", f"edge {edge_id} field_mappings[{index}]", path
            )


def _load_text(
    path: Path, root: Path, metadata: dict[str, Any], script_version_ids: set[str]
) -> tuple[TextAsset, list[str]]:
    match = _FRONTMATTER.match(path.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f"Missing YAML frontmatter: {path}")
    raw = yaml.load(match.group(1), Loader=_YAML_LOADER)
    if not isinstance(raw, dict):
        raise ValueError(f"frontmatter must be a mapping: {path}")
    text_id = raw.get("text_id")
    if not isinstance(text_id, str) or not text_id:
        raise ValueError(f"text_id must be a non-empty string: {path}")
    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind:
        raise ValueError(f"kind must be a non-empty string: {path}")
    _validate_domain_ids(raw, f"text {text_id}", metadata, path)
    _validate_basis(raw, f"text {text_id}", path)
    links = raw.get("links", [])
    if not isinstance(links, list):
        raise ValueError(f"links for text {text_id} must be a list: {path}")
    for index, link in enumerate(links):
        if not isinstance(link, dict):
            raise ValueError(
                f"links[{index}] for text {text_id} must be a mapping: {path}"
            )
        for field in ("target_type", "target_id"):
            value = link.get(field)
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"links[{index}].{field} for text {text_id} "
                    f"must be a non-empty string: {path}"
                )
        if link.get("role") not in _LINK_ROLES:
            raise ValueError(
                f"Invalid link role {link.get('role')!r} in text {text_id} "
                f"links[{index}]: {path}"
            )
    claims = raw.get("claims", [])
    if not isinstance(claims, list):
        raise ValueError(f"claims for text {text_id} must be a list: {path}")
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict):
            raise ValueError(
                f"claims[{index}] for text {text_id} must be a mapping: {path}"
            )
        _validate_basis(claim, f"text {text_id} claims[{index}]", path)
    script_versions = raw.get("script_versions", [])
    if not isinstance(script_versions, list):
        raise ValueError(f"script_versions for text {text_id} must be a list: {path}")
    evidence_sources = []
    if "evidence" in raw:
        evidence_sources.extend(
            _validate_evidence(raw["evidence"], f"text {text_id} evidence", path)
        )
    for index, claim in enumerate(claims):
        if "evidence" in claim:
            evidence_sources.extend(
                _validate_evidence(
                    claim["evidence"], f"text {text_id} claims[{index}].evidence", path
                )
            )
    for index, version in enumerate(script_versions):
        if not isinstance(version, dict):
            raise ValueError(
                f"script_versions[{index}] for text {text_id} must be a mapping: {path}"
            )
        if kind != "script":
            continue
        version_id = version.get("version_id")
        if not isinstance(version_id, str) or not version_id:
            raise ValueError(
                f"script_versions[{index}].version_id for text {text_id} "
                f"must be a non-empty string: {path}"
            )
        if version_id in script_version_ids:
            raise ValueError(f"Duplicate script version: {version_id}")
        script_version_ids.add(version_id)
        code_value = version.get("code_path")
        if not isinstance(code_value, str) or not code_value:
            raise ValueError(
                f"script_versions[{index}].code_path for text {text_id} "
                f"must be a non-empty string: {path}"
            )
        digest_value = version.get("content_sha256")
        if not isinstance(digest_value, str) or not digest_value:
            raise ValueError(
                f"script_versions[{index}].content_sha256 for text {text_id} "
                f"must be a non-empty string: {path}"
            )
        code_path = (root / code_value).resolve()
        if not code_path.is_relative_to(root) or not code_path.is_file():
            raise ValueError(f"Invalid script code path: {code_value}")
        digest = hashlib.sha256(code_path.read_bytes()).hexdigest()
        if digest != digest_value:
            raise ValueError(f"Script hash mismatch: {version_id}")
        validation = version.get("validation")
        if not isinstance(validation, dict):
            raise ValueError(
                f"script_versions[{index}].validation for text {text_id} "
                f"must be a mapping: {path}"
            )
        if validation.get("status") not in _VALIDATION_STATUSES:
            raise ValueError(
                f"Unknown script validation status {validation.get('status')} "
                f"for {version_id}: {path}"
            )
        if "evidence" in version:
            evidence_sources.extend(
                _validate_evidence(
                    version["evidence"],
                    f"text {text_id} script_versions[{index}].evidence",
                    path,
                )
            )
    return TextAsset(raw=raw, body=match.group(2).strip(), file_path=path.relative_to(root).as_posix()), evidence_sources


def source_snapshot_paths(root: Path):
    folder = root / "sources/snapshots"
    # Read original occurrences first, then the committed append batches in publication order.
    return sorted(folder.glob("*.yaml"), key=lambda p: (
        bool(re.fullmatch(r"append-\d{12}-[0-9a-f]{64}", p.stem)), p.name))


def resolve_catalog_manifest(root: Path) -> Path | None:
    for name in ("catalog.yaml", "kb.yaml"):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def load_knowledge_assets(root: Path | str) -> KnowledgeAssets:
    root = Path(root).resolve()
    manifest_path = resolve_catalog_manifest(root)
    if manifest_path is None:
        manifest_path = root / "kb.yaml"
    metadata = _yaml(manifest_path)
    catalog_id = metadata.get("catalog_id") or metadata.get("kb_id")
    if (
        metadata.get("format_version") != "0.2"
        or not isinstance(catalog_id, str)
        or not catalog_id
    ):
        raise ValueError(
            "catalog.yaml/kb.yaml requires catalog_id (or kb_id) and format_version: '0.2'"
        )
    if (
        metadata.get("catalog_id")
        and metadata.get("kb_id")
        and metadata["catalog_id"] != metadata["kb_id"]
    ):
        raise ValueError(
            f"Conflicting catalog_id {metadata['catalog_id']!r} and kb_id {metadata['kb_id']!r}: {manifest_path}"
        )
    metadata["catalog_id"] = catalog_id
    metadata["kb_id"] = catalog_id
    node_path = root / "graph/nodes.yaml"
    edge_path = root / "graph/edges.yaml"
    nodes = _records(
        _yaml(node_path).get("nodes"), "node_id", DataObjectNode, node_path
    )
    edges = _records(
        _yaml(edge_path).get("edges"), "edge_id", ObjectRelationEdge, edge_path
    )

    evidence_refs: list[tuple[str, tuple[str, str]]] = []
    for node in nodes.values():
        fields = node.raw.get("fields", [])
        if not isinstance(fields, list):
            raise ValueError(
                f"fields for node {node.node_id} must be a list: {node_path}"
            )
        seen_fields = set()
        for index, field in enumerate(fields):
            if not isinstance(field, dict):
                raise ValueError(
                    f"fields[{index}] for node {node.node_id} must be a mapping: {node_path}"
                )
            field_id = field.get("field_id")
            if not isinstance(field_id, str) or not field_id:
                raise ValueError(
                    f"fields[{index}].field_id for node {node.node_id} "
                    f"must be a non-empty string: {node_path}"
                )
            if field_id in seen_fields:
                raise ValueError(
                    f"Duplicate field_id {field_id} in node {node.node_id}: {node_path}"
                )
            seen_fields.add(field_id)
            _validate_basis(
                field, f"node {node.node_id} fields[{index}]", node_path
            )
            _validate_optional_str(
                field, "usage_note", f"node {node.node_id} fields[{index}]", node_path
            )
            _validate_optional_str(
                field, "semantic_gap", f"node {node.node_id} fields[{index}]", node_path
            )
            if "evidence" in field:
                for source_id in _validate_evidence(
                    field["evidence"],
                    f"node {node.node_id} fields[{index}].evidence",
                    node_path,
                ):
                    evidence_refs.append((source_id, ("node", node.node_id)))
        _validate_domain_ids(node.raw, f"node {node.node_id}", metadata, node_path)
        if "ui_visible" in node.raw and not isinstance(node.raw["ui_visible"], bool):
            raise ValueError(
                f"ui_visible for node {node.node_id} must be a boolean: {node_path}"
            )
        _validate_basis(node.raw, f"node {node.node_id}", node_path)
        _validate_position(node.raw, f"node {node.node_id}", node_path)
        _validate_optional_str(
            node.raw, "business_definition", f"node {node.node_id}", node_path
        )
        _validate_effect_outlook(node.raw, f"node {node.node_id}", node_path)
        if "evidence" in node.raw:
            for source_id in _validate_evidence(
                node.raw["evidence"], f"node {node.node_id} evidence", node_path
            ):
                evidence_refs.append((source_id, ("node", node.node_id)))

    for edge in edges.values():
        _validate_edge(edge, nodes, edge_path)
        if "evidence" in edge.raw:
            for source_id in _validate_evidence(
                edge.raw["evidence"], f"edge {edge.edge_id} evidence", edge_path
            ):
                evidence_refs.append((source_id, ("edge", edge.edge_id)))
        for index, mapping in enumerate(edge.raw.get("field_mappings") or []):
            if isinstance(mapping, dict) and "evidence" in mapping:
                for source_id in _validate_evidence(
                    mapping["evidence"],
                    f"edge {edge.edge_id} field_mappings[{index}].evidence",
                    edge_path,
                ):
                    evidence_refs.append((source_id, ("edge", edge.edge_id)))

    texts = {}
    script_version_ids: set[str] = set()
    for path in sorted((root / "texts").glob("*.md")):
        text, sources = _load_text(path, root, metadata, script_version_ids)
        if text.text_id in texts:
            raise ValueError(f"Duplicate text_id: {text.text_id}")
        texts[text.text_id] = text
        for source_id in sources:
            evidence_refs.append((source_id, ("text", text.text_id)))

    source_versions = {}
    source_paths = {}
    occurrences = defaultdict(list)
    for path in source_snapshot_paths(root):
        snapshot = _yaml(path)
        for source_id, record in _records(
            snapshot.get("versions"), "source_version_id", SourceVersion, path
        ).items():
            if (
                source_id in source_versions
                and source_versions[source_id].raw != record.raw
            ):
                raise ValueError(f"Conflicting source version: {source_id}")
            source_versions[source_id] = record
            source_paths[source_id] = path
        items = snapshot.get("items", [])
        if not isinstance(items, list):
            raise ValueError(f"items must be a list: {path}")
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"items[{index}] must be a mapping: {path}")
            source_id = item.get("source_version_id")
            if not isinstance(source_id, str) or not source_id:
                raise ValueError(
                    f"items[{index}].source_version_id must be a non-empty string: {path}"
                )
            item_occurrences = item.get("occurrences", [])
            if not isinstance(item_occurrences, list):
                raise ValueError(f"items[{index}].occurrences must be a list: {path}")
            for occurrence_index, occurrence in enumerate(item_occurrences):
                if not isinstance(occurrence, dict):
                    raise ValueError(
                        f"items[{index}].occurrences[{occurrence_index}] "
                        f"must be a mapping: {path}"
                    )
            occurrences[source_id].extend(item_occurrences)
    for source_id in occurrences:
        if source_id not in source_versions:
            raise ValueError(f"Unknown source version in occurrence: {source_id}")

    for source_id, record in source_versions.items():
        previous = record.raw.get("supersedes")
        if previous is None:
            continue
        path = source_paths[source_id]
        if not isinstance(previous, str) or not previous:
            raise ValueError(
                f"supersedes for source version {source_id} "
                f"must be a non-empty string: {path}"
            )
        if previous not in source_versions:
            raise ValueError(
                f"Unknown supersedes reference {previous} in {source_id}: {path}"
            )
    for source_id in source_versions:
        seen = set()
        current = source_id
        while current is not None:
            if current in seen:
                raise ValueError(
                    f"Supersede cycle detected at {current}: {source_paths[source_id]}"
                )
            seen.add(current)
            current = source_versions[current].raw.get("supersedes")

    domain_index = defaultdict(set)
    for node in nodes.values():
        for domain in node.raw.get("domain_ids", []):
            domain_index[domain].add(node.node_id)

    text_target_index = defaultdict(set)
    transformation_ids = {
        e.raw["transformation_id"]
        for e in edges.values()
        if e.raw["kind"] == "lineage" and "transformation_id" in e.raw
    }
    for text in texts.values():
        for link in text.raw.get("links", []):
            target = (link["target_type"], link["target_id"])
            target_type, target_id = target
            valid = True
            if target_type == "node":
                valid = target_id in nodes
            elif target_type == "edge":
                valid = target_id in edges
            elif target_type == "text":
                valid = target_id in texts
            elif target_type == "domain":
                valid = target_id in metadata.get("domains", {})
            elif target_type == "field":
                if "#field." in target_id:
                    node_id, separator, field_id = target_id.partition("#field.")
                else:
                    node_id, separator, field_id = target_id.partition(".")
                valid = bool(
                    separator
                    and node_id in nodes
                    and any(
                        f.get("field_id") == field_id
                        for f in nodes[node_id].raw.get("fields", [])
                    )
                )
            elif target_type == "transformation":
                valid = target_id in transformation_ids
            elif target_type == "global":
                valid = target_id == "global"
            else:
                valid = False
            if not valid:
                raise ValueError(f"Unknown text target: {target}")
            text_target_index[target].add(text.text_id)

    pipeline_subgraphs = _load_pipeline_subgraphs(root, metadata, nodes, edges, source_versions)
    for node_id, subgraph in pipeline_subgraphs.items():
        for refs in _nested_evidence(subgraph):
            for source_id in _validate_evidence(refs, f"pipeline {node_id}", node_path):
                evidence_refs.append((source_id, ("node", node_id)))

    evidence_index = defaultdict(set)
    for source_id, owner in evidence_refs:
        evidence_index[source_id].add(owner)
    unknown_sources = set(evidence_index) - set(source_versions)
    if unknown_sources:
        raise ValueError(f"Unknown evidence sources: {sorted(unknown_sources)}")

    return KnowledgeAssets(
        root=root,
        metadata=metadata,
        nodes=nodes,
        edges=edges,
        texts=texts,
        source_versions=source_versions,
        occurrences=dict(occurrences),
        domain_index=dict(domain_index),
        text_target_index=dict(text_target_index),
        evidence_index=dict(evidence_index),
        pipeline_subgraphs=pipeline_subgraphs,
    )


def _nested_evidence(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "evidence":
                yield child
            else:
                yield from _nested_evidence(child)
    elif isinstance(value, list):
        for child in value:
            yield from _nested_evidence(child)


def _load_pipeline_subgraphs(root, metadata, nodes, edges, source_versions):
    import json

    capabilities = metadata.get("required_capabilities", [])
    if not isinstance(capabilities, list) or any(c != "pipeline_subgraph/1" for c in capabilities):
        raise ValueError("Unsupported Catalog required_capabilities")
    subgraphs = {}
    for node_id, node in nodes.items():
        obj = node.raw.get("object", {})
        if obj.get("type") != "temp_pipeline":
            continue
        if "pipeline_subgraph/1" not in capabilities:
            raise ValueError("Pipeline Catalog requires pipeline_subgraph/1 capability")
        if obj.get("fully_qualified_name") or node.raw.get("fields"):
            raise ValueError(f"Pipeline cannot declare physical FQN or fields: {node_id}")
        expected = f"graph/pipelines/{node_id}.json"
        if obj.get("subgraph_ref") != expected:
            raise ValueError(f"Invalid pipeline subgraph reference: {node_id}")
        path = (root / expected).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"Pipeline subgraph escapes Catalog: {node_id}")
        subgraph = json.loads(path.read_text(encoding="utf-8"))
        if subgraph.get("pipeline_node_id") != node_id:
            raise ValueError(f"Pipeline identity mismatch: {node_id}")
        from .pipeline_graph import validate_subgraph

        validate_subgraph(subgraph, nodes={nid: n.raw for nid, n in nodes.items()},
                          source_versions=source_versions)
        subgraphs[node_id] = subgraph
    for edge_id, edge in edges.items():
        raw = edge.raw
        level = raw.get("lineage_level", "direct")
        if level not in {"direct", "pipeline_boundary"}:
            raise ValueError(f"Unknown lineage level: {edge_id}")
        pipelines = edge.endpoints & subgraphs.keys()
        if pipelines and level != "pipeline_boundary":
            raise ValueError(f"Pipeline edge needs boundary level: {edge_id}")
        if level != "pipeline_boundary":
            continue
        if len(pipelines) != 1 or raw.get("field_mappings") or raw.get("join_keys"):
            raise ValueError(f"Invalid pipeline boundary edge: {edge_id}")
        pipeline_id = next(iter(pipelines))
        boundaries = {b["boundary_id"]: b for b in subgraphs[pipeline_id]["boundaries"]}
        refs = raw.get("boundary_refs")
        if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError(f"Pipeline edge needs unique boundary references: {edge_id}")
        direction = "input" if raw["to_node_id"] == pipeline_id else "output"
        external = raw["from_node_id"] if direction == "input" else raw["to_node_id"]
        for ref in refs:
            boundary = boundaries.get(ref)
            if not boundary or boundary["direction"] != direction or boundary["external_node_id"] != external:
                raise ValueError(f"Pipeline boundary endpoint mismatch: {edge_id}/{ref}")
    return subgraphs
