"""Deterministic decoding and line matching, independent of plugins and registries."""
from __future__ import annotations

import json
import re
import subprocess


def decode_bytes_auto(raw: bytes) -> tuple[str, str]:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "utf-16"
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def matching_lines(lines, pattern, *, literal=False, case_sensitive=True,
                   backend="auto", timeout=10):
    """Return 1-based matching lines. Both engines consume the same decoded lines.

    rg receives UTF-8 over stdin, never a model-selected path or shell command.
    Only absence of rg selects Python; invalid regexes/timeouts remain errors.
    """
    if backend not in {"auto", "rg", "python"}:
        raise ValueError("Unknown search backend")
    if backend != "python":
        cmd = ["rg", "--no-config", "--json", "--text", "--encoding", "utf-8",
               "--case-sensitive" if case_sensitive else "--ignore-case"]
        if literal:
            cmd.append("--fixed-strings")
        cmd.extend(["-e", pattern, "--", "-"])
        try:
            result = subprocess.run(cmd, input=("\n".join(lines) + "\n").encode("utf-8"),
                                    capture_output=True, timeout=timeout)
        except FileNotFoundError:
            if backend == "rg":
                raise
        else:
            if result.returncode not in {0, 1}:
                raise ValueError("Invalid search: " + result.stderr.decode("utf-8", errors="replace")[:500])
            hits = [event["data"]["line_number"] for row in result.stdout.splitlines()
                    if (event := json.loads(row))["type"] == "match"]
            return [number for number in hits if number <= len(lines)], "rg"
    compiled = re.compile(re.escape(pattern) if literal else pattern,
                          0 if case_sensitive else re.IGNORECASE)
    return [i for i, line in enumerate(lines, 1) if compiled.search(line)], "python"
