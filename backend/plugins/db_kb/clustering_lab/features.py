"""Provenance-separated features and restricted inputs for controlled experiments."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import re

from ..corpus_organizer import extract_sql_chinese_and_columns
from .contracts import contained, fingerprint, load_case, read_json, separate, write_json
from .sql_writes import static_writes

FEATURE_VERSION = "clustering-features-1"
CHANNELS = ("S", "D", "T", "P")


def _identity(record, key):
    return fingerprint({k: v for k, v in record.items() if k != key})


def _text(value):
    if isinstance(value, dict):
        return "\n".join(_text(v) for v in value.values())
    if isinstance(value, list):
        return "\n".join(_text(v) for v in value)
    return str(value) if value is not None else ""


def build_feature_set(case, bodies, *, schema_alignment=None):
    """Build audit features; raw case/provenance is never the strategy projection.

    S holds typed structural facts with opaque identities. Existing parsing,
    canonical table identities and path-derived script-family grouping stay fixed
    across trials: disabling P removes explicit path features, not those upstream
    preprocessing decisions. Semantic content can naturally repeat across channels.
    """
    objects, lookup = [], {}
    for kind, records, key in (("table", case["tables"], "node_id"),
                               ("family", case["families"], "family_id"),
                               ("document", case["documents"], "document_id")):
        for record in records:
            native = record[key]
            oid = "obj_" + fingerprint([kind, native])[:24]
            lookup[(kind, native)] = oid
            objects.append({"object_id": oid, "kind": kind, "native_id": native,
                            "is_target": kind == "table" and native in case["target_node_ids"]})
    table_ids = {t["table_name"]: lookup[("table", t["node_id"])] for t in case["tables"]}
    mention_ids = defaultdict(set)
    for name, oid in table_ids.items():
        mention_ids[name.casefold()].add(oid)
    for family in case["families"]:
        for path in family["metadata"]["files"]:
            mention_ids[Path(path.replace("\\", "/")).name.casefold()].add(lookup[("family", family["family_id"])])
    alternatives = "|".join(re.escape(k) for k in sorted(mention_ids, key=lambda k: (-len(k), k)))
    mention_pattern = re.compile(r"(?<![\w.])(?:" + alternatives + r")(?![\w.])", re.IGNORECASE) if alternatives else None
    units = {u["unit_id"]: u for u in case["evidence_units"]}
    macro = case.get('graph_interface_version') == 'macro-pipeline/2'
    pipes = {p['node_id']: p for p in case.get('pipeline_nodes', [])} if macro else {}
    rows = []

    def add(channel, oid, value, origin, unit_ids=()):
        if not value:
            return
        row = {"channel": channel, "object_id": oid, "value": value,
               "origin": origin, "evidence_unit_ids": sorted(set(unit_ids))}
        row["feature_id"] = "feat_" + fingerprint(row)[:24]
        rows.append(row)

    sql_terms = {}
    writes_by_table = defaultdict(list)
    for uid, unit in units.items():
        if unit["kind"] == "sql_statement":
            # Empty path is essential: the existing extractor also accepts path tokens.
            terms, columns = extract_sql_chinese_and_columns(bodies[uid], Path(), set(table_ids))
            sql_terms[uid] = "\n".join(terms + sorted(columns))
            steps = unit.get('sql_steps')
            for op in steps if steps is not None else static_writes(bodies[uid]):
                writes_by_table[op['target']].append((uid, op['mutation']))
                target = table_ids.get(op['target'])
                if target and op['mutation']:
                    inputs = sorted({table_ids.get(t) or 'input_' + fingerprint(t)[:24] for t in op['reads']})
                    if inputs:
                        add('S', target, {'relation': 'statement_inputs', 'object_ids': inputs},
                            {'method': 'static_statement_inputs'}, [uid])
                    for source in op['reads']:
                        if source in table_ids and source != op['target'] and not macro:
                            add('S', table_ids[source], {'relation': 'statement_lineage', 'object_ids': [target]},
                                {'method': 'static_statement_lineage'}, [uid])

    for table in case["tables"]:
        oid = lookup[("table", table["node_id"])]
        if macro:
            pipe = pipes.get(table['node_id'])
            add('S', oid, {'node_kind': 'temp_pipeline' if pipe else 'physical',
                           'work_cost': pipe['cost'] if pipe else table.get('macro_cost',{'physical_table_count': 1})},
                {'method': 'atomic_macro_node_cost'})
            if pipe:
                add('S', oid, {'has_data_mutation_write': True}, {'method': 'pipeline_step_inventory'})
        facts = writes_by_table.get(table['table_name'].casefold(), [])
        if facts:
            add('S', oid, {'has_data_mutation_write': any(mutation for _, mutation in facts)},
                {'method': 'static_statement_write_roles'}, [uid for uid, _ in facts])
        add("S", oid, {"lifecycle": table["sql_facts"].get("table_lifecycle", "unknown")},
            {"method": "frozen_table_lifecycle"})
        add("D", oid, table["table_name"], {"method": "catalog_identifier", "field": "fully_qualified_name"})
        add('D', oid, {'short_identifier': table['table_name'].rsplit('.', 1)[-1]}, {'method': 'catalog_identifier'})
        meta = table["metadata"]
        # Avoid embedding provenance/status/paths from whole raw catalog mappings.
        for field in ("title", "business_definition"):
            value = meta.get(field)
            if isinstance(value, dict):
                value = value.get("text", "")
            add("D", oid, _text(value), {"method": "catalog_metadata", "field": field,
                                        "basis": meta.get("basis", "unknown")})
        for field in meta.get("fields", []):
            for key in ("field_id", "name", "comment", "description"):
                add("D", oid, _text(field.get(key)), {"method": "catalog_field", "field": key,
                                                     "field_id": field.get("field_id")})
        for uid in table["evidence_unit_ids"]:
            add("D", oid, sql_terms.get(uid, ""), {"method": "sql_body_proxy_no_path"}, [uid])
        paths = sorted({p for uid in table["evidence_unit_ids"]
                        for p in units[uid].get("rel_paths", [units[uid]["rel_path"]])})
        add("P", oid, "\n".join(paths), {"method": "evidence_path"}, table["evidence_unit_ids"])
    for family in case["families"]:
        oid = lookup[("family", family["family_id"])]
        metadata = family["metadata"]
        for field, relation in (("read_tables", "reads"), ("written_tables", "writes")):
            mapped = sorted({table_ids[t] for t in metadata[field] if t in table_ids})
            add("S", oid, {"relation": relation, "object_ids": mapped,
                            "unrepresented_table_count": len(set(metadata[field]) - table_ids.keys())},
                {"method": "frozen_family_membership"})
        for uid in family["evidence_unit_ids"]:
            add("D", oid, sql_terms.get(uid, ""), {"method": "sql_body_proxy_no_path"}, [uid])
        # Filenames are part of P; no filename-derived title is added to D or T.
        add("P", oid, "\n".join(metadata["files"]), {"method": "family_file_path"}, family["evidence_unit_ids"])
    for edge in case["sql_view"]["compressed_lineage_edges"]:
        source, target = table_ids.get(edge["from_table"]), table_ids.get(edge["to_table"])
        if source and target:
            add("S", source, {"relation": "lineage", "object_ids": [target],
                              "compressed_step_count": len(edge.get("via_compressed_tables", []))},
                {"method": "frozen_macro_lineage" if macro else "frozen_compressed_lineage"})
    for document in case["documents"]:
        oid = lookup[("document", document["document_id"])]
        add("T", oid, document.get("sheet_name"), {"method": "source_sheet_title"}, document["evidence_unit_ids"])
        for uid in document["evidence_unit_ids"]:
            add("T", oid, bodies[uid], {"method": "document_body", "text_sha256": units[uid]["text_sha256"]}, [uid])
            # The S+T arm still needs a content-derived bridge to opaque tables and
            # families. Exact mentions belong to T; they do not require injecting D/P.
            mentioned = sorted({target for match in mention_pattern.finditer(bodies[uid])
                                for target in mention_ids[match.group(0).casefold()]}) if mention_pattern else []
            if mentioned:
                add("T", oid, {"relation": "explicit_mention", "object_ids": mentioned},
                    {"method": "exact_table_or_script_mention", "ambiguous_names": "retain_all_matches"}, [uid])
        add("P", oid, "\n".join(document["rel_paths"]), {"method": "document_file_path"}, document["evidence_unit_ids"])
    result = {"schema_version": FEATURE_VERSION, "case_id": case["case_id"],
              "objects": objects, "rows": rows,
              "preprocessing": {"source_fingerprint": case["provenance"]["source_fingerprint"],
                                "fixed": ["parsing", "table_identity", "lifecycle", "path_derived_family_grouping"],
                                "path_policy": "P includes filenames; D SQL proxies use body only; T uses body/sheet title only"}}
    result["feature_set_id"] = "features_" + _identity(result, "feature_set_id")
    if schema_alignment is not None:
        from ..schema_alignment import align_features
        result = align_features(result, case, schema_alignment)
    return result


def validate_feature_set(features, case):
    if (features.get("schema_version") != FEATURE_VERSION or features.get("case_id") != case["case_id"]
            or features.get("feature_set_id") != "features_" + _identity(features, "feature_set_id")):
        raise ValueError("Feature set identity or case mismatch")


def prepare_features(case_root, output, *, schema_alignment=None):
    output = separate(output, case_root)
    if output.exists():
        raise FileExistsError(output)
    case = load_case(case_root)
    bodies = {u["unit_id"]: contained(case_root, u["text_path"]).read_text(encoding="utf-8")
              for u in case["evidence_units"]}
    features = build_feature_set(case, bodies, schema_alignment=schema_alignment)
    write_json(output, features)
    return features


def project_features(features, channels):
    """Only enabled values and opaque IDs enter algorithms or embedding calls."""
    if not isinstance(channels, list) or len(channels) != len(set(channels)) or set(channels) - set(CHANNELS):
        raise ValueError("Unknown or duplicate feature channels")
    channels = [c for c in CHANNELS if c in channels]
    if features.get("feature_set_id") != "features_" + _identity(features, "feature_set_id"):
        raise ValueError("Feature set identity mismatch")
    objects = [{k: o[k] for k in ("object_id", "kind", "is_target")} for o in features["objects"]]
    rows = [{k: deepcopy(r[k]) for k in ("feature_id", "channel", "object_id", "value")}
            for r in features["rows"] if r["channel"] in channels]
    grouped = defaultdict(list)
    for row in rows:
        if row["channel"] != "S" and isinstance(row["value"], str):
            grouped[(row["channel"], row["object_id"])].append(row["value"])
    profiles = [{"profile_id": f"{channel}:{oid}", "channel": channel, "object_id": oid,
                 "text": "\n".join(dict.fromkeys(values))}
                for (channel, oid), values in sorted(grouped.items())]
    result = {"case_id": features["case_id"], "feature_set_id": features["feature_set_id"],
              "channels": channels, "objects": objects, "rows": rows, "business_profiles": profiles,
              "target_node_ids": [o["object_id"] for o in objects if o["is_target"]]}
    result["projection_id"] = "projection_" + fingerprint(result)
    return result


def restore_result(result, features, channels=None):
    """Restore asset identities only after the strategy has returned its result."""
    mappings = {kind: {o["object_id"]: o["native_id"] for o in features["objects"] if o["kind"] == kind}
                for kind in ("table", "family", "document")}
    restored = deepcopy(result)
    table_objects = {o['object_id']: o for o in features['objects'] if o['kind'] == 'table'}
    selected = {r["feature_id"]: r for r in features["rows"] if channels is None or r["channel"] in channels}
    for records in (restored.get("clusters", []), restored.get("domain_candidates", []), restored.get("decisions", [])):
        for record in records:
            if 'document_scores' in record:
                record['document_scores'] = {mappings['document'][key]: value for key, value in record['document_scores'].items()}
            if "feature_ids" in record:
                references = record["feature_ids"]
                if not isinstance(references, list) or set(references) - selected.keys():
                    raise ValueError("Strategy referenced an unknown or disabled feature")
                record["evidence_unit_ids"] = sorted(set(record.get("evidence_unit_ids", []))
                                                     | {uid for fid in references for uid in selected[fid]["evidence_unit_ids"]})
            for key, kind in (("member_ids", "table"), ("node_ids", "table"),
                              ("strongest_pair", "table"),
                              ("family_ids", "family"), ("document_ids", "document")):
                if key in record:
                    try:
                        if kind == 'table' and key != 'strongest_pair':
                            field = 'target_native_ids' if key == 'member_ids' else 'native_ids'
                            record[key] = sorted({native for v in record[key]
                                                  for native in table_objects[v].get(field, [mappings[kind][v]])})
                        else:
                            record[key] = [mappings[kind][v] for v in record[key]]
                    except KeyError as exc:
                        raise ValueError("Strategy returned an unknown or wrong-kind opaque object") from exc
    for top_key, field in (("unassigned_node_ids", "target_native_ids"), ("shared_node_ids", "native_ids")):
        if top_key in restored:
            try:
                restored[top_key] = sorted({
                    native
                    for v in restored[top_key]
                    for native in table_objects[v].get(field, [mappings["table"][v]])
                })
            except KeyError as exc:
                raise ValueError("Strategy returned an unknown or wrong-kind opaque object") from exc
    return restored
