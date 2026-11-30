"""Read-only query snapshots and bounded caches for published Catalog evidence."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from threading import RLock

from core.config_loader import load_config
from core.text_io import decode_bytes_auto
from .asset_projection import Projection, asset_fingerprint
from .catalog_files import script_location, text_location

DEFAULT_SETTINGS = {
    "total_timeout_seconds": 30.0, "regex_timeout_seconds": 10.0,
    "cache_bytes": 64 * 1024 * 1024, "soft_output_bytes": 50000,
    "max_nodes": 100, "max_edges": 300, "max_paths": 20,
    "max_states": 200000, "max_internal_records": 2000,
}
_CACHE = OrderedDict()
_CACHE_BYTES = 0
_LOCK = RLock()


def query_settings():
    supplied = load_config().get("db_kb_query", {})
    result = dict(DEFAULT_SETTINGS)
    if not isinstance(supplied, dict):
        raise ValueError("db_kb_query configuration must be an object")
    for key, default in result.items():
        value = supplied.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"db_kb_query.{key} must be positive")
        if isinstance(default, int) and type(value) is not int:
            raise ValueError(f"db_kb_query.{key} must be an integer")
        result[key] = value
    return result


def _cached(key, factory, cap):
    global _CACHE_BYTES
    with _LOCK:
        if key in _CACHE:
            value, size = _CACHE.pop(key)
            _CACHE[key] = (value, size)
            return deepcopy(value)
    value = factory()
    # Account for both serialized payload and Python container overhead.
    size = 4 * len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    if size <= cap:
        with _LOCK:
            old = _CACHE.pop(key, None)
            if old:
                _CACHE_BYTES -= old[1]
            while _CACHE and _CACHE_BYTES + size > cap:
                _, (_, removed) = _CACHE.popitem(last=False)
                _CACHE_BYTES -= removed
            _CACHE[key] = (deepcopy(value), size)
            _CACHE_BYTES += size
    return value


class QuerySnapshot:
    def __init__(self, assets, expected_catalog_fingerprint=None):
        from .query_contracts import QueryError
        self.assets = assets
        self.projection = Projection(assets)
        self.fingerprint = self.projection.fingerprint
        self.root = str(Path(assets.root).resolve())
        self.settings = query_settings()
        self._reads = {}
        if expected_catalog_fingerprint is not None and expected_catalog_fingerprint != self.fingerprint:
            raise QueryError("stale_catalog", "Catalog changed; restart the semantic query")

    def _read(self, metadata):
        from .query_contracts import QueryError
        path = Path(metadata["abs_path"])
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        expected = metadata.get("content_sha256")
        if expected and digest != expected:
            raise QueryError("source_changed", "Registered source hash changed",
                             {"version_id": metadata.get("version_id")})
        self._reads[str(path)] = digest
        cache_key = (self.root, self.fingerprint, metadata.get("version_id", metadata.get("text_id")),
                     digest, "decoded-source/1")
        content, encoding = _cached(cache_key, lambda: decode_bytes_auto(raw), self.settings["cache_bytes"])
        return {**metadata, "content_sha256": digest}, content, encoding

    def read_script(self, script_id, version):
        if not version.get("content_sha256"):
            from .query_contracts import QueryError
            raise QueryError("invalid_arguments", "Registered source requires content_sha256")
        return self._read(script_location(self.assets, script_id, version))

    def read_text(self, text_id):
        from .query_contracts import QueryError
        path = text_location(self.assets, text_id)
        if path is None:
            raise QueryError("unknown_identity", "Text has no registered physical file",
                             {"text_id": text_id})
        return self._read({"text_id": text_id, "abs_path": path})

    def cached_analysis(self, namespace, version_id, content_sha256, factory):
        key = (self.root, self.fingerprint, version_id, content_sha256, namespace)
        return _cached(key, factory, self.settings["cache_bytes"])

    def verify(self):
        from .query_contracts import QueryError
        if asset_fingerprint(self.assets) != self.fingerprint:
            raise QueryError("stale_catalog", "Catalog changed during query")
        # Recheck resolved boundaries as well as bytes; a link swap must not pass.
        from .catalog_files import published_path
        for name, digest in self._reads.items():
            path = published_path(self.assets.root, name)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise QueryError("source_changed", "Published source changed during query")
