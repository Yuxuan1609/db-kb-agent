"""Derived reading pages rendered from the same semantic projections as tools."""
from __future__ import annotations

import html
import json
import posixpath
from urllib.parse import quote

from .asset_model import KnowledgeAssets
from .asset_projection import Projection, _semantic


def _name(value):
    return quote(str(value), safe="-_~.")


def _cell(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value or "").replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def _link(label, target, page, anchor=None):
    relative = posixpath.relpath(target, posixpath.dirname(page) or ".")
    return f"[{_cell(label)}]({relative}" + (f"#{_name(anchor)}" if anchor else "") + ")"


def _object_path(nid):
    return f"views/objects/{_name(nid)}.md"


def _domain_path(did):
    return f"views/domains/{_name(did)}.md"


def _text_path(tid):
    return f"texts/{_name(tid)}.md"


def _object_link(identity, page):
    return _link(identity["name"], _object_path(identity["node_id"]), page)


def _table(headers, rows):
    return ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
            *["| " + " | ".join(_cell(cell) for cell in row) + " |" for row in rows], ""]


def _field_table(fields, *, page=None, node_id=None):
    def meaning(row):
        value = row["meaning"] or "Unknown; definition not supplied"
        if row.get("constraints"):
            value += " · " + _cell(row["constraints"])
        if row.get("variant_note"):
            value += " · " + row["variant_note"]
            if page is not None and node_id is not None:
                value += " · " + _link("Variant details", f"views/objects/{_name(node_id)}/field-{_name(row['field_id'])}-variants.md", page)
        return value
    return _table(["Field", "Type", "Business meaning / usage / evidence boundary", "Basis"],
                  [(row["name"], row["data_type"], meaning(row), row["basis"]) for row in fields])


def _variant_lines(rows):
    lines = []
    for row in rows:
        scope = ("Field " + str(row["field_id"])) if row.get("field_id") else "Object"
        origin = row.get("origin_name") or row.get("origin_id") or row.get("kind", "variant")
        lines += [f"### {_cell(scope)} — {_cell(origin)}", ""]
        if row.get("origin_id"):
            lines += [f"Origin identity: `{row['origin_id']}`", ""]
        for key, value in (row.get("values") or {}).items():
            lines += [f"- {_cell(key)}: {_cell(value)}"]
        for key in ("note", "verification"):
            if row.get(key):
                lines += [f"- {_cell(key)}: {_cell(row[key])}"]
        lines += [""]
    return lines


def _variant_pages(projection, nid, pages):
    rows = projection.variant_assertions(nid)
    if not rows:
        return None
    root = f"views/objects/{_name(nid)}"
    path = root + "/variants.md"
    node_rows = [row for row in rows if not row.get("field_id")]
    fields = sorted({row["field_id"] for row in rows if row.get("field_id")})
    body = [f"# Scoped logical variants: {_cell(projection.identities[nid]['name'])}", "",
            _link("Object overview", _object_path(nid), path), "",
            "These assertions retain their physical/time origin. The canonical summary does not override these differences.", "",
            *_variant_lines(node_rows[:20])]
    for offset in range(20, len(node_rows), 20):
        more_path = root + f"/object-variants-{offset + 1}.md"
        pages[more_path] = "\n".join([f"# Object variant assertions: {nid}, {offset + 1} onward", "",
                                         _link("Variant overview", path, more_path), "", *_variant_lines(node_rows[offset:offset + 20])]) + "\n"
        body += [f"- {_link('More object variant assertions', more_path, path)}"]
    if fields:
        body += ["## Field variants", ""]
    for fid in fields:
        field_rows = [row for row in rows if row.get("field_id") == fid]
        field_path = root + f"/field-{_name(fid)}-variants.md"
        field_body = [f"# Scoped field variants: {nid}#field.{fid}", "", _link("Variant overview", path, field_path), "", *_variant_lines(field_rows[:20])]
        for offset in range(20, len(field_rows), 20):
            more_path = root + f"/field-{_name(fid)}-variants-{offset + 1}.md"
            pages[more_path] = "\n".join([f"# Field variant assertions: {nid}#field.{fid}, {offset + 1} onward", "",
                                             _link("Field variant overview", field_path, more_path), "", *_variant_lines(field_rows[offset:offset + 20])]) + "\n"
            field_body += [f"- {_link('More scoped field assertions', more_path, field_path)}"]
        pages[field_path] = "\n".join(field_body) + "\n"
        body += [f"- {_link(fid, field_path, path)}: {len(field_rows)} scoped assertions"]
    pages[path] = "\n".join(body) + "\n"
    return path


