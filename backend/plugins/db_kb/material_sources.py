"""Source format detection and deterministic views shared by prepare and corpus routing."""
from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import re
import tokenize
from zipfile import BadZipFile, ZipFile

from .engine import normalize_table_identifier
from core.text_io import decode_bytes_auto


SQL_FORMATS = {".sql", ".hql", ".ddl", ".prc", ".fnc", ".pck"}
TEXT_FORMATS = {".txt", ".md", ".csv", ".tsv", ".py", ".sh", ".bat", ".ps1"}
DOCUMENT_FORMATS = TEXT_FORMATS | {".docx", ".xlsx", ".pdf", ".ipynb"}
_SQL_START = re.compile(r"(?im)^\s*(?:create\s+(?:or\s+replace\s+)?(?:table|function|procedure)\b|drop\s+(?:table|function|procedure)\b|insert\s+(?:into|overwrite)\b)")
_PYTHON_IMPORT = re.compile(r"(?m)^\s*(?:import\s+\w|from\s+[.\w]+\s+import\s+\w)")
_CONNECTION_CALL = re.compile(r"\bMSAP\s*\(")
_QUERY_LITERAL = re.compile(
    r"""(?im)^[ \t]*(?:(?:sql|query|sql_query|statement)\s*=\s*|(?:\w+\s*=\s*)?(?:\w+\.)*(?:read_sql(?:_query)?|execute)\s*\(\s*)(?=[rfu]{0,2}['"])"""
)


def material_format(path: Path, data: bytes | None = None) -> str:
    """Prefer identified containers to misleading names. Leave unknown binary opaque."""
    ext = path.suffix.lower()
    if ext == ".bak":
        return ext
    if data is None:
        with path.open("rb") as stream:
            sample = stream.read(16384)
    else:
        sample = data[:16384]
    if sample.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".xls" if ext == ".xls" else ".ole"
    if sample.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        try:
            with ZipFile(path if data is None else io.BytesIO(data)) as archive:
                files = set(archive.namelist())
            if "xl/workbook.xml" in files:
                return ".xlsx"
            if "word/document.xml" in files:
                return ".docx"
        except BadZipFile:
            pass
        return ".zip"
    if sample.startswith(b"%PDF-"):
        return ".pdf"
    if b"\x00" in sample and not sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return ".binary"
    if ext == ".txt" or ext not in SQL_FORMATS | DOCUMENT_FORMATS:
        text = decode_bytes_auto(sample)[0]
        if _PYTHON_IMPORT.search(text):
            return ".py"
        if ext != ".txt" and _SQL_START.search(text):
            return ".sql"
    return ext


def dispatch_text(text: str) -> str:
    """Remove connection arguments while preserving every source line, even in mixed TXT."""
    pieces = []
    offset = 0
    for match in _CONNECTION_CALL.finditer(text):
        if match.start() < offset:
            continue
        start = match.end() - 1
        tail = text[start:]
        lines = tail.splitlines(keepends=True)
        depth = 0
        end = len(text)
        try:
            for token in tokenize.generate_tokens(io.StringIO(tail).readline):
                if token.type != tokenize.OP:
                    continue
                if token.string == "(":
                    depth += 1
                elif token.string == ")":
                    depth -= 1
                    if not depth:
                        row, col = token.start
                        end = start + sum(map(len, lines[:row - 1])) + col
                        break
        except (tokenize.TokenError, IndentationError):
            pass  # An incomplete invocation has no safely identifiable closing boundary.
        pieces.extend((text[offset:start + 1], '"[redacted]"', "\n" * text.count("\n", start + 1, end)))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces)


