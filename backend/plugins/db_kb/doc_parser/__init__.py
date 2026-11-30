"""第一层物理证据解析 (document_evidence) 与第二层语义单元切块 (semantic_view)."""

from .parse_entry import parse_document
from .schema_check import load_schema, validate_document
from .semantic_view import build_semantic_view, ensure_semantic_view
from .verify_locator import reread_visible_text

__all__ = [
    "parse_document",
    "build_semantic_view",
    "ensure_semantic_view",
    "load_schema",
    "validate_document",
    "reread_visible_text",
]
