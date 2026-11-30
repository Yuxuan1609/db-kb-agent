"""Version-aware semantic and code search over the published Catalog only."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import re
import time

from .logical_assets import identity_aliases
from .query_contracts import QueryContext, QueryError
from .query_pattern_worker import PatternTimeout, match_rows, prepare_patterns


TOOL = "db_kb_search"
WEIGHTS = {"identity": 4, "fields": 3, "claims": 3, "definition": 2, "body": 2, "script_code": 1.5}
APPLICABLE = {"domain": {"identity", "definition"}, "node": {"identity", "definition", "fields"},
              "edge": {"identity", "definition", "fields"},
              "text": {"identity", "definition", "claims", "body"},
              "script": {"identity", "definition", "claims", "body", "script_code"}}
_NO_PROSE = {"evidence", "locator", "anchors", "char_range", "source_offsets", "code_preview",
             "script_versions", "content_sha256", "code_path", "abs_path", "verification"}


def _prose(value):
    if isinstance(value, dict):
        return " ".join(_prose(v) for k, v in value.items() if k not in _NO_PROSE)
    if isinstance(value, list):
        return " ".join(_prose(v) for v in value)
    return str(value) if value is not None else ""


def _read_query(tool, arguments, fingerprint):
    return {"tool": tool, "arguments": {**arguments, "expected_catalog_fingerprint": fingerprint}}


def _domains(assets, projection):
    memberships = defaultdict(set)
    declared = assets.metadata.get("domains") or {}
    for did in sorted(declared):
        meta, nodes, texts = projection._domain_members(did)
        memberships["domain", did].add(did)
        for nid in nodes:
            memberships["node", nid].add(did)
        for tid in texts:
            memberships["text", tid].add(did)
            memberships["script", tid].add(did)
        for eid, edge in assets.edges.items():
            if edge.endpoints.intersection(nodes) or eid in (meta.get("edge_ids") or []):
                memberships["edge", eid].add(did)
    return memberships


def _inventory(ctx, query):
    assets, projection = ctx.snapshot.assets, ctx.projection
    scopes = set(query.get("search_scopes") or WEIGHTS)
    kinds = set(query.get("asset_kinds") or APPLICABLE)
    if not any(scopes & APPLICABLE[kind] for kind in kinds):
        raise QueryError("invalid_arguments", "Selected asset kinds have no applicable search scope")
    requested_domains = set(query.get("domain_ids") or [])
    unknown = requested_domains - set(assets.metadata.get("domains") or {})
    if unknown:
        raise QueryError("unknown_identity", "Unknown domain", details={"domain_ids": sorted(unknown)})
    memberships = _domains(assets, projection)
    aliases = defaultdict(list)
    for alias, node_ids in identity_aliases(assets).items():
        for nid in node_ids:
            aliases[nid].append(alias)
    rows, groups, owners, diagnostics = [], defaultdict(list), {}, []
    versions_total = versions_scanned = 0

    def owner(kind, identity, raw, name):
        key = (kind, identity)
        domain_ids = sorted(memberships[key])
        if kind not in kinds or not scopes.intersection(APPLICABLE[kind]) or (requested_domains and not requested_domains.intersection(domain_ids)):
            return None
        if kind == "node" and query.get("role_filter", "all") != "all" and projection.role(identity) != query["role_filter"]:
            return None
        if kind == "text" and query.get("text_kinds") and raw.get("kind") not in query["text_kinds"]:
            return None
        primary = raw.get("primary_domain_id") or (raw.get("extensions", {}).get("db_kb", {}).get("primary_domain_id"))
        eligible = sorted(requested_domains.intersection(domain_ids)) if requested_domains else domain_ids
        display = primary if primary in eligible else (eligible[0] if eligible else None)
        owners[key] = {"asset_kind": kind, "asset_id": identity, "name": str(name),
                       "title": str(raw.get("title") or name), "domain_ids": domain_ids,
                       "all_domain_ids": domain_ids, "display_domain_id": display,
                       "domain_assignment": "declared_primary" if primary and display == primary else
                           ("deterministic_display" if display else "unassigned")}
        if primary in domain_ids:
            owners[key]["primary_domain_id"] = primary
        return key

    def virtual(key, scope, values, section, **bindings):
        if scope not in scopes:
            return
        kind, identity = key
        tool = "db_kb_get_" + ("text" if kind == "script" else kind)
        args = {"target" if kind == "node" else "domain_id" if kind == "domain" else "edge_id" if kind == "edge" else "text_id": identity}
        args["section"] = section
        args.update({k: v for k, v in bindings.items() if k in {"field_id", "local_id"} and v is not None})
        if "item_index" in bindings and not bindings.get("field_id"):
            args.update(offset=bindings["item_index"], limit=1)
        args.update({k: v for k, v in bindings.items() if k in {"body_offset", "body_limit"}})
        text = _prose(values)
        if not text:
            return
        group = (key, scope, "virtual")
        row_index = len(groups[group])
        locator = {"coordinate_kind": "virtual", "owner_kind": kind, "owner_id": identity,
                   "section": section, "row_index": row_index,
                   **{k: v for k, v in bindings.items() if k in {"field_id", "claim_id", "local_id"} and v is not None}}
        read = _read_query(tool, args, ctx.fingerprint)
        rows.append({"owner": key, "scope": scope, "text": text, "locator": locator,
                     "read_query": read, "group": group, "position": row_index})
        groups[group].append(len(rows) - 1)

    def physical(key, scope, text, metadata, *, first_line=0):
        if scope not in scopes:
            return
        parts = text.splitlines(keepends=True)
        offset = 0
        group = (key, scope, metadata.get("version_id") or metadata.get("text_id"))
        for index, part in enumerate(parts):
            content = part.rstrip("\r\n")
            if index >= first_line:
                locator = {"coordinate_kind": "physical", "abs_path": metadata["abs_path"],
                           "line_range": [index + 1, index + 1], "char_range": [offset, offset + len(content)],
                           **{k: metadata[k] for k in ("script_id", "text_id", "version_id", "source_version_id", "code_path", "content_sha256") if k in metadata}}
                read = _read_query("read_file", {"path": metadata["abs_path"], "offset": index + 1, "limit": 1}, ctx.fingerprint)
                rows.append({"owner": key, "scope": scope, "text": content, "locator": locator,
                             "read_query": read, "group": group, "position": len(groups[group])})
                groups[group].append(len(rows) - 1)
            offset += len(part)

    for did, raw in sorted((assets.metadata.get("domains") or {}).items()):
        ctx.check_time()
        raw = raw if isinstance(raw, dict) else {"name": str(raw)}
        key = owner("domain", did, raw, raw.get("name") or did)
        if key:
            virtual(key, "identity", [did, raw.get("name"), raw.get("title")], "all")
            virtual(key, "definition", [raw.get("summary"), raw.get("description")], "all")
    for nid, node in sorted(assets.nodes.items()):
        ctx.check_time()
        raw = node.raw
        key = owner("node", nid, raw, projection.identities[nid]["name"])
        if not key:
            continue
        virtual(key, "identity", [nid, projection.identities[nid]["name"], raw.get("title"), aliases[nid]], "all")
        virtual(key, "definition", [raw.get("business_definition"), raw.get("summary"), raw.get("effect_outlook")], "all")
        for index, field in enumerate(raw.get("fields") or []):
            virtual(key, "fields", field, "fields", field_id=field.get("field_id"), item_index=index)
        for index, variant in enumerate(raw.get("object", {}).get("physical_variants") or []):
            virtual(key, "identity", variant, "variants", item_index=index)
        for lid, record in sorted((assets.pipeline_subgraphs.get(nid) or {}).get("records", {}).items()):
            virtual(key, "definition", [record.get("name"), record.get("kind"), record.get("semantic"),
                                        record.get("physical_target")], "local", local_id=lid)
    for eid, edge in sorted(assets.edges.items()):
        ctx.check_time()
        raw = edge.raw
        name = (" → " if raw.get("kind") == "lineage" else " ↔ ").join(projection.identities[nid]["name"] for nid in
                    ([raw["from_node_id"], raw["to_node_id"]] if raw.get("kind") == "lineage" else sorted(edge.endpoints)))
        key = owner("edge", eid, raw, name)
        if not key:
            continue
        virtual(key, "identity", [eid, name], "all")
        virtual(key, "definition", [raw.get("summary"), raw.get("join_logic"), raw.get("join_keys"), raw.get("effect_outlook")], "all")
        for index, field in enumerate(raw.get("field_mappings") or []):
            virtual(key, "fields", field, "field_mappings", item_index=index)
    for tid, asset in sorted(assets.texts.items()):
        ctx.check_time()
        raw = asset.raw
        kind = "script" if raw.get("kind") == "script" else "text"
        key = owner(kind, tid, raw, raw.get("title") or tid)
        if not key:
            continue
        virtual(key, "identity", [tid, raw.get("title")], "all")
        virtual(key, "definition", [raw.get("summary"), raw.get("description")], "all")
        for index, claim in enumerate(raw.get("claims") or []):
            virtual(key, "claims", claim, "claims", claim_id=claim.get("claim_id"), item_index=index)
        if "body" in scopes:
            if asset.file_path:
                try:
                    metadata, content, encoding = ctx.snapshot.read_text(tid)
                except FileNotFoundError:
                    diagnostics.append({"code": "missing_published_file", "scope": tid,
                                        "message": "Registered text body could not be scanned"})
                    continue
                lines = content.splitlines(keepends=True)
                end = next((i for i, row in enumerate(lines[1:], 1) if row.strip() == "---"), None) if lines and lines[0].strip() == "---" else None
                if end is None:
                    raise QueryError("source_changed", "Registered Markdown frontmatter is missing", details={"text_id": tid})
                current_body = "".join(lines[end + 1:]).replace("\r\n", "\n").strip()
                if current_body != asset.body.replace("\r\n", "\n").strip():
                    raise QueryError("source_changed", "Registered Markdown body differs from the loaded Catalog", details={"text_id": tid})
                physical(key, "body", content, metadata, first_line=end + 1)
            else:
                body_offset = 0
                for row in asset.body.splitlines(keepends=True):
                    virtual(key, "body", row.rstrip("\r\n"), "body", body_offset=body_offset,
                            body_limit=max(1, min(50000, len(row))))
                    body_offset += len(row)
        if kind == "script" and "script_code" in scopes:
            versions = sorted(raw.get("script_versions") or [], key=lambda row: row["version_id"])
            versions_total += len(versions)
            for version in versions:
                ctx.check_time()
                try:
                    metadata, code, encoding = ctx.snapshot.read_script(tid, version)
                except FileNotFoundError:
                    diagnostics.append({"code": "missing_published_file", "scope": version["version_id"],
                                        "message": "Registered script could not be scanned"})
                    continue
                physical(key, "script_code", code, metadata)
                versions_scanned += 1
                if encoding == "utf-8-replace":
                    diagnostics.append({"code": "decode_degraded", "scope": version["version_id"],
                                        "message": "Script decoding required replacement characters"})
    return rows, groups, owners, diagnostics, versions_total, versions_scanned


def _ngrams(text):
    if len(text) < 4 or not re.fullmatch(r"[\u3400-\u9fff]+", text):
        return []
    return list(dict.fromkeys(text[index:index + size] for index in range(len(text))
                             for size in (2, 3) if index + size <= len(text)))[:24]


def _match(ctx, patterns, rows, deadline):
    timeout = min(ctx.deadline, deadline) - time.monotonic()
    return match_rows(patterns, [row["text"] for row in rows], timeout=timeout)


def _continuation(ctx, updates):
    return {"tool": TOOL, "arguments": {**ctx.query, **updates, "expected_catalog_fingerprint": ctx.fingerprint}}


def _match_view(ctx, rows, groups, index, hits, context_lines, *, compact=False, all_hits=None):
    row = rows[index]
    member_ids = groups[row["group"]]
    start = max(0, row["position"] - (0 if compact else context_lines))
    end = min(len(member_ids), row["position"] + (0 if compact else context_lines) + 1)
    previews, truncated = [], False
    for at in member_ids[start:end]:
        nearby = rows[at]
        nearby_hits = (all_hits or {}).get(at, hits if at == index else [])
        focus = min((h["start"] for h in nearby_hits), default=0)
        lo = max(0, focus - 50) if len(nearby["text"]) > 160 else 0
        text = nearby["text"][lo:lo + (80 if compact else 160)]
        cut = lo > 0 or lo + len(text) < len(nearby["text"])
        truncated |= cut
        preview = {"text": text, "is_match": bool(nearby_hits), "column_start": lo,
                   "column_end": lo + len(text), "text_truncated": cut}
        if nearby["locator"]["coordinate_kind"] == "physical":
            preview["line_number"] = nearby["locator"]["line_range"][0]
        else:
            preview["row_index"] = nearby["locator"]["row_index"]
        previews.append(preview)
    locator = deepcopy(row["locator"])
    locator["read_query"] = deepcopy(row["read_query"])
    direct = sorted({hit["pattern_id"] for hit in hits if not hit.get("weak")})
    weak = sorted({hit["pattern_id"] for hit in hits if hit.get("weak")})
    view = {"scope": row["scope"], "locator": locator, "matched_patterns": sorted(set(direct + weak)),
            "direct_patterns": direct, "weak_patterns": weak,
            "preview_lines": previews, "preview_truncated": truncated or compact,
            "read_query": deepcopy(row["read_query"])}
    if weak:
        view["fallback_tokenized"] = True
        view["fallback_tokens"] = sorted({hit["token"] for hit in hits if hit.get("weak")})
    return view


def run(assets, **query):
    ctx = QueryContext(assets, TOOL, query)
    patterns = prepare_patterns(query["query"], query.get("query_mode", "regex"))
    rows, groups, owners, diagnostics, versions_total, versions_scanned = _inventory(ctx, query)
    result = ctx.base()
    result.update(patterns=patterns, domains=[], total_hits=0,
                  search_scope={"asset_count": len(owners), "scanned_asset_count": len(owners),
                                "version_count": versions_total, "scanned_version_count": versions_scanned,
                                "filters": {k: deepcopy(query[k]) for k in ("domain_ids", "asset_kinds", "search_scopes", "text_kinds", "role_filter") if k in query}})
    result["diagnostics"] = diagnostics
    if diagnostics:
        result["coverage"] = {"complete": False, "reasons": sorted({d["code"] for d in diagnostics})}
        result["page"] = {"unit": "assets", "offset": query.get("offset", 0), "limit": query.get("limit", 20),
                          "returned": 0, "total": None, "total_kind": "unknown", "has_more": False, "next_query": None}
        result["total_hits"] = None
        result["search_scope"]["complete"] = False
        return ctx.finish(result, primary_count=0)
    hits_by_row = defaultdict(list)
    regex_deadline = min(ctx.deadline, time.monotonic() + ctx.settings["regex_timeout_seconds"])
    try:
        direct_hits = _match(ctx, patterns, rows, regex_deadline)
        for hit in direct_hits:
            hits_by_row[hit["row_index"]].append(hit)
        matched_patterns = {hit["pattern_id"] for hit in direct_hits}
        if not diagnostics:
            fallback_patterns, origin = [], {}
            for pattern in patterns:
                if pattern["pattern_id"] in matched_patterns:
                    continue
                tokens = _ngrams(pattern["original"])
                if not tokens:
                    continue
                pattern["fallback_tokenized"] = True
                pattern["fallback_tokens"] = tokens
                for index, token in enumerate(tokens):
                    identity = f"{pattern['pattern_id']}:g{index}"
                    fallback_patterns.append({"pattern_id": identity, "original": token, "effective_mode": "literal", "compile_fallback": False})
                    origin[identity] = (pattern["pattern_id"], token)
            fallback_hits = _match(ctx, fallback_patterns, rows, regex_deadline) if fallback_patterns else []
            tokens_by_owner = defaultdict(set)
            for hit in fallback_hits:
                pattern_id, token = origin[hit["pattern_id"]]
                tokens_by_owner[rows[hit["row_index"]]["owner"], pattern_id].add(token)
            for hit in fallback_hits:
                pattern_id, token = origin[hit["pattern_id"]]
                if len(tokens_by_owner[rows[hit["row_index"]]["owner"], pattern_id]) >= 2:
                    hits_by_row[hit["row_index"]].append({**hit, "pattern_id": pattern_id, "weak": True, "token": token})
    except PatternTimeout:
        result["coverage"] = {"complete": False, "reasons": ["regex_timeout"]}
        result["diagnostics"].append({"code": "regex_timeout", "scope": "search", "message": "Global ranking unavailable; narrow asset kinds, domains or search scopes"})
        result["page"] = {"unit": "assets", "offset": query.get("offset", 0), "limit": query.get("limit", 20),
                          "returned": 0, "total": None, "total_kind": "unknown", "has_more": False, "next_query": None}
        result["total_hits"] = None
        result["search_scope"]["complete"] = False
        return ctx.finish(result, primary_count=0)

    candidates = []
    by_owner = defaultdict(list)
    for index in hits_by_row:
        by_owner[rows[index]["owner"]].append(index)
    for key, indices in by_owner.items():
        direct, weak, score_parts = set(), set(), {}
        for index in indices:
            for hit in hits_by_row[index]:
                target = weak if hit.get("weak") else direct
                target.add(hit["pattern_id"])
                part = (hit["pattern_id"], rows[index]["scope"])
                score_parts[part] = max(score_parts.get(part, 0), WEIGHTS[part[1]] * (0.25 if hit.get("weak") else 1))
        weak -= direct
        indices.sort(key=lambda index: (not any(not h.get("weak") for h in hits_by_row[index]),
                                       -WEIGHTS[rows[index]["scope"]], str(rows[index]["locator"].get("version_id", "")),
                                       rows[index]["scope"], rows[index]["locator"].get("line_range", [rows[index]["position"]])[0]))
        candidates.append({**owners[key], "score": 10 * len(direct) + 2 * len(weak) + sum(score_parts.values()),
                           "matched_patterns": sorted(direct | weak), "direct_pattern_count": len(direct),
                           "weak_pattern_count": len(weak), "total_hits_in_asset": len(indices), "_indices": indices})
    candidates.sort(key=lambda row: (-row["direct_pattern_count"], -row["score"], row["asset_kind"], row["asset_id"]))
    for index, row in enumerate(candidates):
        row["global_rank"] = index
    result["total_hits"] = len(hits_by_row)
    result["coverage"] = {"complete": not diagnostics, "reasons": sorted({d["code"] for d in diagnostics})}
    result["search_scope"]["complete"] = not diagnostics
    asset_ref = query.get("asset_ref")
    if asset_ref:
        if (asset_ref["kind"], asset_ref["id"]) not in owners:
            raise QueryError("unknown_identity", "Asset continuation is outside the selected search scope")
        candidates = [row for row in candidates if (row["asset_kind"], row["asset_id"]) == (asset_ref["kind"], asset_ref["id"])]
        if not candidates and query.get("match_offset", 0) > 0:
            raise QueryError("invalid_cursor", "Match offset exceeds this asset's empty match set")
    offset, limit = query.get("offset", 0), query.get("limit", 1 if asset_ref else 20)
    if offset > len(candidates):
        raise QueryError("invalid_cursor", "Asset offset exceeds the complete result set")
    selected = []
    result["page"] = ctx.page("assets", offset, limit, 0, len(candidates))

    def regroup():
        domains = []
        positions = {}
        for asset in selected:
            did = asset["display_domain_id"]
            if did not in positions:
                meta = (assets.metadata.get("domains") or {}).get(did) or {}
                domains.append({"domain_id": did, "name": (meta.get("name") or meta.get("title") or did) if isinstance(meta, dict) and did else "Unassigned",
                                "assignment_basis": "asset_domain_assignment", "assets": []})
                positions[did] = len(domains) - 1
            domains[positions[did]]["assets"].append(asset)
        result["domains"] = domains
        result["page"] = ctx.page("assets", offset, limit, len(selected), len(candidates))

    def asset_view(candidate, count, compact=False):
        out = {k: deepcopy(v) for k, v in candidate.items() if k != "_indices"}
        match_offset = query.get("match_offset", 0) if asset_ref else 0
        indices = candidate["_indices"]
        if match_offset > len(indices):
            raise QueryError("invalid_cursor", "Match offset exceeds this asset's complete match set")
        out["matches"] = [_match_view(ctx, rows, groups, index, hits_by_row[index], query.get("context_lines", 1), compact=compact, all_hits=hits_by_row)
                          for index in indices[match_offset:match_offset + count]]
        next_offset = match_offset + len(out["matches"])
        has_more = next_offset < len(indices)
        out["matches_page"] = {"unit": "matches", "offset": match_offset, "limit": query.get("max_matches_per_asset", 3),
                               "returned": len(out["matches"]), "total": len(indices), "total_kind": "exact", "has_more": has_more,
                               "next_query": _continuation(ctx, {"asset_ref": {"kind": out["asset_kind"], "id": out["asset_id"]},
                                                                  "offset": 0, "limit": 1, "match_offset": next_offset}) if has_more else None}
        return out

    for candidate in candidates[offset:offset + limit]:
        count = query.get("max_matches_per_asset", 3)
        selected.append(asset_view(candidate, count))
        regroup()
        while not ctx.fits(result) and count > 1:
            count -= 1
            selected[-1] = asset_view(candidate, count)
            regroup()
        if not ctx.fits(result):
            selected[-1] = asset_view(candidate, count, compact=True)
            regroup()
        if not ctx.fits(result):
            selected.pop()
            regroup()
            if not selected:
                raise QueryError("response_item_too_large", "Minimum search item exceeds max_output_chars",
                                 recovery=[_continuation(ctx, {"max_output_chars": min(48000, max(12000, ctx.max_chars * 2)), "limit": 1})])
            break
    result["partial"] = bool(result["page"]["has_more"] or any(row["matches_page"]["has_more"] for row in selected) or diagnostics)
    result["partial_reasons"] = (["asset_pages"] if result["page"]["has_more"] else []) + (["match_pages"] if any(row["matches_page"]["has_more"] for row in selected) else []) + result["coverage"]["reasons"]
    result["search_scope"]["elapsed_seconds"] = round(time.monotonic() - ctx.started, 3)
    return ctx.finish(result, primary_count=len(selected))
