"""Deterministic semantic completion, always within an existing owner's patch.

The result still requires M3 validation. No reads, executions, approvals or new
assets are implied by deriving these narrowly supported additions.
"""
from collections import defaultdict
from copy import deepcopy
import re

from .engine import normalize_table_identifier
from .physical_lineage import _physical
from .processing_contracts import canonical_hash, finalize_patch


_PLACEHOLDERS = {
    "", "Source evidence is captured; knowledge claims are pending semantic processing.",
    "Script bytes are captured; business explanation is pending semantic processing.",
}


def _unique(rows):
    values = {canonical_hash(row): row for row in rows}
    return [values[key] for key in sorted(values)]


def _locked(raw):
    return bool((raw.get("verification") or {}).get("locked")) or raw.get("basis") == "verified"


def _canonical(name):
    return normalize_table_identifier(name)["canonical"]


def _matches_ref(candidate, refs):
    return any(ref.get("source_version_id") == candidate.get("source_version_id")
               and (ref.get("unit_id") == candidate.get("unit_id") or
                    (not ref.get("unit_id") and any(ref.get("locator") == c.get("locator")
                                                   for c in candidate.get("evidence", [])))) for ref in refs)


def _supported_claims(claims, fallback_evidence):
    """Use the same support and eligibility rules for old and incoming claims."""
    return [{**claim, "evidence": claim.get("evidence") or fallback_evidence}
            for claim in sorted(claims, key=lambda c: c["claim_id"])
            if (claim.get("statement") or claim.get("text"))
            and claim.get("basis") not in {"pending", "conflict", "unknown"}
            and (claim.get("evidence") or fallback_evidence)]


def _render_claims(claims, *, legacy=False):
    """A reversible rendering: no paraphrase, inferred relationship or blending."""
    lines = []
    for claim in claims:
        lines.append("- " + (claim.get("statement") or claim["text"]))
        if claim.get("note"):
            lines.append("  " + claim["note"])
        versions = sorted({ref["source_version_id"] for ref in claim.get("evidence", [])})
        lines.append("  [" + claim.get("basis", "unknown") + "; " + ", ".join(versions) + "]")
    content = "\n".join(lines)
    # The content digest recognises our unchanged rendering even after inherited
    # TextAsset evidence has grown. A manually changed body never matches it.
    marker = (f"1 {canonical_hash(claims)}" if legacy else
              f"2 {canonical_hash(claims)} {canonical_hash(content)}")
    return f"<!-- db-kb:claims-body/{marker} -->\n\n{content}"


def _generated_body_unchanged(body):
    match = re.fullmatch(r"<!-- db-kb:claims-body/2 [0-9a-f]+ ([0-9a-f]+) -->\n\n([\s\S]*)", body)
    return bool(match and match[1] == canonical_hash(match[2]))


