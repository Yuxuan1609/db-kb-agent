"""Manual shard pack CLI and deterministic local-to-global assembly."""
import argparse
from collections import defaultdict, deque
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator

from .clustering_lab.contracts import contained, read_json, separate, write_json
from .physical_lineage import _physical
from .pipeline_graph import trace_pipeline
from .processing_compiler import compile_semantic_patches
from .processing_contracts import canonical_hash, finalize_patch, make_patch_template, stable_id
from .probes import _normalize_family_key
from .shard_claims import claim_terms, review_by_issue
from .shard_delivery import EDGE_IDENTITY, VERSION, delivery_version, is_structural_record, return_schema
from .shard_reads import has_read_range, recorded_ranges
from .shard_task_pack import FrozenTasks, edge_identity, make_pack, pack_input, refresh_master_brief, serve_units
from .shard_work import publish_reply


def _unique(items):
    by_hash = {canonical_hash(item): item for item in items}
    return [by_hash[key] for key in sorted(by_hash)]


def _ref(unit, char_range=None):
    ref = {k: unit[k] for k in ("unit_id", "locator", "source_version_id")}
    if char_range is not None:
        ref["char_range"] = char_range
    return ref


def _resolve(value, evidence):
    if isinstance(value, dict):
        if "evidence" in value and not isinstance(value["evidence"], list):
            raise ValueError("Evidence must be a list of unit IDs")
        return {k: [evidence(uid) for uid in item] if k == "evidence" else _resolve(item, evidence)
                for k, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, evidence) for item in value]
    return value


def _boundary_groups(selected):
    """Pool reports about the same anchored question without losing witnesses or held assets."""
    groups = {}
    for sid, reply in sorted(selected.items()):
        for boundary in reply["boundaries"]:
            case = {k: v for k, v in boundary.items() if k not in {"evidence", "hold_assets"}}
            structured_anchor = bool(boundary.get("node_id") or boundary.get("original_name"))
            has_structured_action = any(
                boundary.get(k) for k in ("action", "producer_kind", "producer_name", "expected_upstream_id",
                                          "field_id", "local_id", "step_id", "scope", "affected_node_id")
            )
            key_case = {k: v for k, v in case.items() if k != "detail"} if (structured_anchor and has_structured_action) else case
            # Without a named table the document is the only anchor for the question.
            anchor = [] if structured_anchor else _unique(boundary["evidence"])
            key = canonical_hash([key_case, anchor])
            row = groups.setdefault(key, {"boundary": dict(case), "details": [], "shards": set(), "refs": [], "held": []})
            if boundary.get("detail") and boundary["detail"] not in row["details"]:
                row["details"].append(boundary["detail"])
            row["shards"].add(sid)
            row["refs"].extend(boundary["evidence"])
            row["held"].extend(boundary.get("hold_assets", []))
    by_shard = defaultdict(list)
    for _, row in sorted(groups.items()):
        boundary = row["boundary"]
        if row["details"]:
            boundary["detail"] = "\n".join(row["details"])
        boundary["evidence"] = _unique(row["refs"])
        if row["held"]:
            boundary["hold_assets"] = _unique(row["held"])
        shards = sorted(row["shards"])
        by_shard[shards[0]].append((shards, boundary))
    return by_shard