def _notebook_code(source: str) -> tuple[str, list[dict]]:
    """Replace long JSON data literals in authored code, retaining their original cell and line span."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return source, []
    lines = source.encode("utf8").splitlines(keepends=True)
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line)
    spans = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            continue
        value, name = node.value, node.targets[0].id
        data = value.value.strip()
        if len(data) < 8192 or not re.match(r'^\s*(?:\[\s*)?\{\s*"[^"]+"\s*:', data):
            continue
        try:
            json.loads(data)
            kind = "json"
        except ValueError:
            if "json" not in name.casefold():
                continue
            kind = "incomplete_json"
        first, last = value.lineno, value.end_lineno
        start = starts[first - 1] + value.col_offset
        end = starts[last - 1] + value.end_col_offset
        info = {"variable": name, "lines": [first, last], "kind": kind, "chars": len(value.value)}
        spans.append((start, end, info))
    raw = source.encode("utf8")
    for start, end, info in sorted(spans, reverse=True, key=lambda x: x[0]):
        marker = f'"""[reference: {info["kind"]} data, {info["chars"]} chars]'
        marker += "\n" * (info["lines"][1] - info["lines"][0]) + '"""'
        raw = raw[:start] + marker.encode("utf8") + raw[end:]
    return raw.decode("utf8"), [info for _, _, info in sorted(spans, key=lambda x: x[0])]


def notebook_cells(text: str) -> list[tuple[str, dict, str]]:
    """Keep authored code and Markdown with cell provenance; outputs may contain result sets."""
    book = json.loads(text)
    if not isinstance(book, dict) or not isinstance(book.get("cells"), list):
        raise ValueError("Invalid notebook cells")
    units = []
    for i, cell in enumerate(book["cells"]):
        if not isinstance(cell, dict):
            raise ValueError("Invalid notebook cell")
        kind = cell.get("cell_type")
        if kind not in {"code", "markdown", "raw"}:
            continue
        source = cell.get("source", "")
        if isinstance(source, list) and all(isinstance(line, str) for line in source):
            source = "".join(source)
        if not isinstance(source, str):
            raise ValueError("Invalid notebook cell source")
        if source.strip():
            locator = {"format": "ipynb", "cell_index": i, "cell_type": kind}
            if kind == "code":
                source, refs = _notebook_code(source)
                if refs:
                    locator["inline_references"] = refs
            units.append((dispatch_text(source), locator, f"{kind} cell {i}"))
    return units


def embedded_reads(text: str) -> dict[str, list[int]]:
    """Recover static query inputs from Python snippets, without executing or formatting code."""
    from .clustering_lab.sql_writes import outline_read_names

    reads = {}
    for match in _QUERY_LITERAL.finditer(text):
        rhs = text[match.end():]
        try:
            stream = tokenize.generate_tokens(io.StringIO(rhs).readline)
            token = next(stream)
            # Python < 3.12 emits a single STRING token for an f-string.
            if tokenize.tok_name[token.type] == "FSTRING_START":
                depth = 1
                for token in stream:
                    name = tokenize.tok_name[token.type]
                    depth += (name == "FSTRING_START") - (name == "FSTRING_END")
                    if not depth:
                        break
            elif token.type != tokenize.STRING:
                continue
            row, column = token.end
            end = sum(map(len, rhs.splitlines(keepends=True)[:row - 1])) + column
            if rhs[end:].lstrip(" \t").startswith(("+", "%", ".", '"', "'")):
                continue  # Composed/dynamic identifiers require a resolved query.
            expr = ast.parse(rhs[:end], mode="eval").body
        except (SyntaxError, tokenize.TokenError, StopIteration, ValueError):
            continue
        if isinstance(expr, ast.JoinedStr):
            sql = "".join(v.value if isinstance(v, ast.Constant) else "__dynamic_python_value__" for v in expr.values)
        elif isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            sql = expr.value
        else:
            continue
        if not re.match(r"\s*(?:select|with)\b", sql, re.I):
            continue
        line = text.count("\n", 0, match.start()) + 1
        for raw in outline_read_names(sql):
            if "." in raw and "__dynamic_python_value__" not in raw:
                table = normalize_table_identifier(raw)["canonical"]
                if line not in reads.setdefault(table, []):
                    reads[table].append(line)
    return reads
