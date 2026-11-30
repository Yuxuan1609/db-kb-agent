"""File system tools — read_file, write_file, grep, edit.

文件 IO 全局串行执行：所有 file handler 经单锁 `_file_io_lock` 逐调用排队，
消除 TaskRunner 多 worker 并发读写同一文件/目录的竞态（read-modify-write 原子化）。
"""
from __future__ import annotations
import json
import logging
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path

from core.session import resolve_session_home
from core.tools.contracts import error_payload
from core.text_io import decode_bytes_auto, matching_lines

logger = logging.getLogger(__name__)

_file_io_lock = threading.Lock()


def _serialize(fn):
    """Wrap a handler so every invocation runs under the global file IO lock."""
    def wrapped(*args, **kwargs):
        with _file_io_lock:
            return fn(*args, **kwargs)
    return wrapped

_root_for_paths: Path | None = None


def set_workspace_root(root: Path) -> None:
    global _root_for_paths
    _root_for_paths = root.resolve()


def describe_working_directory(session_id: str | None = None) -> str:
    """Describe actual file/terminal paths without changing execution policy."""
    from core.execution_context import execution_workspace, execution_home, current_execution
    root = execution_workspace() or _root_for_paths
    snapshot = current_execution()
    terminal_home = (snapshot.tool_policy.get('terminal_cwd') if snapshot else None) or execution_home() or Path.cwd()
    terminal_mode = "终端使用本次执行工作目录" if execution_home() else "终端继承进程当前目录"
    if root is not None:
        return (
            f"[工作目录]\n文件工具根目录：{root}\n"
            f"终端当前目录：{terminal_home}\n"
            "文件工具的相对路径以文件根目录为准，并限制在该目录内；"
            f"{terminal_mode}，不代表文件工具的沙箱边界。\n\n"
        )
    return (
        f"[工作目录]\n{execution_home() or resolve_session_home(session_id)}\n"
        "相对路径相对此目录。绝对路径仍可用。这是默认工作位置，不是沙箱。\n\n"
    )


def _validate_path(path_str: str) -> Path:
    from core.execution_context import execution_workspace, execution_home
    root = execution_workspace() or _root_for_paths
    target = Path(path_str)
    if not target.is_absolute():
        if root is None:
            target = ((execution_home() or resolve_session_home()) / target).resolve()
        else:
            target = (root / target).resolve()
    else:
        target = target.resolve()

    if root and not target.is_relative_to(root):
        raise ValueError(
            f"Path '{target}' is outside workspace root '{root}'"
        )

    blocked = {"..", "~", "$", "`", "|", ";"}
    for segment in target.parts:
        if any(b in segment for b in blocked):
            raise ValueError(f"Dangerous path segment: {segment}")

    return target


def _write_atomic(target: Path, content: bytes) -> None:
    """Publish already encoded content; failed writes leave the target intact."""
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    # O_EXCL prevents following an existing path; 0666 lets the OS apply its
    # normal umask to a new file. A fixed short prefix supports long basenames.
    temporary = target.parent / f".cognitive-write-{uuid.uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            # On Windows unlink rejects a read-only temporary whose mode was
            # copied before a failed replace. Only change our own temp file.
            temporary_mode = stat.S_IMODE(temporary.stat().st_mode)
            if not temporary_mode & stat.S_IWUSR:
                temporary.chmod(temporary_mode | stat.S_IWUSR)
            temporary.unlink()