def _claim_lines(claims):
    lines = []
    for row in claims:
        statement = row.get("statement") or row.get("text") or row.get("note") or ""
        claim_id = (str(row["text_id"]) + "/" if row.get("text_id") else "") + str(row.get("claim_id", "claim"))
        lines.append(f"- `{claim_id}` [{row.get('basis', 'unknown')}]: {_cell(statement)}")
        if row.get("verification"):
            lines.append(f"  - Verification: {_cell(row['verification'])}")
        for key, value in row.items():
            if key not in {"claim_id", "statement", "text", "note", "basis", "text_id", "verification"}:
                lines.append(f"  - {_cell(key)}: {_cell(value)}")
    return lines


def _mapping_lines(mappings):
    return _table(["Target field", "Source field", "Transformation / basis"],
                  [((str(row.get("to_local_id")) + "." if row.get("to_local_id") else "") + str(row.get("to_field") or row.get("target_field") or "unknown"),
                    (str(row.get("from_local_id")) + "." if row.get("from_local_id") else "") + str(row.get("from_field") or row.get("source_field") or "unknown"),
                    " · ".join(str(row[key]) for key in ("note", "transformation", "expression", "basis") if row.get(key))) for row in mappings])


def _relation_lines(rows, page):
    result = []
    for row in rows:
        peers = ", ".join(_object_link(peer, page) for peer in row.get("nodes", [])) or "self / variant-local relation"
        edge_link = _link(row["edge_id"], "views/relations.md", page, anchor=row["edge_id"])
        result.append(f"- {peers} — {edge_link}: {_cell(row.get('summary') or 'No conversion summary supplied')} [{row.get('basis', 'unknown')}]")
        if row.get("join_keys"):
            result.append(f"  - Join keys: {_cell(row['join_keys'])}")
        if row.get("script_ids"):
            result.append("  - Scripts: " + ", ".join(_link(tid, _text_path(tid), page) for tid in row["script_ids"]))
    return result


def _text_lines(texts, page):
    result = []
    for kind in sorted({row["kind"] for row in texts}, key=lambda kind: ({"knowledge": 0, "script": 1, "issue": 2}.get(kind, 3), kind)):
        result += [f"### {_cell(kind)}", ""]
        for row in texts:
            if row["kind"] == kind:
                label = row.get("title") or row["text_id"]
                result.append(f"- {_link(label, _text_path(row['text_id']), page)} (`{row['text_id']}`) — {_cell(row.get('summary'))}")
        result.append("")
    return result


def _domain_objects(objects, projection, page):
    roles = {"result": "Final result / delivery tables", "pipeline": "First-class pipelines",
             "intermediate": "Intermediate tables", "upstream": "Upstream inputs",
             "reference": "Reference objects", "unknown": "Role not established"}
    result = []
    for role, title in roles.items():
        if objects.get(role):
            result += [f"### {title}", ""]
            for card in objects[role]:
                identity = projection.identities[card["node_id"]]
                prose = card["card"]
                if prose.startswith(identity["name"] + " · "):
                    prose = prose[len(identity["name"]) + 3:]
                elif prose == identity["name"]:
                    prose = "Business summary not supplied"
                result.append(f"- {_object_link(identity, page)} — {_cell(prose)}")
            result.append("")
    return result