class Assembly:
    def __init__(self, pack):
        self.pack, manifest, bundle, _ = pack_input(pack)
        self.frozen = FrozenTasks(bundle)
        self.plan = self.frozen.plan
        self.delivery_version = delivery_version(self.plan)
        if self.plan["plan_id"] != manifest["plan_id"]:
            raise ValueError("Frozen plan changed while opening dispatch")
        self.active_tasks = set(manifest["tasks"])
        self.deferred = manifest.get("deferred_shard_ids", [])
        self.scope = manifest.get("scope", "all")
        self.assets = self.frozen.assets
        self.script_ids = {s["family_key"]: s["raw"]["text_id"] for s in self.frozen.index["script_texts"]}
        self.node_names = defaultdict(set)
        for nid, asset in self.assets.nodes.items():
            name = asset.raw.get("object", {}).get("fully_qualified_name")
            if name:
                self.node_names[_physical(name)].add(nid)
        self.producer_notes = defaultdict(list)
        for note in self.plan.get("business_annotations", []):
            if note["kind"] in {"external_producer", "manual_configuration"}:
                for name in note["tables"]:
                    for nid in self.node_names.get(_physical(name), ()):
                        self.producer_notes[nid].append(note)
        self.direct_writes = defaultdict(set)
        self.code_writes = defaultdict(list)
        for fact in self.frozen.index.get("code_ledger", []):
            if fact.get("physical_target") and fact.get("action") in {"initialization", "transformation", "unknown"}:
                for nid in self.node_names.get(_physical(fact["physical_target"]), ()):
                    self.code_writes[nid].append(fact)
        self.catalog_qualified_writes = defaultdict(set)
        self.sql_steps = {}
        for unit in self.frozen.units.values():
            for step in [*unit.get("sql_steps", []), *([unit["sql_step"]] if "sql_step" in unit else [])]:
                self.sql_steps[step["step_id"]] = {
                    "unit_id": step.get("evidence_unit_id", unit["unit_id"]),
                    "source_version_id": unit["source_version_id"],
                    "step": step,
                }
            for step in unit.get("sql_steps", []):
                if step["mutation"]:
                    name = _physical(step["physical_target"])
                    for nid in self.node_names.get(name, ()):
                        self.direct_writes[nid].add(step["evidence_unit_id"])
                    if name.count(".") == 2:
                        for nid in self.node_names.get(name.split(".", 1)[1], ()):
                            self.catalog_qualified_writes[nid].add(step["evidence_unit_id"])
        self.locators = {(u["source_version_id"], canonical_hash(u["locator"])): u for u in self.frozen.units.values()}
        self.children = defaultdict(set)
        for edge in self.assets.edges.values():
            if edge.raw["kind"] == "lineage":
                source, target = edge.raw["from_node_id"], edge.raw["to_node_id"]
                self.children[source].add(target)

    def validate(self, reply):
        errors = sorted(Draft202012Validator(return_schema(self.plan)).iter_errors(reply), key=lambda e: e.json_path)
        if errors:
            raise ValueError(f"{errors[0].json_path}: {errors[0].message}")
        sid = reply["shard_id"]
        if reply["plan_id"] != self.plan["plan_id"] or sid not in self.active_tasks:
            raise ValueError("Shard outside this dispatch scope or stale plan")
        task = self.frozen.tasks[sid]
        template = self.frozen.template(sid)
        served = {}
        def evidence(citation):
            if isinstance(citation, dict) and set(citation) != {"unit_id", "char_range"}:
                raise ValueError("Range citation requires only unit_id and char_range")
            uid = citation["unit_id"] if isinstance(citation, dict) else citation
            span = citation.get("char_range") if isinstance(citation, dict) else None
            if not isinstance(uid, str) or uid not in task["candidate_evidence_unit_ids"]:
                raise ValueError(f"Evidence outside shard {sid}: {uid}")
            if span is not None and (not isinstance(span, list) or len(span) != 2 or
                    not all(type(n) is int for n in span) or not 0 <= span[0] < span[1] <= self.frozen.units[uid]["char_count"]):
                raise ValueError(f"Invalid evidence character range: {uid}")
            key = (uid, tuple(span or ()))
            if key not in served:
                unit = self.frozen.units[uid]
                expected = {"unit_id": uid, "plan_id": self.plan["plan_id"], "text_sha256": unit["text_sha256"]}
                req_ranges = task.get("required_evidence_ranges", {}).get(uid)
                if not has_read_range(self.pack, sid, uid, span, expected, unit["char_count"], required_ranges=req_ranges):
                    label = "Evidence range" if span is not None else "Evidence"
                    spans = recorded_ranges(self.pack, sid, uid, expected, unit["char_count"])
                    hint = "Read the unit or the requested range in this shard."
                    if spans:
                        hint = (f"Recorded [start,end) ranges (first 5 of {len(spans)}): {spans[:5]}. "
                                "Cite the supporting read span as {unit_id,char_range} "
                                "(documents[]: set char_range alongside unit_id), or read the missing range.")
                    raise ValueError(f"{label} has not been served to this shard: {uid}; "
                                     f"requested {span if span is not None else [0, unit['char_count']]}. {hint}")
                served[key] = _ref(unit, span)
            return served[key]
        visible = set(task["owned_node_ids"] + task["readonly_node_ids"])
        for kind, key in (("nodes", "node_id"), ("edges", "edge_id"), ("texts", "text_id")):
            expected = {r[key]: r for r in template[kind]}
            ids = [r[key] for r in reply[kind]]
            if len(set(ids)) != len(ids) or set(ids) != expected.keys():
                raise ValueError(f"{sid} {kind} coverage mismatch: missing={sorted(expected.keys()-set(ids))}, "
                                 f"unexpected={sorted(set(ids)-expected.keys())} or duplicate ID")
            for row in reply[kind]:
                target = row[key]
                if kind == "edges" and any(row[k] != expected[target][k] for k in EDGE_IDENTITY):
                    raise ValueError(f"Edge identity differs from frozen graph: {target}")
                status = row["status"]
                if status == "readonly_unchecked" and (self.plan["ownership"][kind][target] == sid or row["evidence"]):
                    raise ValueError(f"Only unexamined readonly assets can be readonly_unchecked: {target}")
                if status == "disputed" and ((kind != "edges" and self.delivery_version != VERSION) or not row["evidence"]):
                    raise ValueError(f"A disputed frozen edge requires evidence: {target}")
                if status != "observed" and (row["semantic"] or (status != "readonly_unchecked" and not row["detail"].strip())):
                    raise ValueError(f"Non-observed receipt requires a reason and no semantic write: {target}")
                structural = (kind == "edges" and self.assets.edges[target].raw.get("lineage_level") == "pipeline_boundary")
                if structural and row["semantic"]:
                    raise ValueError(f"Pipeline boundary connections are structural: {target}")
                if status == "observed" and not row["evidence"] and not structural:
                    raise ValueError(f"Observed receipt requires read evidence: {target}")
                if row["semantic"] and self.plan["ownership"][kind][target] != sid:
                    raise ValueError(f"Semantic write to readonly {kind}/{target}")
                if "evidence" in row["semantic"]:
                    raise ValueError(f"{kind}/{target}/semantic.evidence: put top-level semantic evidence "
                                     "in this receipt's evidence list")
                if kind == "texts" and row["semantic"].keys() - {"body", "basis", "title"}:
                    raise ValueError("Text claims and links must go through document contributions")
        if self.delivery_version == VERSION:
            expected_details = template["pipeline_details"]
            if reply["pipeline_details"].keys() != expected_details.keys():
                raise ValueError("Pipeline ownership coverage mismatch")
            for nid, rows in reply["pipeline_details"].items():
                if rows.keys() != expected_details[nid].keys():
                    raise ValueError(f"Pipeline local record coverage mismatch: {nid}")
                for lid, row in rows.items():
                    record = self.assets.pipeline_subgraphs[nid]["records"][lid]
                    status = row["status"]
                    if status == "readonly_unchecked":
                        raise ValueError(f"Owned pipeline records cannot be readonly_unchecked: {nid}/{lid}")
                    if status != "observed" and (row["semantic"] or not row["detail"].strip()):
                        raise ValueError(f"Non-observed pipeline record needs a reason and no semantic write: {nid}/{lid}")
                    structural = is_structural_record(record) and not row["semantic"]
                    if (status == "disputed" or status == "observed" and not structural) and not row["evidence"]:
                        raise ValueError(f"Observed or disputed pipeline work requires read evidence: {nid}/{lid}")
                    if "evidence" in row["semantic"]:
                        raise ValueError(f"pipeline_details/{nid}/{lid}/semantic.evidence: put top-level "
                                         "pipeline semantic evidence in this receipt's evidence list")
                    if row["evidence"] and not any(evidence(citation)["source_version_id"] == record["source_version_id"]
                                                   for citation in row["evidence"]):
                        raise ValueError(f"Pipeline work evidence must include its own source version: {nid}/{lid}")
        for boundary in reply["boundaries"]:
            nid = boundary.get("node_id")
            affected_ids = ([boundary["affected_node_id"]] if "affected_node_id" in boundary else []) + list(
                boundary.get("affected_node_ids", [])
            )
            if (nid and nid not in visible) or ("expected_upstream_id" in boundary and
                                                boundary["expected_upstream_id"] not in self.assets.nodes) or any(
                                                aid not in self.assets.nodes for aid in affected_ids):
                raise ValueError("Boundary node outside shard scope")
            if "producer_kind" not in boundary and boundary.get("action") in {
                "external_platform", "manual_table_init", "manual_data_transport", "manual_runtime_param", "manual_configuration"
            }:
                boundary["producer_kind"] = boundary["action"]
            if "producer_kind" in boundary or "producer_name" in boundary:
                runtime = boundary.get("producer_kind") == "manual_runtime_param"
                if ((boundary["kind"] != "external_source" and not runtime) or not boundary.get("producer_kind") or
                        not boundary.get("producer_name") or not boundary["evidence"]):
                    raise ValueError("A named external producer requires its kind and read evidence")
                if runtime:
                    if not boundary.get("source_version_id"):
                        raise ValueError("Runtime parameters require a versioned pipeline or SQL step")
                    if nid in self.assets.pipeline_subgraphs and not boundary.get("local_id"):
                        raise ValueError("Runtime parameters require a versioned pipeline step")
                if boundary.get("producer_kind") in {"manual_table_init", "manual_data_transport", "manual_runtime_param"} and not boundary.get("action"):
                    raise ValueError("A manual operation requires an explicit action")
            if not nid and (not boundary["evidence"] or (boundary["kind"] != "uncertain" and not boundary.get("original_name"))):
                raise ValueError("Boundary needs a registered table or a document evidence anchor")
            record = None
            step_ref_id = boundary.get("local_id") or boundary.get("step_id")
            if step_ref_id is not None:
                graph = self.assets.pipeline_subgraphs.get(nid, {})
                record = graph.get("records", {}).get(step_ref_id)
                sql_step = self.sql_steps.get(step_ref_id)
                if record is not None:
                    if boundary.get("source_version_id") and boundary["source_version_id"] != record.get("source_version_id"):
                        raise ValueError("Unknown or mismatched versioned pipeline boundary record")
                    if boundary.get("producer_kind") == "manual_runtime_param" and record["kind"] != "step":
                        raise ValueError("Runtime parameter boundary requires a step")
                elif sql_step is not None and nid not in self.assets.pipeline_subgraphs:
                    if boundary.get("source_version_id") and boundary["source_version_id"] != sql_step["source_version_id"]:
                        raise ValueError("Unknown or mismatched versioned SQL step boundary record")
                else:
                    raise ValueError("Unknown or mismatched versioned pipeline boundary record")
            elif "source_version_id" in boundary and boundary["source_version_id"] not in self.assets.source_versions:
                raise ValueError("Unknown boundary source version")
            field_owner = record if record is not None else self.assets.nodes[nid].raw if nid else {}
            if "field_id" in boundary and boundary["field_id"] not in {
                    f["field_id"] for f in field_owner.get("fields", [])}:
                raise ValueError("Unknown boundary field")
            if boundary.get("original_name") and not boundary["evidence"]:
                raise ValueError("Unregistered object names require original document evidence")
            for held in boundary.get("hold_assets", []):
                kind = held["kind"]
                allowed = (visible if kind == "nodes" else {r["edge_id"] for r in template["edges"]}
                           if kind == "edges" else set(task["owned_text_ids"] + task["readonly_text_ids"]))
                if held["id"] not in allowed:
                    raise ValueError(f"Boundary hold outside shard scope: {held}")
        for index, doc in enumerate(reply["documents"]):
            evidence({"unit_id": doc["unit_id"], "char_range": doc["char_range"]} if "char_range" in doc else doc["unit_id"])
            self.validate_document(doc, index, task, template, visible)
        return _resolve(reply, evidence)

    def validate_document(self, doc, index, task, template, visible):
        path = f"$.documents[{index}]"
        claim_terms(doc)
        self.document_candidates(doc)
        if "subject" in doc and {**doc["subject"], "role": "describes"} not in doc["links"]:
            raise ValueError(f"{path}.subject: A claim subject must be a described table or field in scope")
        for i, link in enumerate(doc["links"]):
            typ, target = link["target_type"], link["target_id"]
            if typ == "field":
                node, _, field = target.partition("#field.") if "#field." in target else target.partition(".")
                fields = [f["field_id"] for f in self.assets.nodes[node].raw.get("fields", [])] if node in visible else []
                valid = field in fields
                hint = (f"Use a registered field_id of {node}, e.g. {fields[:5]}." if fields else
                        "Use an owned or readonly node with a registered field_id; inspect --skeleton NODE_ID.")
            elif typ == "node":
                valid, hint = target in visible, "Use an owned or readonly node_id."
            elif typ == "text":
                valid = target in task["owned_text_ids"] + task["readonly_text_ids"]
                hint = "Use an owned or readonly text_id."
            elif typ == "edge":
                valid = any(row["edge_id"] == target for row in template["edges"])
                hint = "Use an edge_id from this shard's return template."
            else:
                valid = any(row["transformation_id"] == target for row in template["edges"])
                hint = "Use a transformation_id from this shard's return template."
            if not valid:
                raise ValueError(f"{path}.links[{i}].target_id: Link target outside shard scope: {target}. {hint}")

    def document_candidates(self, doc):
        unit = self.frozen.units[doc["unit_id"]]
        name = doc["source_name"].replace("\\", "/")
        paths = []
        for p in unit["rel_paths"]:
            aliases = {p, PurePosixPath(p).name}
            if unit["kind"] == "document":
                aliases.add(self.frozen.documents[p]["versions"][unit["source_version_id"]])
            if name in aliases:
                paths.append(p)
        if not paths:
            raise ValueError(f"Document name does not match the cited original: {name}")
        if unit["kind"] == "document":
            return sorted({self.frozen.documents[p]["text_id"] for p in paths})
        if len(unit["text_ids"]) <= 1:
            return sorted(unit["text_ids"])
        mapped = {self.script_ids.get(_normalize_family_key(PurePosixPath(p))) for p in paths}
        if None in mapped or not mapped <= set(unit["text_ids"]):
            return sorted(unit["text_ids"])
        return sorted(mapped)

    def locations(self, node_ids, refs):
        tables = []
        for nid in sorted(set(node_ids)):
            obj = self.assets.nodes[nid].raw.get("object", {})
            if obj.get("type") == "temp_pipeline":
                for name in self.assets.pipeline_subgraphs[nid].get("members", []):
                    tables.append({"node_id": nid, "table_name": name, "catalog_path": obj["subgraph_ref"]})
                continue
            name = obj.get("fully_qualified_name") or obj.get("name")
            if name:
                tables.append({"node_id": nid, "table_name": name, "catalog_path": "graph/nodes.yaml"})
        files = []
        for ref in refs:
            unit = self.frozen.units.get(ref.get("unit_id")) or self.locators.get(
                (ref.get("source_version_id"), canonical_hash(ref.get("locator"))))
            if not unit:
                continue
            for path in unit["rel_paths"]:
                files.append({"original_filename": PurePosixPath(path).name, "original_path": path,
                              "detail": unit["title"], **_ref(unit, ref.get("char_range"))})
        if not tables and not files:
            raise ValueError("Cannot escalate: a registered original filename or table name is required")
        return {"tables": tables, "files": _unique(files)}

    def pipeline_refs(self, nid, lid):
        graph = self.assets.pipeline_subgraphs[nid]
        refs = list(graph["records"][lid].get("evidence", []))
        refs.extend(ref for relation in graph["relations"]
                    if lid in {relation["from_local_id"], relation["to_local_id"]}
                    for ref in relation.get("evidence", []))
        refs.extend(ref for boundary in graph["boundaries"] if boundary["local_id"] == lid
                    for ref in boundary.get("evidence", []))
        return _unique(refs)

    def precise_pipeline_parents(self, selected, source_version_id=None):
        """Macro reachability is not proof of a specific input/output dependency."""
        parents = defaultdict(set)
        disputed_nodes = {row["node_id"] for reply in selected.values() for row in reply["nodes"]
                          if row["status"] == "disputed"}
        for nid, graph in self.assets.pipeline_subgraphs.items():
            if nid in disputed_nodes:
                continue
            owner = self.plan["ownership"]["nodes"][nid]
            reply = selected.get(owner, {})
            rows = reply.get("pipeline_details", {}).get(nid, {})
            reviewed = {lid for lid, row in rows.items() if row["status"] == "observed"}
            if not reviewed:
                continue
            inputs = {row["external_node_id"] for row in graph["boundaries"] if row["direction"] == "input"}
            outputs = {row["external_node_id"] for row in graph["boundaries"] if row["direction"] == "output"}
            for source in sorted(inputs):
                for target in sorted(outputs):
                    result = trace_pipeline(graph, source, target, source_version_id=source_version_id)
                    steps = {lid for relation in result["path"]
                             for lid in (relation["from_local_id"], relation["to_local_id"])
                             if graph["records"][lid]["kind"] == "step"}
                    if result["status"] == "found" and steps and steps <= reviewed:
                        parents[target].add(source)
        return parents

    def proven_parents(self, selected, edge_ids, source_version_id=None):
        parents = self.precise_pipeline_parents(selected, source_version_id)
        for eid in edge_ids:
            edge = self.assets.edges[eid].raw
            if edge["kind"] != "lineage" or edge.get("lineage_level") == "pipeline_boundary":
                continue
            if source_version_id and not any(ref["source_version_id"] == source_version_id
                                             for ref in edge.get("evidence", [])):
                continue
            parents[edge["to_node_id"]].add(edge["from_node_id"])
        return parents

    def reachable(self, nid, adjacency):
        visited, pending = {}, deque([(nid, None)])
        while pending:
            node, via = pending.popleft()
            if node not in visited:
                visited[node] = via
                pending.extend((other, node) for other in sorted(adjacency[node]) if other not in visited)
        return visited

    def assemble(self, replies, *, partial=False, review=None):
        decisions = review_by_issue(review, self.plan["plan_id"])
        resolved = []
        selected = {}
        for reply in replies:
            sid = reply["shard_id"]
            checked = self.validate(reply)
            if sid in selected and selected[sid] != checked:
                raise ValueError(f"Select one explicit revision for shard {sid}")
            selected[sid] = checked
        if not selected:
            raise ValueError("No shard returns selected")
        missing = sorted(self.active_tasks - selected.keys())
        if missing and not partial:
            raise ValueError(f"Missing shard returns: {missing}")
        observed = {kind: {row[key] for reply in selected.values() for row in reply[kind]
                           if row["status"] == "observed"}
                    for kind, key in (("nodes", "node_id"), ("edges", "edge_id"), ("texts", "text_id"))}
        disputed = defaultdict(list)
        for sid, reply in sorted(selected.items()):
            for row in reply["edges"]:
                if row["status"] == "disputed":
                    disputed[row["edge_id"]].append((sid, row))
        explained_parents = self.proven_parents(selected, observed["edges"] - disputed.keys())
        empty_owner_edges = {row["edge_id"] for sid, reply in selected.items() for row in reply["edges"]
                             if self.plan["ownership"]["edges"][row["edge_id"]] == sid
                             and self.assets.edges[row["edge_id"]].raw.get("lineage_level") != "pipeline_boundary"
                             and row["status"] == "observed" and not row["semantic"]}
        patches = {}
        issues, graph, groups, dispositions = [], {"nodes": {}, "edges": {}, "texts": {}}, defaultdict(list), []
        boundaries = []
        pipeline_observations, incomplete_work, work_counts = {}, [], defaultdict(int)
        holds = defaultdict(set)
        local_holds = defaultdict(set)
        def patch(sid):
            if sid not in patches:
                patches[sid] = make_patch_template(self.plan, sid)
            return patches[sid]
        def issue(code, sid, owner, target, detail, nodes, refs, **extra):
            locations = self.locations(nodes, refs)
            item = {"code": code, "shard_id": sid, "owner": owner, "target": target, "detail": detail,
                    "locations": locations, **extra}
            item["issue_id"] = stable_id("issue", item)
            issues.append(item)
            return item["issue_id"]
        def resolve(issue_id, allowed):
            decision = decisions.pop(issue_id, None)
            if decision:
                if decision["action"] not in allowed:
                    raise ValueError(f"Invalid review action for {issue_id}")
                # Called immediately after creating the issue. Retain its original evidence.
                resolved.append({"issue": issues.pop(), "decision": decision})
            return decision
        grouped_boundaries = _boundary_groups(selected)
        for eid, objections in sorted(disputed.items()):
            owner = self.plan["ownership"]["edges"][eid]
            refs = _unique([ref for _, row in objections for ref in row["evidence"]])
            pending = issue("disputed_edge", sorted(sid for sid, _ in objections), owner, eid,
                            "\n".join(sorted({row["detail"] for _, row in objections})),
                            sorted(self.assets.edges[eid].endpoints), refs)
            holds["edges", eid].add(pending)
        for sid, reply in sorted(selected.items()):
            current = patch(sid)
            for kind, key in (("nodes", "node_id"), ("edges", "edge_id"), ("texts", "text_id")):
                for row in sorted(reply[kind], key=lambda r: r[key]):
                    target = row[key]
                    owner = self.plan["ownership"][kind][target]
                    identity = edge_identity(self.assets.edges[target]) if kind == "edges" else {}
                    entry = graph[kind].setdefault(target, {**identity, "owner": owner, "observations": []})
                    entry["observations"].append({"shard_id": sid, "status": row["status"],
                                                  "detail": row["detail"], "evidence": row["evidence"]})
                    if row["status"] == "insufficient" and owner == sid:
                        nodes = ([target] if kind == "nodes" else sorted(self.assets.edges[target].endpoints)
                                 if kind == "edges" else [])
                        refs = row["evidence"]
                        if kind == "texts" and not refs:
                            refs = self.assets.texts[target].raw.get("evidence", [])
                        issue("insufficient_evidence", sid, owner, target, row["detail"], nodes, refs,
                              observed_elsewhere=target in observed[kind])
                    if row["status"] == "disputed" and kind != "edges":
                        refs = row["evidence"]
                        nodes = [target] if kind == "nodes" else []
                        pending = issue("disputed_asset", sid, owner, target, row["detail"], nodes, refs)
                        holds[kind, target].add(pending)
                    if row["semantic"]:
                        semantic = {**row["semantic"], "evidence": row["evidence"]}
                        if kind == "texts":
                            current["texts_draft"].append({"text_id": target, **semantic})
                        else:
                            current[kind + "_semantic"][target] = semantic
            for nid, rows in sorted(reply.get("pipeline_details", {}).items()):
                local_graph = self.assets.pipeline_subgraphs[nid]
                pipeline_observations[nid] = {"owner": sid, "records": {}}
                for lid, row in sorted(rows.items()):
                    record = local_graph["records"][lid]
                    pipeline_observations[nid]["records"][lid] = row
                    refs = row["evidence"] or self.pipeline_refs(nid, lid)
                    structural = is_structural_record(record) and not row["semantic"]
                    work_counts["structural_records" if structural else "local_semantic_items"] += 1
                    if row["status"] in {"insufficient", "disputed"}:
                        pending = issue("disputed_pipeline_record" if row["status"] == "disputed" else "insufficient_pipeline_evidence",
                              sid, sid, f"{nid}/{lid}", row["detail"], [nid], refs,
                              pipeline_node_id=nid, local_id=lid, source_version_id=record["source_version_id"])
                        if row["status"] == "disputed":
                            local_holds[nid, lid].add(pending)
                    if row["status"] == "observed" and not structural:
                        meaningful = {k: v for k, v in row["semantic"].items() if k not in {"basis", "evidence"} and v}
                        existing = {k: v for k, v in record.get("semantic", {}).items()
                                    if k not in {"basis", "evidence", "verification"} and v}
                        if not meaningful and not existing:
                            incomplete_work.append({"pipeline_node_id": nid, "local_id": lid, "owner": sid})
                            issue("missing_pipeline_semantic", sid, sid, f"{nid}/{lid}",
                                  "Observed step has no explanation and no existing semantic value to confirm",
                                  [nid], refs, pipeline_node_id=nid, local_id=lid,
                                  source_version_id=record["source_version_id"])
                        work_counts["new_local_semantics" if meaningful else "confirmed_local_semantics" if existing else "missing_local_semantics"] += 1
                    if row["semantic"]:
                        current["pipeline_details"].setdefault(nid, {})[lid] = {
                            **row["semantic"], "evidence": row["evidence"]}
            for reporters, boundary in grouped_boundaries[sid]:
                nid = boundary.get("node_id")
                receipt = {"shard_id": sid, "reporting_shards": reporters, **boundary}
                boundaries.append(receipt)
                if boundary.get("producer_kind") == "manual_runtime_param":
                    receipt["status"] = "manual_runtime_param"
                    continue
                expected = boundary.get("expected_upstream_id")
                scoped_parents = (self.proven_parents(selected, observed["edges"] - disputed.keys(), boundary["source_version_id"])
                                  if boundary.get("source_version_id") else explained_parents)
                code = "uncertain_boundary"
                registered = set()
                if boundary["kind"] == "external_source":
                    # Legacy replies name upstreams in prose. Only exact qualified identifiers
                    # anchor an owner lookup. Never infer a lineage edge from a mention.
                    for name in re.findall(r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)+", boundary["detail"], re.ASCII):
                        registered.update(self.node_names.get(name.casefold(), ()))
                    registered.discard(nid)
                    if expected:
                        registered.add(expected)
                    if registered:
                        code = "registered_upstream"
                    else:
                        code = "unconfirmed_external_source"
                if boundary["kind"] == "internal_input":
                    upstream = self.reachable(nid, scoped_parents)
                    direct = scoped_parents[nid] - {nid}
                    if expected and expected != nid and expected in upstream:
                        receipt["status"] = "explained"
                        continue
                    code = "missing_producer"
                    if not expected and direct:
                        code = "ambiguous_producer" if len(direct) > 1 else "unconfirmed_producer"
                witnesses = list(boundary["evidence"])
                if boundary["kind"] in {"internal_input", "external_source"} and not expected and not registered:
                    notes = self.producer_notes.get(nid, [])
                    if notes:
                        receipt["business_annotations"] = _unique(notes)
                    kinds = {"external_platform" if n["kind"] == "external_producer" else
                             "manual_table_init" if self.delivery_version == VERSION else "manual_configuration"
                             for n in notes}
                    if boundary.get("producer_kind"):
                        kinds.add(boundary["producer_kind"])
                    if kinds or boundary["kind"] == "external_source":
                        writes = sorted(self.direct_writes.get(nid, ()))
                        qualified = sorted(self.catalog_qualified_writes.get(nid, ()))
                        facts = self.code_writes[nid]
                        if boundary.get("source_version_id"):
                            version = boundary["source_version_id"]
                            writes = [uid for uid in writes if self.frozen.units[uid]["source_version_id"] == version]
                            qualified = [uid for uid in qualified if self.frozen.units[uid]["source_version_id"] == version]
                            facts = [fact for fact in facts if fact["source_version_id"] == version]
                        initialization = (kinds == {"manual_table_init"} and bool(facts) and
                            all(fact["action"] == "initialization" and fact["parse_status"] == "complete"
                                for fact in facts) and set(writes) <= {fact["unit_id"] for fact in facts})
                        transport = (kinds == {"manual_data_transport"} and not qualified)
                        if len(kinds) > 1 or (not transport and (writes and not initialization or qualified or scoped_parents.get(nid))):
                            code = "producer_evidence_conflict"
                            receipt["direct_write_units"] = writes
                            if qualified:
                                receipt["possible_catalog_qualified_write_units"] = qualified
                            witnesses.extend(_ref(self.frozen.units[u]) for u in sorted(set(writes + qualified)))
                        elif kinds:
                            receipt["status"] = kinds.pop()
                            continue
                affected = self.reachable(nid, self.children) if nid else {}
                for extra_nid in ([boundary["affected_node_id"]] if "affected_node_id" in boundary else []) + list(
                    boundary.get("affected_node_ids", [])
                ):
                    affected.setdefault(extra_nid, nid)
                receipt["status"] = "pending"
                receipt["issue_id"] = issue(code,
                      sid if len(reporters) == 1 else reporters, self.plan["ownership"]["nodes"].get(nid, sid),
                      nid or boundary.get("original_name"), boundary["detail"],
                      [n for n in (nid, expected, *registered, *affected) if n], _unique(witnesses), field_id=boundary.get("field_id"),
                      producer_annotations=receipt.get("business_annotations", []),
                      local_id=boundary.get("local_id"), step_id=boundary.get("step_id"),
                      source_version_id=boundary.get("source_version_id"),
                      original_name=boundary.get("original_name"), action=boundary.get("action"),
                      scope=boundary.get("scope"), affected_node_id=boundary.get("affected_node_id"),
                      impact_granularity="macro",
                      registered_upstream_owners={n: self.plan["ownership"]["nodes"][n] for n in sorted(registered)},
                      expected_upstream_id=expected, observed_upstreams=sorted(scoped_parents.get(nid, [])),
                      downstream_predecessors=affected)
                allowed = {"retain_ambiguity"}
                if (nid and not registered and not expected and not self.direct_writes.get(nid)
                        and not self.catalog_qualified_writes.get(nid)
                        and code in {"unconfirmed_external_source", "missing_producer"}):
                    allowed.update(("confirm_external", "confirm_manual_configuration"))
                decision = resolve(receipt["issue_id"], allowed)
                if decision:
                    receipt["status"] = decision["action"]
                    if decision["action"] != "retain_ambiguity":
                        continue
                for held in boundary.get("hold_assets", []):
                    holds[held["kind"], held["id"]].add(receipt["issue_id"])
            for doc in reply["documents"]:
                unit = self.frozen.units[doc["unit_id"]]
                candidates = self.document_candidates(doc)
                key = stable_id("contribution", [sid, doc])
                if len(candidates) != 1:
                    pending = issue("ambiguous_document", sid, sid, doc["source_name"],
                                    "Original occurrence resolves to multiple assets", [], [_ref(unit, doc.get("char_range"))],
                                    candidates=candidates, candidate_owners={tid: self.plan["ownership"]["texts"][tid] for tid in candidates})
                    dispositions.append({"id": key, "issue_id": pending})
                    continue
                tid = candidates[0]
                scope, question, _ = claim_terms(doc)
                subject = doc.get("subject", {})
                subject_id = subject.get("target_id", "")
                if subject.get("target_type") == "field":
                    subject_id = subject_id.replace("#field.", ".")
                groups[tid, unit["source_version_id"], scope, question, subject_id].append((sid, key, doc))
        for (tid, source, scope, claim_key, subject_id), contributions in sorted(groups.items()):
            owner = self.plan["ownership"]["texts"][tid]
            docs = [doc for _, _, doc in contributions]
            refs = _unique([_ref(self.frozen.units[doc["unit_id"]], doc.get("char_range")) for doc in docs])
            identity = [tid, source, scope, claim_key]
            if subject_id:
                identity.append(subject_id)
            cid = stable_id("claim", identity)
            if owner not in self.active_tasks:
                dispositions.extend({"id": key, "text_id": tid, "deferred_owner": owner, "shard_id": sid,
                                     "document": doc} for sid, key, doc in contributions)
                continue
            if ("texts", tid) in holds:
                dispositions.extend({"id": key, "held_by": sorted(holds["texts", tid])} for _, key, _ in contributions)
                continue
            if len({claim_terms(doc)[2] for doc in docs}) != 1:
                pending = issue("claim_conflict", sorted({sid for sid, _, _ in contributions}), owner,
                                tid, claim_key, [], refs, alternatives=_unique([
                                    {"id": key, "shard_id": sid, "document": doc} for sid, key, doc in contributions]))
                decision = resolve(pending, {"retain_ambiguity", "select_contribution"})
                if not decision or decision["action"] == "retain_ambiguity":
                    dispositions.extend({"id": key, "issue_id": pending} for _, key, _ in contributions)
                    continue
                winner = decision["contribution_id"]
                if winner not in {key for _, key, _ in contributions}:
                    raise ValueError("Reviewed contribution does not belong to the conflict")
                dispositions.extend({"id": key, "superseded_by_decision": pending} for _, key, _ in contributions if key != winner)
                contributions = [row for row in contributions if row[1] == winner]
                docs = [contributions[0][2]]
                refs = [_ref(self.frozen.units[docs[0]["unit_id"]], docs[0].get("char_range"))]
            drafts = patch(owner)["texts_draft"]
            draft = next((row for row in drafts if row["text_id"] == tid), None)
            if draft is None:
                draft = {"text_id": tid}
                drafts.append(draft)
            statement = min(doc["statement"] for doc in docs)
            claim = {"claim_id": cid, "statement": statement, "basis": docs[0]["basis"], "evidence": refs}
            if scope or subject_id:
                claim["note"] = " / ".join(s for s in (scope, subject_id) if s)
            draft.setdefault("claims", []).append(claim)
            draft["evidence"] = _unique(draft.get("evidence", []) + refs)
            links = [link for doc in docs for link in doc["links"]]
            if links:
                draft["links"] = _unique(draft.get("links", self.assets.texts[tid].raw.get("links", [])) + links)
            dispositions.extend({"id": key, "text_id": tid, "claim_id": cid} for _, key, _ in contributions)
        completions = []
        if self.delivery_version == VERSION:
            from .processing_completion import complete_patches

            completed, completions = complete_patches(self.plan, self.assets, self.frozen.index, list(patches.values()))
            patches = {item["shard_id"]: item for item in completed}
        for kind, target in holds:
            owner_patch = patches.get(self.plan["ownership"][kind][target])
            if owner_patch is not None:
                if kind == "texts":
                    owner_patch["texts_draft"] = [row for row in owner_patch["texts_draft"] if row["text_id"] != target]
                else:
                    owner_patch[kind + "_semantic"].pop(target, None)
                    if kind == "nodes":
                        owner_patch.get("pipeline_details", {}).pop(target, None)
        for nid, lid in local_holds:
            owner_patch = patches.get(self.plan["ownership"]["nodes"][nid], {})
            owner_patch.get("pipeline_details", {}).get(nid, {}).pop(lid, None)
        for item in completions:
            kind = {"field_mapping": "edges", "local_mapping": "nodes"}.get(item["kind"], "texts")
            pending = holds.get((kind, item["asset_id"]), set()) | local_holds.get(
                (item["asset_id"], item.get("local_id")), set())
            if pending:
                item.update(status="held", held_by=sorted(pending))
        if decisions:
            raise ValueError(f"Review refers to stale or unsupported issues: {sorted(decisions)}")
        return {"plan_id": self.plan["plan_id"], "dispatch_scope": self.scope, "deferred_shards": self.deferred,
                "missing_shards": missing,
                "selected": {sid: canonical_hash(selected[sid]) for sid in sorted(selected)},
                "graph": graph, "observed_owner_edges_without_semantics": sorted(empty_owner_edges),
                "pipeline_observations": pipeline_observations,
                "pipeline_work": {"counts": dict(work_counts), "missing_semantic_items": incomplete_work,
                                  "structural_edge_ids": sorted(eid for eid in graph["edges"]
                                      if self.assets.edges[eid].raw.get("lineage_level") == "pipeline_boundary")},
                "deterministic_completions": completions,
                "boundaries": _unique(boundaries), "exceptions": _unique(issues),
                "contributions": _unique(dispositions), "reviewed": _unique(resolved),
                "patches": [finalize_patch(patches[sid]) for sid in sorted(patches)]}