def register_read_file(registry):
    def handler(args=None, timeout=10):
        path_str = (args or {}).get("path", "")
        if not path_str:
            return json.dumps({"error": "No path provided"})

        try:
            target = _validate_path(path_str)
        except ValueError as e:
            return json.dumps(error_payload(e, default="permission_denied"))

        if not target.exists():
            return json.dumps({"error": f"File not found: {target}", "error_code": "not_found"})
        if not target.is_file():
            return json.dumps({"error": f"Not a file: {target}", "error_code": "unsupported_type"})

        try:
            offset = (args or {}).get("offset", 1)
            limit = (args or {}).get("limit", 200)
            content, encoding = decode_bytes_auto(target.read_bytes())
            lines = content.splitlines()
            total = len(lines)
            start = offset - 1
            end = min(start + limit, total)
            selected = lines[start:end]
        except Exception as e:
            return json.dumps(error_payload(e))

        result_lines = []
        for i, line in enumerate(selected, start=start + 1):
            result_lines.append(f"{i}: {line}")

        next_offset = end + 1 if selected and end < total else None
        notice = ({"notice": (
            f"【文件尚未读完】本次返回第 {offset}–{end} 行，共 {total} 行。"
            f"如需后续内容，调用 read_file 时将 offset 改为 {next_offset}；"
            "也可缩小 limit，按目标行范围读取。不要用相同 offset 重复读取并期待后续内容。"
        )} if next_offset is not None else {})
        return json.dumps({
            **notice,
            "path": str(target),
            "encoding": encoding,
            "total_lines": total,
            "offset": offset,
            "start_line": offset if selected else None,
            "end_line": end if selected else None,
            "returned_lines": len(selected),
            "next_offset": next_offset,
            "truncated": next_offset is not None,
            "content": "\n".join(result_lines),
        }, ensure_ascii=False)

    registry.register("read_file", {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read content from a file with optional offset and line limit. "
                "Returns numbered lines, returned range, total_lines, truncated and next_offset. "
                "When truncated=true, continue with next_offset as offset or request a narrower "
                "line range; repeating the same offset returns the same page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1, "description": "Absolute or workspace-relative path to the file",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Start line (1-indexed, default 1)",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1, "maximum": 2000,
                        "description": "Max lines to read (default 200, max 2000)",
                    },
                    "sync": {
                        "type": "boolean",
                        "description": "true=blocking(default), false=fire-and-forget returns task_id",
                    },
                },
                "required": ["path"],
            },
        },
    }, _serialize(handler), toolset="core", validate_args=True)


def register_write_file(registry):
    def handler(args=None, timeout=10):
        path_str = (args or {}).get("path", "")
        content = (args or {}).get("content", "")
        mode = (args or {}).get("mode", "overwrite")
        if not path_str:
            return json.dumps({"error": "No path provided"})
        if mode not in ("overwrite", "append"):
            return json.dumps({"error": "mode must be overwrite or append"})

        try:
            target = _validate_path(path_str)
        except ValueError as e:
            return json.dumps(error_payload(e, default="permission_denied"))

        try:
            encoded = content.encode("utf-8")
            if mode == "append":
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "ab") as f:
                    f.write(encoded)
            else:
                _write_atomic(target, encoded)
        except Exception as e:
            return json.dumps(error_payload(e))

        return json.dumps({
            "ok": True,
            "path": str(target),
            "mode": mode,
            "bytes": len(encoded),
        }, ensure_ascii=False)

    registry.register("write_file", {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write content to a file (overwrite by default, or append). "
                "Creates parent directories. Use write_file for full overwrite "
                "or new files; use edit for in-place line range replacement."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1, "description": "Absolute or workspace-relative path to the file",
                    },
                    "content": {
                        "type": "string",
                        "description": "Content to write",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["overwrite", "append"],
                        "description": "overwrite (default) or append",
                    },
                    "sync": {
                        "type": "boolean",
                        "description": "true=blocking(default), false=fire-and-forget returns task_id",
                    },
                },
                "required": ["path", "content"],
            },
        },
    }, _serialize(handler), toolset="core", validate_args=True)