def _has_local_semantics(record):
    return any(value for key, value in (record.get("semantic") or {}).items() if key not in {"basis", "evidence", "verification"})


def _pipeline_pages(projection, nid, pages):
    path = f"views/pipelines/{_name(nid)}.md"
    data = projection.pipeline_projection(nid, limit=40)
    graph = projection.assets.pipeline_subgraphs[nid]
    body = [f"# Pipeline: {_cell(projection.identities[nid]['name'])}", "",
            f"ID: `{nid}` · Structure fingerprint: `{data['structure_fingerprint']}`", "",
            "Local records are secondary content; only the parent pipeline is a default graph asset.",
            "Macro reachability is not proof of a specific internal input/output path.", "",
            "## 1. Bound scripts and external boundaries", "", *_text_lines(data["scripts"], path)]
    for direction, label in (("input", "External inputs"), ("output", "External outputs")):
        body += [f"### {label}", ""]
        body += [f"- {_object_link(row, path)} ({_cell(row['title'])})" for row in data["boundaries"][direction]] or ["- Not registered"]
        body += [""]
    body += ["## 2. Dependency topology", "", f"Status: `{data['topology_status']}`. {data['ordering_note']}", ""]
    def record_lines(rows, current_page):
        return _table(["Local record", "Kind / operation", "Physical occurrence / version", "Semantic summary"],
                      [(_link(row["local_id"], f"views/pipelines/{_name(nid)}/local-{_name(row['local_id'])}.md", current_page)
                        if _has_local_semantics(graph["records"][row["local_id"]]) else row["local_id"],
                        row.get("op_type") or row["kind"],
                        f"{row.get('physical_name') or row.get('physical_target') or ''} ({row.get('source_version_id', '')})" + (" [cycle]" if row.get("cyclic") else ""),
                        row.get("summary") or "Structural record; no semantic explanation supplied") for row in rows])
    body += record_lines(data["records"], path)
    total = data["page"]["total"]
    for offset in range(40, total, 40):
        next_path = f"views/pipelines/{_name(nid)}/records-{offset + 1}.md"
        rows = projection.pipeline_projection(nid, offset=offset, limit=40)["records"]
        pages[next_path] = "\n".join([f"# Pipeline topology: {nid}, records {offset + 1} onward", "", _link("Pipeline overview", path, next_path), "", *record_lines(rows, next_path)]) + "\n"
        body.append(f"- {_link(f'Records {offset + 1}–{min(offset + 40, total)}', next_path, path)}")
    for lid, record in sorted(graph["records"].items()):
        if not _has_local_semantics(record):
            continue
        local_path = f"views/pipelines/{_name(nid)}/local-{_name(lid)}.md"
        local_body = [f"# Pipeline local semantics: `{lid}`", "", _link("Pipeline overview", path, local_path), "", f"Source version: `{record.get('source_version_id', '')}`", ""]
        for key, value in _semantic(record.get("semantic") or {}).items():
            if not value:
                continue
            local_body += [f"## {_cell(key)}", ""]
            if key == "field_mappings" and isinstance(value, list):
                local_body += _mapping_lines(value)
            elif key == "key_fields_semantic" and isinstance(value, list):
                local_body += _table(["Field", "Meaning", "Basis"], [(row.get("field_id"), row.get("comment") or row.get("usage_note") or row.get("semantic_gap"), row.get("basis", "unknown")) for row in value])
            elif isinstance(value, list):
                local_body += [f"- {_cell(row)}" for row in value] + [""]
            else:
                local_body += [_cell(value), ""]
        pages[local_path] = "\n".join(local_body) + "\n"
    body += ["", "## 3. Structural diagnostics", ""]
    body += [f"- {_cell(row)}" for row in data["diagnostics"]] or ["- None registered"]
    pages[path] = "\n".join(body) + "\n"


