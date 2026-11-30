"""Published Catalog file locations and QA reads; no host registry or source access."""
from __future__ import annotations

from copy import deepcopy
import fnmatch
import hashlib
import json
from pathlib import Path
import time

from core.text_io import decode_bytes_auto, matching_lines


def published_path(root, value, *, area=None, directory=False):
    """Check lexical AND resolved boundaries (including junctions/symlinks)."""
    root = Path(root).resolve()
    supplied = Path(value)
    if ".." in supplied.parts or any(":" in part for part in supplied.parts[1:]):
        raise PermissionError("Catalog paths cannot traverse parents or alternate streams")
    lexical = supplied if supplied.is_absolute() else root / supplied
    try:
        relative = lexical.relative_to(root)
    except ValueError:
        raise PermissionError("Path must stay inside the fixed Catalog") from None
    allowed = {area} if area else {"scripts", "texts", "views"}
    is_index = not area and relative.as_posix() == "INDEX.md"
    if not is_index and (not relative.parts or relative.parts[0] not in allowed):
        raise PermissionError("Only published scripts/, texts/, views/ and INDEX.md are readable")
    path = lexical.resolve()
    boundary = root if is_index else root / relative.parts[0]
    if not path.is_relative_to(boundary) or (is_index and path != root / "INDEX.md"):
        raise PermissionError("Resolved path leaves its published Catalog area")
    if directory and path.is_dir():
        return path
    if not path.is_file():
        raise FileNotFoundError("Published Catalog file does not exist")
    return path


def script_location(assets, script_id, version):
    """Version IDs are unique in a loaded Catalog; never choose an implicit latest."""
    row = deepcopy(version)
    row["script_id"] = script_id
    if row.get("version_id"):
        row["document_id"] = row["version_id"]
    if row.get("code_path"):
        row["abs_path"] = str(published_path(assets.root, row["code_path"], area="scripts"))
    return row


def text_location(assets, text_id):
    value = assets.texts[text_id].file_path
    return str(published_path(assets.root, value, area="texts")) if value else None


def read_registered_script(assets, script_id, version):
    row = script_location(assets, script_id, version)
    if not row.get("abs_path") or not row.get("content_sha256"):
        raise ValueError("Registered script version requires code_path and content_sha256")
    payload = Path(row["abs_path"]).read_bytes()
    if hashlib.sha256(payload).hexdigest() != row["content_sha256"]:
        raise ValueError("Registered script content hash changed; reload or repair its version record")
    content, encoding = decode_bytes_auto(payload)
    return row, content, encoding


_PATH = {"type": "string", "minLength": 1}
_FP = {"expected_catalog_fingerprint": {"type": "string"}}


def _schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required, "additionalProperties": False}}}


FILE_TOOL_SPECS = {
    "read_file": _schema("read_file", "读取已发布Catalog文件；自动解码，行号从1开始。按next_query续读；只读区间不证明整份文件的业务结论。",
        {"path": _PATH, "offset": {"type": "integer", "minimum": 1},
         "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
         "column_offset": {"type": "integer", "minimum": 0}, **_FP}, ["path"]),
    "grep": _schema("grep", "在已发布Catalog文件或子目录内搜索；自动解码，返回命中行及上下文。默认正则、大小写敏感。按next_query续查。",
        {"path": _PATH, "pattern": {"type": "string", "minLength": 1},
         "include": {"type": "string"}, "literal": {"type": "boolean"},
         "case_sensitive": {"type": "boolean"},
         "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
         "offset": {"type": "integer", "minimum": 0},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100}, **_FP}, ["path", "pattern"]),
}