def _resolve_edit(original, lines, raw_lines, edit):
    """Select one original line range, without searching text or publishing bytes."""
    start, end = edit["start_line"], edit["end_line"]
    if start < 1 or end < start:
        return {"error": "start_line/end_line must be positive and start_line <= end_line", "error_code": "invalid_argument"}, None
    total = len(lines)
    if end > total:
        current = lines[start - 1:min(end, total)] if start <= total else []
        return {
            "error": "edit range exceeds the current file; re-read the file and use current line numbers",
            "error_code": "conflict",
            "conflict": True, "requested_start_line": start, "requested_end_line": end,
            "current_line_count": total,
            "current_lines": [f"{start + i}: {line}" for i, line in enumerate(current)],
        }, None
    new_lines = edit["new_content"].splitlines()
    selected = raw_lines[start - 1:end]
    first = re.search(r"\r\n|\n|\r", "".join(selected)) or re.search(r"\r\n|\n|\r", original)
    replacement = (first.group() if first else "\n").join(new_lines)
    if new_lines and selected[-1] != lines[end - 1]:
        replacement += selected[-1][len(lines[end - 1]):]
    return {"start_line": start, "end_line": end,
            "requested_start_line": start, "requested_end_line": end,
            "relocated": False, "lines_removed": end - start + 1,
            "lines_added": len(new_lines)}, replacement


def register_edit(registry):
    block_fields = {
        "start_line": {"type": "integer", "minimum": 1, "description": "First original line, 1-indexed inclusive"},
        "end_line": {"type": "integer", "minimum": 1, "description": "Last original line, inclusive"},
        "new_content": {"type": "string", "description": "Replacement text; empty string deletes the range"},
    }

    def handler(args=None, timeout=10):
        args = args or {}
        path_str = args.get("path", "")
        if not path_str:
            return json.dumps({"error": "No path provided"})
        batch = "edits" in args
        if batch and any(key in args for key in block_fields):
            return json.dumps({"error": "edits cannot be mixed with single-block fields"})
        edits = args["edits"] if batch else [args]
        if not isinstance(edits, list) or not edits or any(not isinstance(e, dict) for e in edits):
            return json.dumps({"error": "edits must be a nonempty array of edit blocks"})

        try:
            target = _validate_path(path_str)
        except ValueError as e:
            return json.dumps(error_payload(e, default="permission_denied"))

        if not target.exists():
            return json.dumps({"error": f"File not found: {target}", "error_code": "not_found"})
        if not target.is_file():
            return json.dumps({"error": f"Not a file: {target}", "error_code": "unsupported_type"})

        try:
            original = target.read_bytes().decode("utf-8")
            lines = original.splitlines()
            raw_lines = original.splitlines(keepends=True)
            resolved = []
            for index, edit in enumerate(edits):
                details, replacement = _resolve_edit(original, lines, raw_lines, edit)
                if "error" in details:
                    if batch:
                        details["edit_index"] = index
                    return json.dumps(details, ensure_ascii=False)
                resolved.append((details, replacement, index))
            ordered = sorted(resolved, key=lambda item: item[0]["start_line"])
            pieces, cursor = [], 0
            for details, replacement, index in ordered:
                start, end = details["start_line"] - 1, details["end_line"]
                if start < cursor:
                    return json.dumps({"error": "edit blocks overlap after resolving original ranges",
                                       "error_code": "conflict",
                                       "conflict": True, "edit_index": index})
                pieces.extend(("".join(raw_lines[cursor:start]), replacement))
                cursor = end
            pieces.append("".join(raw_lines[cursor:]))
            _write_atomic(target, "".join(pieces).encode("utf-8"))
        except Exception as e:
            return json.dumps(error_payload(e))

        result = {"ok": True, "path": str(target)}
        result.update({"edits": [item[0] for item in resolved]} if batch else resolved[0][0])
        return json.dumps(result, ensure_ascii=False)

    registry.register("edit", {
        "type": "function",
        "function": {
            "name": "edit",
            "description": (
                "Replace inclusive 1-indexed line ranges with new_content; no old text is required. "
                "Use path plus edits:[{start_line,end_line,new_content}] for a batch, or supply the "
                "three block fields at top level for one range; do not mix both forms. "
                "All ranges select from the same original file before any replacement, so line additions "
                "or deletions in one block never shift another block in the batch. Selection is by line "
                "number only: duplicate lines or blocks elsewhere are untouched, even if replacement "
                "text matches them. No text search or automatic relocation. Empty new_content deletes "
                "the selected range. Overlapping or out-of-bounds ranges reject the whole batch without "
                "writing. Publish once after all blocks validate; failure edit_index is zero-based. "
                "Returned coordinates refer to the original file. Separate calls use current line numbers; "
                "re-read after earlier calls or external edits change the file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "minLength": 1, "description": "Absolute or workspace-relative path to the file",
                    },
                    **block_fields,
                    "edits": {"type": "array", "minItems": 1,
                              "items": {"type": "object", "properties": block_fields,
                                        "required": list(block_fields), "additionalProperties": False}},
                    "sync": {
                        "type": "boolean",
                        "description": "true=blocking(default), false=fire-and-forget returns task_id",
                    },
                },
                "required": ["path"],
                "oneOf": [
                    {"required": list(block_fields), "not": {"required": ["edits"]}},
                    {"required": ["edits"], "not": {"anyOf": [{"required": [key]} for key in block_fields]}},
                ],
            },
        },
    }, _serialize(handler), toolset="core", validate_args=True)


