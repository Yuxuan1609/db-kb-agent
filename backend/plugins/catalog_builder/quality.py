"""Deterministic comparison between captured input and the candidate about to be published."""
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import asset_content_fingerprint
from plugins.db_kb.clustering_lab.contracts import read_json
from plugins.db_kb.logical_assets import identity_aliases
from plugins.db_kb.processing_contracts import canonical_hash, catalog_fingerprint
from plugins.db_kb.processing_evidence import INDEX_PATH


def material_report(inventory):
    gaps = []
    for path, row in sorted(inventory.items()):
        status = row.get("read_quality") or row["status"]
        if status not in {"extracted", "reference", "excluded"}:
            gaps.append({"path": path, "status": status, "units": row.get("unit_count", 0),
                         "reason": row.get("reason"), "diagnostics": row.get("diagnostic_codes", []),
                         "details": row.get("read_details", [])})
    total = sum(row["status"] not in {"reference", "excluded"} for row in inventory.values())
    return {"material_count": total, "readable_count": sum(row["status"] == "extracted" for row in inventory.values()),
            "gap_count": len(gaps), "gaps": gaps}


def _evidence(assets):
    """Read authoritative records. An in-memory append candidate may still have its old lookup indexes."""
    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("locator"), dict) and value.get("source_version_id"):
                yield value["source_version_id"], value.get("unit_id") or canonical_hash(value["locator"])
            for child in value.values():
                yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)

    found = set(walk(assets.pipeline_subgraphs))
    for records in (assets.nodes, assets.edges, assets.texts):
        for record in records.values():
            found.update(walk(record.raw))
    return {(sid, pos) for sid, pos in found if sid in assets.source_versions}


def publication_review(workspace, candidate, *, append=False):
    """Check identities across logical merges and require an asset citation for each readable source."""
    prepared = workspace / "prepare/candidate_catalog"
    # An occurrence-only append has no new semantic assets to compare.
    occurrence_only = append and not read_json(workspace / "workspace.json")["plan_id"]
    if occurrence_only:
        index = {"material_inventory": {}, "units": [], "occurrences": []}
        baseline_nodes = {}
        prepared_refs = set()
    else:
        plan = read_json(workspace / "prepare/processing_plan.json")
        if catalog_fingerprint(prepared) != plan["baseline_fingerprint"]:
            raise ValueError("预处理底稿已变化，请恢复本次冻结的材料与计划后重新核对。")
        index = read_json(prepared / INDEX_PATH)
        baseline = load_knowledge_assets(prepared)
        prepared_refs = _evidence(baseline)
        baseline_nodes = {nid: node for nid, node in baseline.nodes.items() if nid not in baseline.pipeline_subgraphs}
    inventory = dict(index.get("material_inventory", {}))
    if append:
        inventory.update(read_json(workspace / "workspace.json").get("skipped_documents", {}))
    material = material_report(inventory)
    aliases = identity_aliases(candidate)
    folded = {member.casefold() for graph in candidate.pipeline_subgraphs.values() for member in graph["members"]}
    tables = {}
    for nid, node in baseline_nodes.items():
        obj = node.raw.get("object", {})
        name = obj.get("fully_qualified_name") or ".".join(filter(None, (obj.get("schema"), obj.get("name"))))
        tables[nid] = name or nid
    missing_tables = sorted(name for nid, name in tables.items() if not any(
        key.casefold() in aliases or key.casefold() in folded for key in (nid, name)))
    expected = {unit["source_version_id"] for unit in index["units"]}
    final_refs = _evidence(candidate)
    traced = {sid for sid, _ in final_refs}
    missing_refs = sorted(prepared_refs - final_refs)
    missing_sources = sorted(expected - traced)
    paths = {s["source_version_id"]: [o.get("path") for o in s.get("occurrences", [])] for s in index["occurrences"]}
    checks = {
        "input_documents": {"total": material["material_count"], "missing": material["gap_count"]},
        "physical_tables": {"total": len(tables), "missing": len(missing_tables)},
        "cited_sources": {"total": len(expected), "missing": len(missing_sources)},
        "evidence_locations": {"total": len(prepared_refs), "missing": len(missing_refs)},
    }
    alarms = [key for key, row in checks.items() if row["missing"] and row["missing"] * 5 >= row["total"]]
    if "material_inventory" not in index:
        alarms.append("material_baseline_unavailable")
    return {"schema": "catalog-publication-review/1", "candidate": asset_content_fingerprint(candidate),
            "checks": checks, "alarms": alarms, "input_gaps": material["gaps"], "missing_tables": missing_tables,
            "missing_locations": [{"source": sid, "anchor": pos, "paths": paths.get(sid, [])} for sid, pos in missing_refs],
            "missing_sources": [{"id": sid, "paths": paths.get(sid, [])} for sid in missing_sources]}


def human_approved(message, version, confirm=None):
    if confirm is not None:
        return confirm(message, version) is True
    from core import web_qa
    return web_qa.ask(message, publication_approval=True).get("response", "").strip() == "确认发布"


def publication_gate(root, candidate, target, *, append=False, confirm=None):
    from .service import _write
    report = publication_review(root, candidate, append=append)
    report.update(target=str(target), workspace_dir=str(root))
    version = canonical_hash(report)
    path = root / "publication_reviews" / (version + ".json")
    if not path.exists():
        _write(path, report)
    if not report["alarms"]:
        return None
    labels = {"input_documents": "未完整读取的材料", "physical_tables": "无法追溯的物理表",
              "cited_sources": "成品缺少证据引用的来源", "evidence_locations": "无法追溯的原证据位置"}
    counts = "，".join(f"{label} {report['checks'][key]['missing']}/{report['checks'][key]['total']}"
                       for key, label in labels.items())
    examples = [row["path"] for row in report["input_gaps"]] + report["missing_tables"]
    examples.extend(p for row in report["missing_sources"] for p in row["paths"] if p)
    if not examples:
        examples.extend(p for row in report["missing_locations"][:5] for p in row["paths"] if p)
    message = (f"成品核对有差异，已暂停发布到 {target}。{counts}。"
               f"示例：{'、'.join(examples[:5]) or '见报告'}。完整报告：{path}。"
               "请先补充材料或修订成品。如接受本次缺口，在独立确认窗口选择「确认发布」。")
    if human_approved(message, version, confirm):
        return None
    return {"status": "pending_user_confirmation", "message": message,
            "review_path": str(path), "review_version": version,
            "next_step": "请在工作台会话发起发布并使用独立审批窗口。第三方宿主可通过 confirm_publication 回调接入人工审批。"}