def _read_reply(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _check_reply(run, reply):
    report = run.assemble([reply], partial=True)
    compile_semantic_patches(
        run.frozen.bundle,
        report["patches"],
        preview=True,
        fast_check=True,
        preloaded=(run.plan, run.frozen.catalog, run.assets),
    )
    return {"status": "accepted", "selected": list(report["selected"]), "exceptions": len(report["exceptions"]),
            "pending": [{k: item[k] for k in ("issue_id", "code", "target", "owner", "detail", "locations",
                                              "pipeline_node_id", "local_id", "step_id", "source_version_id",
                                              "field_id", "original_name", "scope", "affected_node_id")
                         if k in item and (item[k] is not None or k == "target")}
                        for item in report["exceptions"]]}


def submit_work(work, *, replaces=None):
    work = Path(work).resolve()
    if work.name != "work" or work.parent.parent.name != "tasks":
        raise ValueError("Submit from the assigned tasks/<shard_id>/work directory")
    sid = work.parent.name
    pack, manifest, _, _ = pack_input(work.parents[2])
    if manifest.get("worker_layout") != 1 or sid not in manifest["tasks"]:
        raise ValueError(f"Unknown shard workspace: {work}")
    reply = _read_reply(contained(work, "return.json"))
    if not isinstance(reply, dict) or (reply.get("shard_id"), reply.get("plan_id")) != (sid, manifest["plan_id"]):
        raise ValueError("Draft identity does not match its assigned workspace")
    review = contained(work, "review.json")
    if review.is_file():
        validate_classification_review(_read_reply(review), plan_id=manifest["plan_id"], shard_id=sid,
                                       active_shards=manifest["tasks"],
                                       deferred_shards=manifest.get("deferred_shard_ids", ()))
    result = _check_reply(Assembly(pack), reply)
    result["revision"] = publish_reply(pack, sid, reply, replaces)
    return result


def validate_classification_review(review, *, plan_id, shard_id, active_shards, deferred_shards=()):
    """Use the same optional-review contract locally, at submit and at host inspection."""
    if not isinstance(review, dict):
        raise ValueError("review.json must be an object")
    for key, expected in (("plan_id", plan_id), ("shard_id", shard_id)):
        if review.get(key) != expected:
            raise ValueError(f"review.{key} must match the assigned {key}: {expected}")
    verdicts = ("合理", "需拆分", "需合并", "需移动资产", "待判断")
    if review.get("verdict") not in verdicts:
        raise ValueError(f"review.verdict must be one of: {', '.join(verdicts)}")
    if not isinstance(review.get("reason"), str) or not review["reason"].strip():
        raise ValueError("review.reason must be a nonempty string")
    related = review.get("related_shards")
    if not isinstance(related, list):
        raise ValueError("review.related_shards must be a list of full dispatched shard IDs; use [] if none")
    for index, sid in enumerate(related):
        if not isinstance(sid, str) or sid not in active_shards:
            detail = "deferred shard" if isinstance(sid, str) and sid in deferred_shards else "unknown or truncated shard ID"
            raise ValueError(f"review.related_shards[{index}]: {sid!r} is a {detail}; use exact full IDs "
                             "from manifest.json.tasks. Describe deferred/undispatched references in reason or note.md.")


def pack_status(pack, *, validate=False):
    pack, manifest, _, _ = pack_input(pack)
    run = Assembly(pack) if validate else None
    tasks, categories = {}, {}
    for sid, task in manifest["tasks"].items():
        category = task["classification"]["category"]
        counts = categories.setdefault(category, {"total": 0, "missing": 0, "received": 0,
                                                   "validated": 0, "invalid": 0, "reviewed": 0, "notes": 0})
        counts["total"] += 1
        path = contained(pack, f"returns/{sid}.json")
        row = {"category": category, "status": "missing"}
        if path.is_file():
            try:
                reply = _read_reply(path)
                if not isinstance(reply, dict) or (reply.get("plan_id"), reply.get("shard_id")) != (manifest["plan_id"], sid):
                    raise ValueError("Return identity does not match its dispatch slot")
                if run:
                    run.assemble([reply], partial=True)
                row["status"] = "validated" if run else "received"
                if manifest.get("worker_layout") == 1:
                    row["revision"] = canonical_hash(reply)
            except (ValueError, KeyError, OSError) as exc:
                row.update(status="invalid", error=str(exc))
        counts[row["status"]] += 1
        work = contained(pack, f"tasks/{sid}/work")
        review_path = contained(pack, f"reviews/{sid}.json")
        if manifest.get("worker_layout") == 1 and contained(work, "review.json").is_file():
            review_path = contained(work, "review.json")
        if review_path.is_file():
            try:
                review = _read_reply(review_path)
                validate_classification_review(review, plan_id=manifest["plan_id"], shard_id=sid,
                                               active_shards=manifest["tasks"],
                                               deferred_shards=manifest.get("deferred_shard_ids", ()))
                row["review"] = review
                counts["reviewed"] += 1
            except (ValueError, OSError) as exc:
                row["review_error"] = str(exc)
        note = contained(pack, f"notes/{sid}.md")
        if manifest.get("worker_layout") == 1 and contained(work, "note.md").is_file():
            note = contained(work, "note.md")
        if note.is_file():
            row["iteration_note"] = note.relative_to(pack).as_posix()
            counts["notes"] += 1
        tasks[sid] = row
    unexpected = sorted(p.name for p in (pack / "returns").glob("*.json") if p.stem not in tasks)
    return {"plan_id": manifest["plan_id"], "dispatch_scope": manifest.get("scope", "all"),
            "deferred_shards": manifest.get("deferred_shard_ids", []), "expected_shards": len(tasks), "categories": categories,
            "tasks": tasks, "unexpected_returns": unexpected}


def run_assembly(pack, files, output, *, preview=False, review=None):
    run = Assembly(pack)
    output = separate(output, run.pack, run.frozen.bundle)
    if output.exists():
        raise ValueError(f"Choose a fresh assembly output: {output}")
    report = run.assemble([_read_reply(file) for file in files], partial=preview, review=review)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".a-", dir=output.parent) as tmp:
        stage = Path(tmp) / "o"
        stage.mkdir()
        compiled = compile_semantic_patches(run.frozen.bundle, report["patches"], stage / "catalog", preview=preview,
            view_context={"dispatch_scope": report["dispatch_scope"], "active_shards": sorted(run.active_tasks),
                          "deferred_shards": report["deferred_shards"], "missing_shards": report["missing_shards"],
                          "exceptions": report["exceptions"], "reviewed": report["reviewed"]})
        for conflict in compiled["conflicts"]:
            refs = _unique(conflict["proposed_evidence"] + conflict["existing_evidence"])
            target = conflict["target"]
            nodes = [nid for nid in run.assets.nodes if target == f"node:{nid}" or target.startswith(f"field:{nid}.")]
            owner = run.plan["ownership"]["nodes"].get(nodes[0]) if nodes else None
            if target.startswith("edge:"):
                eid = target.split(":", 1)[1].split("/", 1)[0]
                nodes = sorted(run.assets.edges[eid].endpoints)
                owner = run.plan["ownership"]["edges"][eid]
            elif target.startswith("text:"):
                tid = target.split(":", 1)[1].split("/", 1)[0]
                owner = run.plan["ownership"]["texts"][tid]
            elif target.startswith("pipeline:"):
                nid = target.split(":", 1)[1].split("/", 1)[0]
                nodes = [nid]
                owner = run.plan["ownership"]["nodes"][nid]
            locations = run.locations(nodes, refs)
            report["exceptions"].append({"code": "verified_conflict", "issue_id": stable_id("issue", conflict),
                                         "owner": owner, "locations": locations, **conflict})
        write_json(stage / "assembly.json", report)
        write_json(stage / "m3.json", compiled)
        stage.rename(output)
    return {"output": str(output), "status": compiled["status"], "view_status": compiled["view_status"],
            "exceptions": len(report["exceptions"]),
            "dispatch_scope": report["dispatch_scope"], "deferred_shards": report["deferred_shards"],
            "missing_shards": report["missing_shards"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("pack")
    build.add_argument("bundle", type=Path)
    build.add_argument("output", type=Path)
    build.add_argument("--scope", choices=("all", "core", "deferred"), default="all",
                       help="Select all tasks, core cluster owners, or only deferred non-core tasks")
    read = commands.add_parser("read")
    read.add_argument("pack", type=Path)
    read.add_argument("shard")
    read.add_argument("units", nargs="+")
    read.add_argument("--page", type=int, help="Serve one 12,000-character page per unit, starting at 1")
    check = commands.add_parser("check")
    check.add_argument("pack", type=Path)
    check.add_argument("reply", type=Path)
    submit = commands.add_parser("submit", help="Check and publish the draft from its assigned shard workspace")
    submit.add_argument("work", type=Path)
    submit.add_argument("--replaces", help="Current accepted revision required to replace an earlier return")
    status = commands.add_parser("status", help="Inventory every shard, classification review and optional iteration note")
    status.add_argument("pack", type=Path)
    status.add_argument("--validate", action="store_true", help="Check local contracts and receipts, without compiling")
    brief = commands.add_parser("brief", help="Generate or refresh MASTER_TASK.md and dispatch_prompts.json in place")
    brief.add_argument("pack", type=Path)
    brief.add_argument("--batch-size", type=int, default=4, help="Recommended parallel subagent batch size")
    brief.add_argument("--shards", nargs="*", help="Optional subset of shard IDs to include in the master brief")
    assemble = commands.add_parser("assemble")
    assemble.add_argument("pack", type=Path)
    assemble.add_argument("output", type=Path)
    assemble.add_argument("replies", nargs="*", type=Path)
    assemble.add_argument("--preview", action="store_true", help="Allow partial responses, run M3 without publishing")
    assemble.add_argument("--review", type=Path, help="Apply decisions bound to this plan and its pending issue IDs")
    args = parser.parse_args()
    try:
        if args.command == "pack":
            result = make_pack(args.bundle, args.output, scope=args.scope)
        elif args.command == "read":
            result = serve_units(args.pack, args.shard, args.units, page=args.page)
        elif args.command == "status":
            result = pack_status(args.pack, validate=args.validate)
        elif args.command == "brief":
            result = refresh_master_brief(args.pack, batch_size=args.batch_size, selected_shards=args.shards)
        elif args.command == "check":
            result = _check_reply(Assembly(args.pack), _read_reply(args.reply))
        elif args.command == "submit":
            result = submit_work(args.work, replaces=args.replaces)
        else:
            files = args.replies or sorted((args.pack / "returns").glob("*.json"))
            result = run_assembly(args.pack, files, args.output, preview=args.preview,
                                  review=_read_reply(args.review) if args.review else None)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