def register_grep(registry):
    def handler(args=None, timeout=10):
        args = args or {}
        pattern = (args or {}).get("pattern", "")
        if not pattern:
            return json.dumps({"error": "No pattern provided"})

        search_path = (args or {}).get("path", "")
        include = (args or {}).get("include", "*")
        options = {"literal": args.get("literal", False),
                   "case_sensitive": args.get("case_sensitive", True),
                   "context_lines": args.get("context_lines", 0),
                   "output_mode": args.get("output_mode", "content")}

        if search_path:
            try:
                target = _validate_path(search_path)
            except ValueError as e:
                return json.dumps(error_payload(e, default="permission_denied"))
            if not target.exists():
                return json.dumps({"error": f"Path not found: {target}", "error_code": "not_found"})
            search_dir = str(target)
        else:
            search_dir = str(_validate_path("."))

        try:
            return _grep_rg(search_dir, pattern, include, timeout=timeout, **options)
        except subprocess.TimeoutExpired:
            return json.dumps({"error": "grep timed out", "error_code": "timeout"})
        except FileNotFoundError:
            return _grep_python(search_dir, pattern, include, **options)
        except Exception as exc:
            return json.dumps({**error_payload(exc), "error": f"grep failed: {exc}"})

    registry.register("grep", {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search file contents with regex (default) or literal pattern, case-sensitive by default. "
                "Content mode returns up to 50 matching lines; context_lines adds merged context groups "
                "with path and lines (line_number, text, is_match). Count excludes context. "
                "Files mode returns up to 50 unique paths without contents and ignores context_lines. "
                "Count is the number of returned matches/files; truncated means more exist. "
                "When truncated, narrow path/include/pattern instead of repeating the same query. "
                "Python fallback may clip long lines and explicitly marks them; use read_file "
                "at the matching line to inspect full text. "
                "Uses ripgrep (rg) when available, Python fallback otherwise."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "minLength": 1, "description": "Regex pattern to search for",
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Directory to search in. "
                            "Default: workspace root"
                        ),
                    },
                    "include": {
                        "type": "string",
                        "description": (
                            "File glob pattern to filter (e.g. '*.py', '*.{ts,tsx}'). "
                            "Default: all files"
                        ),
                    },
                    "literal": {"type": "boolean", "default": False},
                    "case_sensitive": {"type": "boolean", "default": True},
                    "context_lines": {"type": "integer", "minimum": 0, "default": 0},
                    "output_mode": {"type": "string", "enum": ["content", "files"], "default": "content"},
                    "sync": {
                        "type": "boolean",
                        "description": "true=blocking(default), false=fire-and-forget returns task_id",
                    },
                },
                "required": ["pattern"],
            },
        },
    }, _serialize(handler), toolset="core", validate_args=True)