def render_asset_views(assets: KnowledgeAssets, *, publication: dict | None = None) -> dict[str, str]:
    projection = Projection(assets)
    overview = projection.get_catalog()
    pages = {}
    body = [f"# Knowledge Base: {_cell(overview['title'])}", "", f"Catalog: `{assets.catalog_id}` · Format: `{overview['format_version']}`", "",
            " · ".join(f"{key}: {count}" for key, count in overview["counts"].items()), "", "## 1. Catalog conventions", ""]
    for key, value in overview.get("meta", {}).items():
        body += [f"### {_cell(key)}", ""]
        body += ([f"- {_cell(row)}" for row in value] if isinstance(value, list) else [_cell(value)]) + [""]
    body += [f"{_link('Issues and evidence boundaries', 'views/issues.md', 'INDEX.md')} · {_link('Publication checks', 'checks/report.md', 'INDEX.md')}", "", "## 2. Business domains and core anchors", ""]
    for domain in overview["domains"]:
        did = domain["domain_id"]
        body += [f"### {_link(domain['title'], _domain_path(did), 'INDEX.md')}", "", _cell(domain["summary"]), "", " · ".join(f"{key}: {value}" for key, value in domain["counts"].items()), ""]
        for anchor in domain["anchors"]:
            candidates = [nid for nid, ident in projection.identities.items() if ident["name"] == anchor["name"]]
            target = anchor.get("node_id") or (candidates[0] if len(candidates) == 1 else None)
            name = _object_link(projection.identities[target], "INDEX.md") if target else _cell(anchor["name"])
            body.append(f"- {name} — {_cell(anchor['summary'])}")
        body += [""]
    if overview["global_texts"]:
        body += ["## 3. Global documents", "", *_text_lines(overview["global_texts"], "INDEX.md")]
    pages["INDEX.md"] = "\n".join(body) + "\n"

    for did in sorted(assets.metadata.get("domains") or {}):
        path = _domain_path(did)
        view = projection.get_domain(did)
        body = [f"# Domain: {_cell(view['title'])}", "", f"ID: `{did}` · Objects: {view['counts']['objects']} · Texts: {view['counts']['texts']}", "", "## 1. Business Overview", "", str(view["summary"]).strip() or "No overview supplied.", "", "## 2. Entry & Core Delivery Tables", ""]
        body += [f"- {_object_link(row, path)} ({_cell(row['title'])})" for row in view["entries"]] or ["- No entry declared"]
        body += ["", "## 3. Domain Objects", "", *_domain_objects(view.get("objects", {}), projection, path)]
        for offset in range(100, view["pages"]["objects"]["total"], 100):
            next_path = f"views/domains/{_name(did)}/objects-{offset + 1}.md"
            continuation = projection.get_domain(did, section="objects", offset=offset)
            pages[next_path] = "\n".join([f"# Domain objects: {did}, {offset + 1} onward", "", _link("Domain overview", path, next_path), "", *_domain_objects(continuation["objects"], projection, next_path)]) + "\n"
            body.append(f"- {_link(f'Objects {offset + 1} onward', next_path, path)}")
        body += ["", "## 4. Linked Scripts & Knowledge Texts", "", *_text_lines(view.get("texts", []), path)]
        for key in ("entries", "texts"):
            for offset in range(100, view["pages"][key]["total"], 100):
                next_path = f"views/domains/{_name(did)}/{key}-{offset + 1}.md"
                continuation = projection.get_domain(did, section=key, offset=offset)
                rendered = _text_lines(continuation[key], next_path) if key == "texts" else [f"- {_object_link(row, next_path)}" for row in continuation[key]]
                pages[next_path] = "\n".join([f"# Domain {key}: {did}, {offset + 1} onward", "", *rendered]) + "\n"
                body.append(f"- {_link(key + ' continuation', next_path, path)}")
        pages[path] = "\n".join(body) + "\n"

    for nid in sorted(assets.nodes):
        path = _object_path(nid)
        detail = projection.get_node(nid)
        ident = detail["identity"]
        body = [f"# Object: {_cell(ident['name'])}", "", "## 1. Identity & Logical Variants", "", f"ID: `{nid}` · Type: `{ident['object_type']}` · Basis: `{ident['basis']}`", "", f"Title: {_cell(ident['title'])}", "",
                "Domains: " + (", ".join(_link(did, _domain_path(did), path) for did in detail["domain_ids"]) or "Unassigned"), "", "Schemas: " + ", ".join(map(str, detail.get("schemas", []))), ""]
        for key in ("physical_variants", "time_variants"):
            if detail.get(key):
                body += [f"{key}: {_cell(detail[key])}", ""]
        body += ["## 2. Business Definition & Rules", "", _cell(detail["business_definition"]) or "Unknown; no business definition supplied.", ""]
        variant_path = _variant_pages(projection, nid, pages)
        if variant_path:
            body += [str(detail["variant_summary"]["note"]),
                     _link("Scoped object and field variant assertions", variant_path, path), ""]
        if detail.get("effect_outlook"):
            body += [f"Effect outlook: {_cell(detail['effect_outlook'])}", ""]
        body += ["## 3. Upstream & Downstream Lineage", ""]
        for key, title in (("upstream", "Upstream inputs"), ("downstream", "Downstream outputs"), ("associations", "Associations")):
            rows = detail.get(key) or []
            body += [f"### {title}", "", *_relation_lines(rows[:5], path)]
            total = detail["pages"][key]["total"]
            if total > 5:
                full_path = f"views/objects/{_name(nid)}/{key}.md"
                full_body = [f"# {title}: {_cell(ident['name'])}", "", _link("Object overview", path, full_path), ""]
                for offset in range(0, total, 100):
                    full_body += _relation_lines(projection.get_node(nid, section=key, offset=offset)[key], full_path)
                pages[full_path] = "\n".join(full_body) + "\n"
                body += [f"- {_link(f'All {total} {key} relations', full_path, path)}"]
            body += [""]
        if nid in assets.pipeline_subgraphs:
            pipe = detail["pipeline"]
            body += ["### Pipeline boundary and internal flow", "", "Inputs: " + ", ".join(_object_link(row, path) for row in pipe["boundaries"]["input"]), "Outputs: " + ", ".join(_object_link(row, path) for row in pipe["boundaries"]["output"]), _link("Expand dependency topology and versioned local semantics", f"views/pipelines/{_name(nid)}.md", path), "", "Macro reachability is not proof of a specific internal input/output path.", ""]
        body += ["## 4. Fields Dictionary", "", *_field_table(detail.get("fields", []), page=path, node_id=nid), "", "## 5. Linked Scripts, Claims & Source Provenance", "", *_text_lines(detail.get("linked_texts", []), path)]
        if detail.get("claims"):
            body += ["### Claims", "", *_claim_lines(detail["claims"]), ""]
        for key in ("fields", "linked_texts", "claims", "physical_variants", "time_variants"):
            total = detail["pages"][key]["total"]
            for offset in range(detail["pages"][key]["returned"], total, 100):
                section = "variants" if key.endswith("variants") else key
                next_path = f"views/objects/{_name(nid)}/{key}-{offset + 1}.md"
                more = projection.get_node(nid, section=section, offset=offset)
                rendered = (_field_table(more[key], page=next_path, node_id=nid) if key == "fields" else _text_lines(more[key], next_path) if key == "linked_texts" else _claim_lines(more[key]) if key == "claims" else [_cell(more[key])])
                pages[next_path] = "\n".join([f"# Object {key}: {nid}, {offset + 1} onward", "", *rendered]) + "\n"
                body.append(f"- {_link('More ' + key, next_path, path)}")
        provenance = detail.get("provenance") or {}
        body += ["### Provenance summary", "", f"{provenance.get('reference_count', 0)} evidence references across {provenance.get('source_version_count', 0)} source versions.", ""]
        body += [f"- `{row['source_version_id']}` [{row['availability']}] " + ", ".join(map(str, row.get("paths", []))) +
                 (" · lines " + _cell(row["line_ranges"]) + (f" (+{row['line_range_count'] - 3} ranges)" if row["line_range_count"] > 3 else "") if row.get("line_ranges") else "")
                 for row in provenance.get("sources", [])]
        total = detail["pages"]["provenance"]["total"]
        for offset in range(20, total, 20):
            next_path = f"views/objects/{_name(nid)}/provenance-{offset + 1}.md"
            more = projection.get_node(nid, section="provenance", offset=offset, limit=20)
            pages[next_path] = "\n".join([f"# Source provenance: {nid}, {offset + 1} onward", "", *[f"- {_cell(row)}" for row in more["provenance"]["sources"]]]) + "\n"
            body.append(f"- {_link('More source versions', next_path, path)}")
        pages[path] = "\n".join(body) + "\n"

    relation_body = ["# Relations", "", "Edges remain authoritative in graph/edges.yaml; this is the named reading view.", ""]
    assigned = set()
    groups = []
    for did in sorted(assets.metadata.get("domains") or {}):
        meta, nids, _ = projection._domain_members(did)
        eids = [eid for eid, edge in sorted(assets.edges.items()) if eid not in assigned and (set(nids) & edge.endpoints or eid in meta.get("edge_ids", []))]
        assigned.update(eids)
        groups.append((meta.get("name") or meta.get("title") or did, eids))
    groups.append(("Cross-domain / unassigned", sorted(set(assets.edges) - assigned)))
    for title, eids in groups:
        if not eids:
            continue
        relation_body += [f"## {_cell(title)}", ""]
        for eid in eids:
            row = projection.get_edge(eid)
            relation_body += [f'<a id="{html.escape(_name(eid), quote=True)}"></a>', f"### `{eid}` ({row['kind']})", "", " → ".join(_object_link(node, "views/relations.md") for node in row.get("nodes", [])), "", _cell(row.get("summary")) or "No relationship summary supplied.", ""]
            relation_body += [f"- {key}: {_cell(row[key])}" for key in ("transformation_id", "join_logic", "join_keys", "cardinality") if row.get(key)]
            relation_body += ["", *_mapping_lines(row.get("field_mappings", []))]
            for offset in range(100, row["pages"]["field_mappings"]["total"], 100):
                relation_body += _mapping_lines(projection.get_edge(eid, section="field_mappings", offset=offset)["field_mappings"])
            relation_body += _text_lines(row.get("linked_texts", []), "views/relations.md")
    pages["views/relations.md"] = "\n".join(relation_body) + "\n"

    issue_body = ["# Issues and evidence boundaries", "", *_text_lines([projection._text_card(tid) for tid, text in sorted(assets.texts.items()) if text.raw.get("kind") == "issue"], "views/issues.md"), "## Objects with explicit evidence boundaries", ""]
    boundaries = [(nid, node.raw) for nid, node in sorted(assets.nodes.items()) if "【证据边界标注】" in str(node.raw.get("business_definition") or "") or (not node.raw.get("fields") and node.raw.get("object", {}).get("type") != "temp_pipeline")]
    issue_body += _table(["Object", "Domain", "Evidence boundary"], [(_object_link(projection.identities[nid], "views/issues.md"), ", ".join(raw.get("domain_ids") or []), raw.get("business_definition") or "No registered fields; absence of DDL is not absence of an object") for nid, raw in boundaries])
    gaps = []
    for nid, graph in sorted(assets.pipeline_subgraphs.items()):
        _pipeline_pages(projection, nid, pages)
        for lid, record in sorted(graph["records"].items()):
            if record.get("kind") == "step" and record.get("semantic_requirement") != "structural" and not _has_local_semantics(record):
                gaps.append({"pipeline_node_id": nid, "local_id": lid, "source_version_id": record.get("source_version_id"), "original_paths": record.get("rel_paths", [])})
    if gaps:
        issue_body += ["## Pipeline gaps", ""]
        issue_body += [f"- {_link(row['pipeline_node_id'] + '/' + row['local_id'], 'views/pipelines/' + _name(row['pipeline_node_id']) + '.md', 'views/issues.md')}: no semantic explanation; source `{row['source_version_id']}`." for row in gaps]
    scope = publication or {}
    exceptions = scope.get("exceptions", [])
    described = [i for i in exceptions if isinstance(i, dict) and i.get("detail")]
    if described:
        issue_body += ["## Processing exceptions", "",
                       *_table(["Issue", "Code", "Shard", "Target", "Detail"], [
                           (i.get("issue_id"), i.get("code"), i.get("shard_id"), i.get("target"), i["detail"])
                           for i in described])]
    other = [i for i in exceptions if not isinstance(i, dict) or not i.get("detail")]
    issue_body += ["- " + _cell(_semantic(issue)) for issue in [
        *other, *scope.get("compiler_conflicts", []), *scope.get("compiler_issues", [])]]
    pages["views/issues.md"] = "\n".join(issue_body) + "\n"
    acceptance = [projection._text_card(tid) for tid, text in sorted(assets.texts.items()) if text.raw.get("kind") == "acceptance"]
    pages["checks/acceptance.md"] = "\n".join(["# Acceptance", "", *_text_lines(acceptance, "checks/acceptance.md")]) + "\n"
    pages["checks/report.md"] = (
        "# Delivery report\n\n" + f"- Nodes: {len(assets.nodes)}\n- Edges: {len(assets.edges)}\n- Texts: {len(assets.texts)}\n" + f"- Source versions: {len(assets.source_versions)}\n" + f"- Physical assets: {len(assets.nodes) - len(assets.pipeline_subgraphs)}\n" + f"- First-class pipelines: {len(assets.pipeline_subgraphs)}\n" + f"- Local steps without semantic explanation: {len(gaps)}\n" + "- Validation: structural load passed; SQL execution and business QA not performed.\n\n" + "## Dispatch scope\n\n```json\n" + json.dumps({key: scope.get(key, []) for key in ("active_shards", "deferred_shards", "missing_shards")}, ensure_ascii=False, indent=2, sort_keys=True) + "\n```\n")
    if "last_append" in scope:
        pages["checks/report.md"] += "\n## Latest append batch\n\n```json\n" + json.dumps(
            scope["last_append"], ensure_ascii=False, indent=2, sort_keys=True) + "\n```\n"
    if assets.pipeline_subgraphs or publication is not None:
        pages["checks/publication.json"] = json.dumps({"scope": scope, "pipeline_semantic_gaps": gaps}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return {relative: content.rstrip() + "\n" for relative, content in pages.items()}


def write_asset_views(assets: KnowledgeAssets, *, publication: dict | None = None) -> None:
    pages = render_asset_views(assets, publication=publication)
    root = assets.root.resolve()
    paths = {}
    for relative in pages:
        path = (root / relative).resolve()
        if path != root / "INDEX.md" and not any(path.is_relative_to(root / folder) for folder in ("views", "checks")):
            raise ValueError(f"View path escapes generated output: {relative}")
        paths[relative] = path
    for relative, content in pages.items():
        path = paths[relative]
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        try:
            temporary.write_text(content, encoding="utf-8", newline="\n")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    for folder in ("views/objects", "views/domains", "views/pipelines"):
        directory = (root / folder).resolve()
        if not directory.is_relative_to(root):
            raise ValueError(f"Generated view directory escapes catalog: {folder}")
        for path in directory.rglob("*.md"):
            resolved = path.resolve()
            if not resolved.is_relative_to(directory):
                raise ValueError(f"Generated view file escapes its directory: {path.name}")
            if resolved not in paths.values():
                path.unlink()