class CatalogFiles:
    """A fixed registration map; paths identify bytes, metadata identifies assets."""
    def __init__(self, assets, *, backend="auto"):
        self.assets, self.root, self.backend = assets, assets.root.resolve(), backend
        self.registered = {}
        for tid, text in sorted(assets.texts.items()):
            if text.file_path:
                path = published_path(self.root, text.file_path, area="texts")
                self.registered.setdefault(path, []).append({"text_id": tid})
            if text.raw.get("kind") != "script":
                continue
            for version in text.raw.get("script_versions", []):
                row = script_location(assets, tid, version)
                self.registered.setdefault(Path(row["abs_path"]), []).append({
                    key: row[key] for key in ("script_id", "version_id", "source_version_id",
                                              "document_id", "code_path", "content_sha256") if key in row})

    def _path(self, value, *, directory=False):
        path = published_path(self.root, value, directory=directory)
        if path.is_file() and path.relative_to(self.root).parts[0] in {"scripts", "texts"} and path not in self.registered:
            raise PermissionError("File is not registered in the fixed Catalog")
        return path

    def _read(self, path):
        # Revalidate before each read, also when a directory contains links.
        path = self._path(path)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        for ref in self.registered.get(path, []):
            if ref.get("content_sha256") and ref["content_sha256"] != digest:
                raise ValueError("Registered script content hash changed")
        text, encoding = decode_bytes_auto(raw)
        return text.splitlines(), encoding, digest

    def _start(self, expected):
        from .asset_projection import asset_fingerprint, StaleCatalogError
        fingerprint = asset_fingerprint(self.assets)
        if expected is not None and fingerprint != expected:
            raise StaleCatalogError("Catalog changed; restart file navigation")
        return {"status": "ok", "catalog_fingerprint": fingerprint}

    def _receipt(self, path, lines, digest, encoding):
        return {"path": str(path), "encoding": encoding, "content_sha256": digest,
                "references": deepcopy(self.registered.get(path, [])),
                "read_ranges": [{"start_line": row["line_number"], "end_line": row["line_number"],
                                 "column_start": row["column_start"], "column_end": row["column_end"]}
                                for row in lines]}

    @staticmethod
    def _line(number, value, start=0, length=None, **extra):
        end = len(value) if length is None else min(len(value), start + length)
        return {"line_number": number, "text": value[start:end], "column_start": start,
                "column_end": end, "line_characters": len(value),
                "text_truncated": start > 0 or end < len(value), **extra}

    def read_file(self, path, offset=1, limit=200, column_offset=0, expected_catalog_fingerprint=None):
        out = self._start(expected_catalog_fingerprint)
        path = self._path(path)
        source, encoding, digest = self._read(path)
        if offset > len(source) + 1 or (column_offset and (offset > len(source) or column_offset > len(source[offset-1]))):
            raise ValueError("Read offset lies beyond the file/line")
        rows, remaining, following = [], 6000, None
        stop = min(len(source), offset - 1 + limit)
        for i in range(offset - 1, stop):
            start = column_offset if i == offset - 1 else 0
            row = self._line(i + 1, source[i], start, remaining)
            rows.append(row)
            # Charge structure/receipt overhead too: thousands of empty lines
            # must not bypass the response-size bound.
            remaining -= len(json.dumps(row, ensure_ascii=False)) + 150
            if row["column_end"] < len(source[i]):
                following = (i + 1, row["column_end"])
                break
            if remaining <= 0 and i + 1 < len(source):
                following = (i + 2, 0)
                break
        if following is None and stop < len(source):
            following = (stop + 1, 0)
        out.update(path=str(path), encoding=encoding, total_lines=len(source), lines=rows,
                   partial=following is not None, returned_lines=len(rows),
                   next_query={"path": str(path), "offset": following[0], "column_offset": following[1],
                               "limit": limit, "expected_catalog_fingerprint": out["catalog_fingerprint"]} if following else None,
                   file_reads=[self._receipt(path, rows, digest, encoding)] if rows else [])
        return out

    def grep(self, path, pattern, include="*", literal=False, case_sensitive=True,
             context_lines=1, offset=0, limit=20, expected_catalog_fingerprint=None):
        out = self._start(expected_catalog_fingerprint)
        target = self._path(path, directory=True)
        files = [target] if target.is_file() else sorted(
            p for p in target.rglob("*") if p.is_file() and
            (fnmatch.fnmatch(p.name, include) or fnmatch.fnmatch(p.relative_to(target).as_posix(), include)))
        # Validate the complete scope before reading anything, including excluded identities.
        files = [self._path(p) for p in files]
        matches, receipts, total, size = [], [], 0, 0
        started = time.monotonic()
        for current in files:
            lines, encoding, digest = self._read(current)
            remaining = 10 - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Catalog grep exceeded its execution timeout; narrow the path")
            hits, backend = matching_lines(lines, pattern, literal=literal, case_sensitive=case_sensitive,
                                           backend=self.backend, timeout=remaining)
            for hit in hits:
                index = total
                total += 1
                if index < offset or len(matches) >= limit:
                    continue
                rows = [self._line(i+1, lines[i], length=500, is_match=i+1 in hits)
                        for i in range(max(0, hit-1-context_lines), min(len(lines), hit+context_lines))]
                item = {"path": str(current), "hit_line": hit, "lines": rows, "backend": backend}
                cost = len(json.dumps(item, ensure_ascii=False))
                if size + cost > 10000 and matches:
                    continue
                # Stop filling at the first size boundary; the cursor cannot skip hits.
                if index != offset + len(matches):
                    continue
                matches.append(item)
                receipts.append(self._receipt(current, rows, digest, encoding))
                size += cost
        next_offset = offset + len(matches)
        partial = next_offset < total
        out.update(matches=matches, total_hits=total, returned=len(matches), partial=partial,
                   file_reads=receipts, next_query={"path": str(target), "pattern": pattern, "include": include,
                   "literal": literal, "case_sensitive": case_sensitive, "context_lines": context_lines,
                   "offset": next_offset, "limit": limit,
                   "expected_catalog_fingerprint": out["catalog_fingerprint"]} if partial else None)
        return out