def _grep_result(records, output_mode: str, context_lines: int) -> str:
    """Render either backend's (path, number, text, is_match) stream."""
    from collections import deque

    matches, files, context = [], {}, {}
    preceding = deque(maxlen=context_lines)
    previous_path, through = None, 0
    truncated = False
    line_truncated = False
    for record in records:
        path, number, text, is_match = record[:4]
        clipped = len(record) > 4 and record[4]
        if output_mode == "files":
            if is_match and path not in files:
                if len(files) == 50:
                    truncated = True
                    break
                files[path] = None
            continue
        if path != previous_path:
            preceding.clear()
            previous_path, through = path, 0
        line = {"line_number": number, "text": text, "is_match": is_match}
        if clipped:
            line["text_truncated"] = True
        if is_match:
            if len(matches) < 50:
                suffix = " [本行仅显示前200字符；用 read_file 按本行行号读取完整内容]" if clipped else ""
                matches.append(f"{path}:{number}: {text}{suffix}")
                line_truncated = line_truncated or bool(clipped)
                if context_lines:
                    selected = context.setdefault(path, {})
                    selected.update((item["line_number"], item) for item in preceding
                                    if item["line_number"] >= number - context_lines)
                    through = number + context_lines
            else:
                truncated = True
        if context_lines and number <= through:
            context.setdefault(path, {})[number] = line
        preceding.append(line)
        if truncated and (not context_lines or number >= through):
            break
    notice = ({"notice": "【搜索结果未列全】已达到50条匹配/文件上限；请缩小 path/include/pattern，"
                         "或按已知匹配路径和行号读取。原参数重复搜索不会得到后续结果。"}
              if truncated else {})
    if output_mode == "files":
        return json.dumps({**notice, "files": list(files), "count": len(files), "truncated": truncated}, ensure_ascii=False)
    result = {"matches": matches, "count": len(matches), "truncated": truncated}
    if context_lines:
        groups = []
        for path, lines in context.items():
            previous_number = -1
            for number, line in sorted(lines.items()):
                if number != previous_number + 1:
                    groups.append({"path": path, "lines": []})
                groups[-1]["lines"].append(line)
                previous_number = number
        result["context"] = groups
        line_truncated = line_truncated or any(line.get("text_truncated") for group in groups for line in group["lines"])
    if line_truncated:
        result["line_truncated"] = True
        notice["notice"] = (notice.get("notice", "") + "【部分行文本已截断】Python搜索后备实现只显示长行前200字符；"
                            "匹配可能位于省略部分。请用 read_file 指定已返回的路径和行号读取完整行，不要重复同一搜索。")
    return json.dumps({**notice, **result}, ensure_ascii=False)


