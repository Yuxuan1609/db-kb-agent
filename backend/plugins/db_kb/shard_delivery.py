"""Versioned local graph, coverage and document contribution contract."""
from copy import deepcopy

from .processing_contracts import LEGACY_SCHEMA_VERSION, PLAN_SCHEMA_VERSION

LEGACY_VERSIONS = ("shard-delivery/1", "shard-delivery/2")
VERSION = "shard-delivery/3"
SUPPORTED_VERSIONS = (*LEGACY_VERSIONS, VERSION)
STRING = {"type": "string", "minLength": 1, "pattern": r"\S"}


def _array(item):
    return {"type": "array", "items": item}


def _object(properties, required=None):
    return {"type": "object", "additionalProperties": False, "properties": properties,
            "required": list(properties) if required is None else required}


def _receipts(key, identity=None):
    properties = {key: STRING, **(identity or {}), "status": {"enum": [
        "observed", "insufficient", "readonly_unchecked", "disputed"]},
                  "evidence": {**_array(CITATION), "uniqueItems": True}, "detail": {"type": "string"},
                  "semantic": {"type": "object"}}
    return _array(_object(properties))


EDGE_IDENTITY = {
    "kind": {"enum": ["lineage", "association"]}, "endpoints": _array(STRING),
    "transformation_id": {"type": ["string", "null"]},
}
CHAR_RANGE = {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer", "minimum": 0}}
CITATION = {"oneOf": [STRING, _object({"unit_id": STRING, "char_range": CHAR_RANGE})]}
LINK = _object({"target_type": {"enum": ["node", "field", "edge", "transformation", "text"]},
                "target_id": STRING, "role": {"enum": ["describes", "constrains", "exemplifies", "supersedes"]}})
SUBJECT = _object({"target_type": {"enum": ["node", "field"]}, "target_id": STRING})
ASSERTION = _object({
    "question_id": STRING, "condition_id": STRING, "value_type": {"const": "time_of_day"},
    "value": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"},
})
RETURN_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    **_object({
        "schema_version": {"enum": list(LEGACY_VERSIONS)}, "plan_id": STRING, "shard_id": STRING,
        "nodes": _receipts("node_id"), "edges": _receipts("edge_id", EDGE_IDENTITY),
        "texts": _receipts("text_id"),
        "documents": _array(_object({
            "source_name": STRING, "unit_id": STRING, "claim_key": STRING, "scope": {"type": "string"},
            "statement": STRING, "basis": {"enum": ["direct", "inferred"]}, "links": _array(LINK),
            "char_range": CHAR_RANGE, "assertion": ASSERTION, "subject": SUBJECT,
        }, ["source_name", "unit_id", "claim_key", "scope", "statement", "basis", "links"])),
        "boundaries": _array(_object({
            "kind": {"enum": ["internal_input", "external_source", "uncertain"]}, "detail": STRING,
            "node_id": STRING, "expected_upstream_id": STRING, "field_id": STRING, "evidence": _array(CITATION),
            "producer_kind": {"enum": ["external_platform", "manual_configuration"]}, "producer_name": STRING,
            "hold_assets": _array(_object({"kind": {"enum": ["nodes", "edges", "texts"]}, "id": STRING})),
        }, ["kind", "detail", "evidence"])),
    }),
}

LEGACY_RETURN_SCHEMA = RETURN_SCHEMA
PIPELINE_RECEIPT = _object({
    "status": {"enum": ["observed", "insufficient", "readonly_unchecked", "disputed"]},
    "evidence": {**_array(CITATION), "uniqueItems": True}, "detail": {"type": "string"},
    "semantic": {"type": "object"},
})
PIPELINE_RETURN_SCHEMA = deepcopy(LEGACY_RETURN_SCHEMA)
PIPELINE_RETURN_SCHEMA["properties"]["schema_version"] = {"const": VERSION}
PIPELINE_RETURN_SCHEMA["properties"]["pipeline_details"] = {
    "type": "object", "additionalProperties": {
        "type": "object", "additionalProperties": PIPELINE_RECEIPT,
    },
}
PIPELINE_RETURN_SCHEMA["required"].append("pipeline_details")
_boundary = PIPELINE_RETURN_SCHEMA["properties"]["boundaries"]["items"]["properties"]
_boundary.update(
    local_id=STRING, step_id=STRING, source_version_id=STRING, original_name=STRING,
    action=STRING, affected_node_id=STRING, affected_node_ids=_array(STRING),
    scope={"type": "string"},
)
_boundary["producer_kind"] = {"enum": [
    "external_platform", "manual_table_init", "manual_data_transport", "manual_runtime_param",
]}
RETURN_SCHEMA = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                 "oneOf": [LEGACY_RETURN_SCHEMA, PIPELINE_RETURN_SCHEMA]}


def delivery_version(plan):
    if plan.get("schema_version") == PLAN_SCHEMA_VERSION:
        return VERSION
    if plan.get("schema_version") == LEGACY_SCHEMA_VERSION:
        return LEGACY_VERSIONS[-1]
    raise ValueError("Unsupported processing plan schema_version")


def return_schema(plan):
    return PIPELINE_RETURN_SCHEMA if delivery_version(plan) == VERSION else LEGACY_RETURN_SCHEMA


def pipeline_receipts(task, assets):
    """Local work inherits its sole owner; table instances carry structure only."""
    return {nid: {lid: {"status": "observed" if is_structural_record(record) else "TODO",
                        "evidence": [], "detail": "Frozen pipeline structure" if is_structural_record(record) else "",
                        "semantic": {}}
                  for lid, record in sorted(assets.pipeline_subgraphs[nid]["records"].items())}
            for nid in sorted(task["owned_node_ids"]) if nid in assets.pipeline_subgraphs}


def is_structural_record(record):
    return record.get('semantic_requirement') == 'structural' or record['kind'] == 'table_instance'
