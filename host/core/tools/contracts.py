"""Opt-in regular-tool argument contracts and machine-readable failures."""
from __future__ import annotations

from copy import deepcopy
import math
import subprocess

import httpx
from jsonschema import Draft202012Validator, validators


def _finite_number(checker, value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_Validator = validators.extend(Draft202012Validator, type_checker=
    Draft202012Validator.TYPE_CHECKER.redefine_many({
        "integer": lambda checker, value: type(value) is int,
        "number": _finite_number,
    }))


class ToolArgumentError(ValueError):
    """An admission failure whose payload survives all tool dispatch paths."""

    def __init__(self, message: str, *, argument: str = "$"):
        super().__init__(message)
        self.payload = {"error": message, "error_code": "invalid_argument", "argument": argument}


def contract_schema(schema: dict) -> dict:
    """Copy a function schema and declare strict arguments plus common controls."""
    result = deepcopy(schema)
    params = result["function"]["parameters"]
    params["additionalProperties"] = False
    props = params.setdefault("properties", {})
    props.setdefault("sync", {"type": "boolean"})
    props["timeout"] = {**props.get("timeout", {}), "type": "number", "exclusiveMinimum": 0,
                        "description": "Positive finite timeout in seconds; omitted uses the configured default"}
    _Validator.check_schema(params)
    return result


def validate_arguments(schema: dict, args) -> None:
    """Reject unknown keys, coercions, invalid bounds and incompatible variants."""
    error = next(_Validator(schema["function"]["parameters"]).iter_errors(args), None)
    if error is not None:
        path = "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                             for part in error.absolute_path)
        detail = error.message
        if error.context:
            detail = "arguments must satisfy exactly one variant: " + "; ".join(
                dict.fromkeys(child.message for child in error.context))
        raise ToolArgumentError(f"Invalid arguments at {path}: {detail}", argument=path)


def error_payload(exc: Exception, *, default: str = "execution_failed") -> dict:
    """Classify typed exceptions without guessing from human-readable messages."""
    if isinstance(exc, ToolArgumentError):
        return dict(exc.payload)
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, httpx.TimeoutException)):
        code = "timeout"
    elif isinstance(exc, PermissionError):
        code = "permission_denied"
    elif isinstance(exc, FileNotFoundError):
        code = "not_found"
    elif isinstance(exc, UnicodeError):
        code = "decode_error"
    elif isinstance(exc, httpx.HTTPError):
        code = "network_error"
    elif isinstance(exc, OSError):
        code = "io_error"
    else:
        code = default
    return {"error": str(exc) or type(exc).__name__, "error_code": code}