def _grep_rg(search_dir: str, pattern: str, include: str, timeout: float, *,
             literal=False, case_sensitive=True, context_lines=0, output_mode="content") -> str:
    root = Path(search_dir)
    if root.is_file():
        text, _ = decode_bytes_auto(root.read_bytes())
        lines = text.splitlines()
        hits, _ = matching_lines(lines, pattern, literal=literal, case_sensitive=case_sensitive,
                                 backend="rg", timeout=timeout)
        hit_set = set(hits)
        return _grep_result(((str(root), i, line, i in hit_set)
                             for i, line in enumerate(lines, 1)), output_mode, context_lines)
    # rg's default transcoding does not detect GB18030. Use the shared decoder
    # for mixed-encoding directories instead of silently missing Chinese hits.
    started = time.monotonic()
    inventory_cmd = ["rg", "--no-config", "--files", "--null", "--sort", "path"]
    if include and include != "*":
        inventory_cmd.extend(["--glob", include])
    inventory_cmd.extend(["--", search_dir])
    inventory = subprocess.run(inventory_cmd, capture_output=True, timeout=timeout)
    if inventory.returncode not in (0, 1):
        return json.dumps({"error": inventory.stderr.decode("utf-8", errors="replace")[:500],
                           "error_code": "execution_failed"})
    candidates = [Path(p.decode("utf-8")) for p in inventory.stdout.split(b"\0") if p]
    for path in candidates:
        if time.monotonic() - started >= timeout:
            raise subprocess.TimeoutExpired(inventory_cmd, timeout)
        try:
            raw = path.read_bytes()
            if b"\x00" in raw and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            text, encoding = decode_bytes_auto(raw)
        except OSError:
            continue
        if encoding != "utf-8-sig" or any(c in text for c in ("\v", "\f", "\x85", "\u2028", "\u2029")) or "\r" in text.replace("\r\n", ""):
            return _grep_python(search_dir, pattern, include, literal=literal,
                                case_sensitive=case_sensitive, context_lines=context_lines, output_mode=output_mode,
                                _files=candidates)
    output_flags = ["--files-with-matches", "--null"] if output_mode == "files" else ["--json"]
    cmd = ["rg", "--no-config", *output_flags, "--sort", "path",
           "--case-sensitive" if case_sensitive else "--ignore-case", "-e", pattern]
    if literal:
        cmd.append("--fixed-strings")
    if context_lines and output_mode == "content":
        cmd.extend(["--context", str(context_lines)])
    if include and include != "*":
        cmd.extend(["--glob", include])
    cmd.extend(["--", search_dir])

    result = subprocess.run(
        cmd, capture_output=True, timeout=max(0.001, timeout - (time.monotonic() - started)),
    )
    stdout = result.stdout.decode("utf-8") if isinstance(result.stdout, bytes) else (result.stdout or "")
    stderr = result.stderr.decode("utf-8") if isinstance(result.stderr, bytes) else (result.stderr or "")
    if result.returncode not in (0, 1):
        detail = (stderr or stdout or f"exit {result.returncode}").strip()
        return json.dumps({"error": f"grep failed: {detail[:500]}", "error_code": "execution_failed"}, ensure_ascii=False)
    root = Path(search_dir)
    def relative(value):
        path = Path(value)
        return str(path.relative_to(root)) if root.is_dir() and path.is_relative_to(root) else str(path)
    if output_mode == "files":
        return _grep_result(((relative(path), 0, "", True) for path in stdout.split("\0") if path),
                            output_mode, context_lines)
    def decode(value):
        if "text" in value:
            return value["text"]
        import base64
        return base64.b64decode(value["bytes"]).decode("utf-8", errors="replace")
    def records():
        for row in stdout.splitlines():
            event = json.loads(row)
            if event["type"] not in ("match", "context"):
                continue
            data = event["data"]
            rel = relative(decode(data["path"]))
            line = decode(data["lines"]).removesuffix("\n").removesuffix("\r")
            yield rel, data["line_number"], line, event["type"] == "match"
    return _grep_result(records(), output_mode, context_lines)


def _grep_files(root, include):
    patterns = [include or "*"]
    # Expand the comma-alternative brace syntax promised by the tool schema.
    while any(re.search(r"\{[^{}]*,[^{}]*\}", value) for value in patterns):
        expanded = []
        for value in patterns:
            match = re.search(r"\{([^{}]*,[^{}]*)\}", value)
            if match:
                expanded.extend(value[:match.start()] + choice + value[match.end():]
                                for choice in match.group(1).split(","))
            else:
                expanded.append(value)
        patterns = expanded
    return [root] if root.is_file() else sorted({
        path for value in patterns for path in root.glob(f"**/{value}") if path.is_file()
    })


def _grep_python(search_dir: str, pattern: str, include: str, *,
                 literal=False, case_sensitive=True, context_lines=0, output_mode="content", _files=None) -> str:
    try:
        compiled = re.compile(re.escape(pattern) if literal else pattern,
                              0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        return json.dumps({"error": f"Invalid regex: {e}", "error_code": "invalid_argument"})
    root = Path(search_dir)
    files = _grep_files(root, include) if _files is None else _files
    def records():
        for f in files:
            if not f.is_file():
                continue
            try:
                raw = f.read_bytes()
                if _files is not None and b"\x00" in raw and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    continue
                text, _ = decode_bytes_auto(raw)
            except Exception:
                logger.warning("grep cannot read %s", f)
                continue
            rel = str(f.relative_to(root)) if root.is_dir() and f.is_relative_to(root) else str(f)
            for i, line in enumerate(text.splitlines(), 1):
                is_match = compiled.search(line) is not None
                yield rel, i, line[:200], is_match, len(line) > 200
                if is_match and output_mode == "files":
                    break
    return _grep_result(records(), output_mode, context_lines)
