"""One Unicode regexp dialect, evaluated in a terminable stdlib-only process.

The worker receives text already admitted by the Catalog boundary, never paths.
Running this file directly avoids importing the plugin or any model client.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys


class PatternTimeout(TimeoutError):
    """The complete match batch was not evaluated within its wall-clock limit."""


def _segments(query: str):
    parts, current, stack = [], [], []
    escaped = False
    in_class = False
    class_can_close = class_caret = False
    for char in query:
        if escaped:
            current.append(char)
            escaped = False
            if in_class:
                class_can_close = True
            continue
        if char == "\\":
            current.append(char)
            escaped = True
            continue
        if char == "[" and not in_class:
            in_class = True
            class_can_close = class_caret = False
        elif in_class:
            if char == "]" and class_can_close:
                in_class = False
            elif char == "^" and not class_can_close and not class_caret:
                class_caret = True
            else:
                class_can_close = True
        elif not in_class:
            if char in "({":
                stack.append(char)
            elif char in ")}" and stack and stack[-1] == {")": "(", "}": "{"}[char]:
                stack.pop()
            elif char.isspace() and not stack:
                if current:
                    parts.append(("".join(current), True))
                    current = []
                continue
        current.append(char)
    if current:
        parts.append(("".join(current), not (stack or in_class or escaped)))
    return parts


def split_patterns(query: str) -> list[str]:
    """Split only unescaped top-level whitespace; preserve alternation/groups."""
    return list(dict.fromkeys(original for original, _ in _segments(query)))


def prepare_patterns(query: str, mode: str = "regex", *, split: bool = True) -> list[dict]:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("A nonempty query pattern is required")
    if mode not in {"regex", "literal"}:
        raise ValueError("Pattern mode must be regex or literal")
    originals = split_patterns(query) if split and mode == "regex" else [query]
    result = []
    for index, original in enumerate(originals):
        fallback = False
        if mode == "regex":
            try:
                re.compile(original, re.IGNORECASE)
            except (re.error, OverflowError, RecursionError):
                fallback = True
            if any(not balanced for _, balanced in _segments(original)):
                fallback = True
        result.append({"pattern_id": f"p{index + 1}", "original": original,
                       "effective_mode": "literal" if fallback else mode,
                       "compile_fallback": fallback})
    return result


def _evaluate(payload):
    compiled = [(row["pattern_id"], re.compile(
        re.escape(row["original"]) if row["effective_mode"] == "literal" else row["original"],
        re.IGNORECASE)) for row in payload["patterns"]]
    matches = []
    for index, text in enumerate(payload["rows"]):
        for pattern_id, pattern in compiled:
            hit = pattern.search(text)
            if hit is not None:
                matches.append({"row_index": index, "pattern_id": pattern_id,
                                "start": hit.start(), "end": hit.end()})
    return matches


def match_rows(patterns: list[dict], rows: list[str], timeout: float = 10.0) -> list[dict]:
    """Return first match per pattern/row, or fail the whole batch honestly."""
    if timeout <= 0:
        raise PatternTimeout("Regex match deadline exhausted")
    if not patterns or not rows:
        return []
    payload = json.dumps({"patterns": patterns, "rows": rows}, ensure_ascii=False).encode("utf-8")
    process = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--worker"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        output, error = process.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.communicate()
        raise PatternTimeout("Regex worker exceeded its wall-clock limit") from exc
    if process.returncode:
        raise RuntimeError("Regex worker failed: " + error.decode("utf-8", errors="replace")[-400:])
    return json.loads(output.decode("utf-8"))


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        raise SystemExit("This module is an internal matching worker")
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    sys.stdout.buffer.write(json.dumps(_evaluate(request), ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8"))
