"""Validate document_evidence objects against the formal JSON Schema."""

from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

SCHEMA_PATH = Path(__file__).resolve().parent / "schema" / "document_evidence.schema.json"


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def validate_document(document: dict, schema: dict | None = None) -> None:
    checker = Draft202012Validator(schema or load_schema())
    errors = sorted(checker.iter_errors(document), key=lambda item: list(item.path))
    if errors:
        preview = "; ".join(error.message for error in errors[:8])
        raise AssertionError(preview)
