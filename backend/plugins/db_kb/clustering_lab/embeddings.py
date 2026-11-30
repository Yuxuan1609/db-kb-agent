"""Optional symmetric embedding features; no model or network is loaded here."""
from __future__ import annotations

import math
from pathlib import Path

from .contracts import fingerprint, read_json, write_json


def _vector(value, dimensions):
    if hasattr(value, "tolist"):
        value = value.tolist()
    if (not isinstance(value, list) or len(value) != dimensions
            or any(type(v) not in (float, int) or not math.isfinite(v) for v in value)):
        raise ValueError("Embedding provider/cache returned invalid vector dimensions or values")
    return value


def encode_case_profiles(case, cache_dir, *, provider=None, identity=None,
                         chunk_chars=2000, batch_size=32):
    """Return every chunk vector, leaving pooling and similarity to the strategy.

    Provider implements encode_clustering(list[str]). Identity must describe its
    actual model/revision/options; credentials must never be supplied here.
    Character chunks do not establish a tokenizer limit: providers must reject
    oversized inputs or implement checked token-aware splitting, never truncate.
    """
    if provider is None:
        return {"case_id": case["case_id"], "projection_id": case.get("projection_id"), "status": "disabled", "chunks": [],
                "missing_profile_ids": [], "cache_hits": 0, "cache_misses": 0}
    required = {"provider", "model", "revision", "task", "dimensions", "options"}
    if not isinstance(identity, dict) or set(identity) != required:
        raise ValueError("Embedding identity requires provider/model/revision/task/dimensions/options")
    if (any(not isinstance(identity[k], str) or not identity[k].strip()
            for k in ("provider", "model", "revision")) or identity["task"] != "clustering"
            or type(identity["dimensions"]) is not int or identity["dimensions"] <= 0
            or not isinstance(identity["options"], dict)):
        raise ValueError("Invalid symmetric embedding identity")
    if type(chunk_chars) is not int or chunk_chars < 1 or type(batch_size) is not int or batch_size < 1:
        raise ValueError("Embedding chunk and batch sizes must be positive integers")
    fingerprint(identity)
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    chunks, missing, unique = [], [], {}
    for profile in case["business_profiles"]:
        text = profile["text"]
        if not text.strip():
            missing.append(profile["profile_id"])
            continue
        for start in range(0, len(text), chunk_chars):
            body = text[start:start + chunk_chars]
            key = fingerprint({"identity": identity, "text": body})
            unique.setdefault(key, body)
            chunks.append({"profile_id": profile["profile_id"], "start": start,
                           "end": start + len(body), "cache_key": key})
    vectors, pending = {}, []
    for key, body in unique.items():
        path = cache_dir / f"{key}.json"
        if path.exists():
            record = read_json(path)
            payload = {k: v for k, v in record.items() if k != "checksum"}
            if record.get("key") != key or record.get("checksum") != fingerprint(payload):
                raise ValueError("Embedding cache checksum mismatch")
            vectors[key] = _vector(record["vector"], identity["dimensions"])
        else:
            pending.append(key)
    hits = len(vectors)
    for offset in range(0, len(pending), batch_size):
        keys = pending[offset:offset + batch_size]
        encoded = provider.encode_clustering([unique[k] for k in keys])
        if len(encoded) != len(keys):
            raise ValueError("Embedding provider returned the wrong batch length")
        checked = [_vector(v, identity["dimensions"]) for v in encoded]
        for key, vector in zip(keys, checked):
            vectors[key] = vector
            payload = {"key": key, "vector": vector}
            write_json(cache_dir / f"{key}.json", {**payload, "checksum": fingerprint(payload)})
    return {"case_id": case["case_id"], "projection_id": case.get("projection_id"), "status": "available", "identity": identity,
            "chunk_chars": chunk_chars, "chunks": chunks, "vectors": vectors,
            "missing_profile_ids": missing, "cache_hits": hits, "cache_misses": len(pending)}