def complete_patches(plan, assets, evidence_index, patches):
    """Return ``(completed_patches, dispositions)`` without mutating inputs.

    One selected patch per owner is required, just as in M3. Omitted owners are
    reported as pending; this function never creates another owner's submission.
    Source facts are deterministic, not LLM reading receipts.
    """
    by_owner, dispositions = {}, []
    for patch in patches:
        owner = patch["shard_id"]
        if owner in by_owner and by_owner[owner] != patch:
            raise ValueError("Completion requires one selected patch per owner")
        by_owner[owner] = deepcopy(patch)
    units = {u["unit_id"]: u for u in evidence_index.get("units", [])}
    table_nodes = defaultdict(list)
    for nid, node in assets.nodes.items():
        name = node.raw.get("object", {}).get("fully_qualified_name")
        if name and node.raw.get("object", {}).get("type") != "temp_pipeline":
            table_nodes[_canonical(name)].append(nid)

    def disposition(kind, asset, status, **details):
        dispositions.append({"kind": kind, "asset_id": asset, "status": status, **details})

    def selected(kind, asset):
        owner = plan["ownership"][kind].get(asset)
        return owner, by_owner.get(owner)

    def field_exists(nid, field):
        return any(f["field_id"] == field for f in assets.nodes[nid].raw.get("fields", []))

    def frozen_single_step(candidate):
        unit = units.get(candidate.get("unit_id"), {})
        if unit.get("source_version_id") != candidate.get("source_version_id"):
            return False
        facts = unit.get("sql_structure", {})
        keys = ("source_table", "source_column", "target_table", "target_column", "char_range")
        if not any(all(row.get(k) == candidate.get(k) for k in keys) for row in facts.get("field_mappings", [])):
            return False
        steps = [*unit.get("sql_steps", []), *([unit["sql_step"]] if unit.get("sql_step") else [])]
        return any(step.get("evidence_unit_id") == unit.get("unit_id")
                   and _physical(step.get("physical_target", "")) == _physical(candidate["target_table"])
                   and _physical(candidate["source_table"]) in {_physical(n) for n in step.get("physical_reads", [])}
                   for step in steps)

    candidates = evidence_index.get("field_mapping_candidates", [])
    direct_candidates = [c for c in candidates if c.get("basis") == "direct" and c.get("evidence")]
    candidates_by_nodes = defaultdict(list)
    candidates_by_target_phys = defaultdict(list)
    for c in direct_candidates:
        src_canon = _canonical(c["source_table"])
        dst_canon = _canonical(c["target_table"])
        for left_id in table_nodes.get(src_canon, ()):
            for right_id in table_nodes.get(dst_canon, ()):
                candidates_by_nodes[left_id, right_id].append(c)
        candidates_by_target_phys[_physical(c["target_table"])].append((_physical(c["source_table"]), c))

    for eid, edge in sorted(assets.edges.items()):
        raw = edge.raw
        if raw.get("kind") != "lineage" or raw.get("lineage_level", "direct") != "direct" or raw.get("via_compressed_tables"):
            continue
        left, right = raw["from_node_id"], raw["to_node_id"]
        accepted = [c for c in candidates_by_nodes.get((left, right), ())
                    if (_matches_ref(c, raw.get("evidence", [])) if raw.get("evidence") else frozen_single_step(c))
                    and field_exists(left, c["source_column"]) and field_exists(right, c["target_column"])]
        if not accepted:
            continue
        owner, patch = selected("edges", eid)
        if patch is None or _locked(raw):
            disposition("field_mapping", eid, "owner_pending" if patch is None else "preserved", owner=owner)
            continue
        update = patch.setdefault("edges_semantic", {}).get(eid, {})
        existing = [*raw.get("field_mappings", []), *update.get("field_mappings", [])]
        known = {(m["from_field"].removeprefix(left + "."), m["to_field"].removeprefix(right + ".")) for m in existing}
        grouped = defaultdict(list)
        for row in accepted:
            grouped[row["source_column"], row["target_column"]].append(row)
        for key, rows in sorted(grouped.items()):
            if key in known:
                continue
            expressions = sorted({(r["source_version_id"], r.get("expression", "")) for r in rows})
            update.setdefault("field_mappings", []).append({
                "from_field": left + "." + key[0], "to_field": right + "." + key[1], "basis": "direct",
                "note": "\n".join(version + ": " + expression for version, expression in expressions),
                "evidence": _unique([ref for row in rows for ref in row["evidence"]])})
            patch["edges_semantic"][eid] = update
            disposition("field_mapping", eid, "added", owner=owner, from_field=key[0], to_field=key[1])

    if plan["schema_version"] == "2.0":
        for pid, graph in sorted(assets.pipeline_subgraphs.items()):
            owner, patch = selected("nodes", pid)
            for lid, step in sorted(graph["records"].items()):
                if step["kind"] != "step" or not step.get("write_local_id"):
                    continue
                output = graph["records"][step["write_local_id"]]
                out_fields = {f["field_id"] for f in output.get("fields", [])}
                for src_phys, row in candidates_by_target_phys.get(output.get("physical_name"), ()):
                    if (row["target_column"] not in out_fields
                            or not _matches_ref(row, step.get("evidence", []))):
                        continue
                    for input_id in step["read_local_ids"]:
                        source = graph["records"][input_id]
                        if (src_phys != source.get("physical_name")
                                or not any(f["field_id"] == row["source_column"] for f in source.get("fields", []))):
                            continue
                        if patch is None or _locked(assets.nodes[pid].raw) or _locked(step) or _locked(step.get("semantic", {})):
                            disposition("local_mapping", pid, "owner_pending" if patch is None else "preserved", owner=owner, local_id=lid)
                            continue
                        update = patch.get("pipeline_details", {}).get(pid, {}).get(lid, {})
                        mapping = {"from_local_id": input_id, "from_field": row["source_column"],
                                   "to_local_id": step["write_local_id"], "to_field": row["target_column"],
                                   "basis": "direct", "note": row.get("expression", ""), "evidence": deepcopy(row["evidence"])}
                        names = ("from_local_id", "from_field", "to_local_id", "to_field")
                        old = [*step.get("semantic", {}).get("field_mappings", []), *update.get("field_mappings", [])]
                        if not any(all(m.get(k) == mapping[k] for k in names) for m in old):
                            update.setdefault("field_mappings", []).append(mapping)
                            # Local record support is explicit in M3, even when
                            # every mapping also carries its own exact range.
                            update["evidence"] = _unique([*update.get("evidence", []), *row["evidence"]])
                            patch.setdefault("pipeline_details", {}).setdefault(pid, {})[lid] = update
                            disposition("local_mapping", pid, "added", owner=owner, local_id=lid)

    for tid, text in sorted(assets.texts.items()):
        owner, patch = selected("texts", tid)
        if patch is None:
            continue
        if _locked(text.raw):
            disposition("text_completion", tid, "preserved", owner=owner)
            continue
        drafts = patch.setdefault("texts_draft", [])
        matching = [d for d in drafts if d.get("text_id") == tid]
        if len(matching) > 1:
            continue  # Preserve invalid input for M3 to reject.
        draft = matching[0] if matching else {"text_id": tid}
        before = deepcopy(draft)
        claims = {c["claim_id"]: deepcopy(c) for c in text.raw.get("claims", [])}
        for claim in draft.get("claims", []):
            old = claims.get(claim["claim_id"], {})
            if not _locked(old):
                claims[claim["claim_id"]] = {**old, **deepcopy(claim)}
        usable = _supported_claims(claims.values(), draft.get("evidence") or text.raw.get("evidence"))
        body = draft.get("body", text.body).strip()
        old_claims = _supported_claims(text.raw.get("claims", []), text.raw.get("evidence"))
        generated_unchanged = (_generated_body_unchanged(body) or
                               bool(old_claims) and body == _render_claims(old_claims, legacy=True))
        if usable and (body in _PLACEHOLDERS or generated_unchanged):
            draft["body"] = _render_claims(usable)
            draft["evidence"] = _unique([*draft.get("evidence", []), *[r for c in usable for r in c["evidence"]]])
            disposition("claims_body", tid, "added", owner=owner, claims_fingerprint=canonical_hash(usable))
        versions = {v["source_version_id"] for v in text.raw.get("script_versions", [])}
        links, refs = [], []
        for unit in units.values():
            if unit["source_version_id"] not in versions or (unit.get("text_ids") and tid not in unit["text_ids"]):
                continue
            writes = unit.get("sql_structure", {}).get("writes", [])
            for write in writes:
                for name in [write["physical_target"], *write["physical_reads"]]:
                    nodes = table_nodes.get(_canonical(name), [])
                    if len(nodes) == 1:
                        links.append({"target_type": "node", "target_id": nodes[0], "role": "describes"})
                        refs.append({k: deepcopy(unit[k]) for k in ("source_version_id", "unit_id", "locator")})
        for pid, graph in assets.pipeline_subgraphs.items():
            for record in graph["records"].values():
                if record["kind"] == "step" and record.get("source_version_id") in versions and tid in record.get("text_ids", []):
                    links.append({"target_type": "node", "target_id": pid, "role": "describes"})
                    refs.extend(record.get("evidence", []))
        previous_links = draft.get("links", text.raw.get("links", []))
        joined = _unique([*previous_links, *links])
        if links and _unique(previous_links) != joined:
            draft["links"] = joined
            draft["evidence"] = _unique([*draft.get("evidence", []), *refs])
            disposition("script_links", tid, "added", owner=owner, link_count=len(joined))
        if draft != before and not matching:
            drafts.append(draft)
    return ([finalize_patch(by_owner[owner]) for owner in sorted(by_owner)],
            sorted(_unique(dispositions), key=canonical_hash))
