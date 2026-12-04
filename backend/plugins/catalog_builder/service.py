"""Material preparation and explicit phase operations; L1 owns the workflow."""
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import re
import shutil
import uuid

from core.config_loader import get_paths, get_section
from .settings import model_profile, preparation_profile, settings

LOG = logging.getLogger(__name__)
GUIDANCE = Path(__file__).with_name("prompts") / "workflow.md"


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _check():
    from core.checkpoint import pause_controller
    from core.session import get_task_context
    pause_controller.check(get_task_context()[1])


def _guidance(enable, *, append=False):
    """Use the host's existing session snippet loader, preserving user edits."""
    source = GUIDANCE.with_name("append.md") if append else GUIDANCE
    result = {"source": str(source), "enabled": False}
    from core.session import get_task_context, get_session_store
    sid = get_task_context()[0]
    if not enable or not sid or get_session_store().get_session(sid) is None:
        return result
    from core.prompt_loader import snippets_dir
    from core.prompt_snippets import get_session_snippets, set_session_snippets
    name = "catalog_builder_append" if append else "catalog_builder_workflow"
    path = snippets_dir(sid) / (name + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(source.read_bytes())
    table = get_session_snippets(sid)
    table[name] = {"enabled": True, "anchor": "system"}
    set_session_snippets(sid, table)
    return {**result, "enabled": True, "name": name, "path": str(path)}


def report_materials(workspace, bundle, skipped=None):
    from .quality import material_report
    from plugins.db_kb.processing_evidence import INDEX_PATH
    inventory = {}
    if bundle is not None:
        inventory.update(_read(bundle / "candidate_catalog" / INDEX_PATH)["material_inventory"])
    inventory.update(skipped or {})
    report = material_report(inventory)
    path = workspace / "material_read_report.json"
    _write(path, report)
    result = {"material_report": str(path), "readable_count": report["readable_count"],
              "material_count": report["material_count"], "gap_count": report["gap_count"]}
    if report["gaps"]:
        names = "、".join(row["path"] for row in report["gaps"][:4])
        result["material_warning"] = (f"本批 {report['material_count']} 份材料，{report['gap_count']} 份未完整读取：{names}。"
                                      "可补交可搜索 PDF、DOCX 或纯文本。详见材料报告。")
    return result


def prepare_catalog(args, **kwargs):
    """Run the original raw-material preprocessing, classification and pack writer."""
    from plugins.db_kb.processing import prepare_asset_processing
    from plugins.db_kb.shard_task_pack import make_pack, refresh_master_brief
    _check()
    if args.get("mode") == "append":
        from .append import prepare
        return prepare(args)
    if args.get("mode", "create") != "create" or {"catalog_root", "related_node_ids", "max_local_tasks"}.intersection(args):
        raise ValueError("Select mode=append to maintain an existing Catalog")
    source = Path(args["source_dir"]).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Materials directory not found: {source}")
    defaults = settings()
    identity = "catalog_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:8]
    catalog_id = args.get("catalog_id") or identity
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", catalog_id) or ".." in catalog_id:
        raise ValueError("catalog_id must be a safe identifier, not a path")
    catalog_title = args.get("catalog_title", f"{source.name or catalog_id} 知识库")
    if not isinstance(catalog_title, str) or not catalog_title.strip():
        raise ValueError("catalog_title must be a nonempty string")
    catalog_title = catalog_title.strip()
    workspace = Path(args.get("workspace_dir") or get_paths()["data_dir"] / "catalog_workspaces" / identity).expanduser().resolve()
    if workspace.exists():
        raise FileExistsError(f"Workspace already exists; inspect its artifacts instead of repeating preparation: {workspace}")
    if workspace.is_relative_to(source) or source.is_relative_to(workspace):
        raise ValueError("Materials and workspace must have separate directory scopes")
    profile = preparation_profile(args["preparation_profile"]) if args.get("preparation_profile") else {}
    algorithm = args.get("clustering_algorithm", profile.get("clustering_algorithm", defaults.get("clustering_algorithm", "macro_workload")))
    parameters = args.get("clustering_parameters", profile.get("clustering_parameters"))
    from .settings import execution_profile
    execution = execution_profile(args)
    if execution and algorithm in {"macro_anchor_cost", "macro_workload"}:
        parameters = {**(parameters or {}),
                      "hard_char_limit": max(1, int(execution["context_tokens"] * execution["max_fraction"]) // 4)}
        parameters.setdefault("macro_char_comfort", max(1, int(execution["context_tokens"] * execution["target_fraction"]) // 4))
    model = model_profile()
    workspace.mkdir(parents=True)
    # Frozen input receipt only: no second job scheduler, agent registry or lease.
    inputs = {**profile, **({"execution_profile": execution} if execution else {}), "source_dir": str(source), "catalog_id": catalog_id, "catalog_title": catalog_title,
              "clustering_algorithm": algorithm, "clustering_parameters": parameters}
    _write(workspace / "inputs.json", inputs)
    result = prepare_asset_processing(source, workspace / "prepare", catalog_id=catalog_id, catalog_title=catalog_title,
        clustering_algorithm=algorithm, clustering_parameters=parameters, document_bindings={}, require_readable=True,
        **profile.get("preparation_options", {}))
    if result.get("status") == "no_readable_materials":
        return {"workspace_dir": str(workspace), "status": "no_readable_materials",
                **report_materials(workspace, workspace / "prepare"),
                "next_step": "本批没有可读取的内容。请补交可读材料后重新扫描。"}
    _check()
    pack = workspace / "dispatch"
    execution = inputs.get("execution_profile", {})
    scope = "all" if result.get("core_clusters") == 0 else "core"
    dispatched = make_pack(workspace / "prepare", pack, scope=scope, execution_profile=execution)
    rounds = args.get("dispatch_rounds", defaults.get("dispatch_rounds", 2))
    batch_size = args.get("batch_size") or max(1, math.ceil(dispatched["tasks"] / rounds))
    if execution and not execution["supports_subagents"]:
        batch_size = 1
    refresh_master_brief(pack, batch_size=batch_size)
    prompts = _read(pack / "dispatch_prompts.json")
    prompt_files = {sid: entry["prompt_file"] for sid, entry in prompts["shards"].items()}
    receipt = {"schema": "catalog-builder-workspace/2", "workspace_dir": str(workspace),
               "source_dir": str(source), "catalog_id": catalog_id, "catalog_title": catalog_title, "plan_id": dispatched["plan_id"],
               "prepare_dir": str(workspace / "prepare"), "pack_dir": str(pack), "prompt_files": prompt_files,
               **({"execution_profile": execution} if execution else {})}
    _write(workspace / "workspace.json", receipt)
    _check()
    LOG.info("catalog_prepared plan=%s workspace=%s", receipt["plan_id"], workspace)
    capacity = get_section("runtime", "task_runner_workers", default=8)
    from .execution import attach_execution
    split_warning = next((d.get("message") for d in result.get("diagnostics", []) if isinstance(d, dict) and d.get("code") == "requires_catalog_split"), None)
    return attach_execution(workspace, execution, {**receipt, **report_materials(workspace, workspace / "prepare"), "status": "prepared", "core_shards": dispatched["tasks"],
            "deferred_shards": dispatched["deferred"], "clustering": result["clustering"],
            **({"catalog_split_warning": split_warning} if split_warning else {}),
            "master_task": dispatched["master_task"], "recommended_batches": prompts["recommended_batches"],
            "recommended_parallelism": batch_size, "host_task_capacity": capacity,
            "capacity_sufficient": capacity >= min(batch_size, dispatched["tasks"]),
            "generation_model": model, "guidance": _guidance(args.get("load_guidance", True)),
            "next_step": "阅读 MASTER_TASK.md。主代理可以亲自处理；允许并行且工具可用时可按批次分工，最后核对每片报告。"})


def _workspace(value):
    root = Path(value).expanduser().resolve()
    receipt = _read(root / "workspace.json")
    if receipt.get("schema") == "catalog-builder-append/1" and receipt.get("workspace_dir") == str(root):
        manifest = _read(root / "dispatch/manifest.json") if receipt["plan_id"] else {"tasks": {}}
        if manifest.get("plan_id") != receipt["plan_id"]:
            raise ValueError("Append task plan identity changed")
        return root, receipt, manifest
    if receipt.get("schema") != "catalog-builder-workspace/2" or receipt.get("workspace_dir") != str(root):
        raise ValueError("Expected a host-controlled catalog_builder workspace")
    manifest = _read(root / "dispatch/manifest.json")
    if manifest["plan_id"] != receipt["plan_id"]:
        raise ValueError("Dispatch plan identity changed")
    return root, receipt, manifest


def _report_paths(root):
    """Inventory artifacts without loading earlier phases into another tool reply."""
    return {relative: str(root / relative) for relative in (
        "material_read_report.json", "dispatch/TODO.md", "workspace.json", "inputs.json", "append_change.json", "matched_nodes.json", "dispatch/MASTER_TASK.md", "dispatch/dispatch_prompts.json",
        "assembled/assembly.json", "assembled/m3.json", "post_shard/run.json",
        "post_shard/post_shard_synthesis_pack.json", "migration.json", "delivery_manifest.json",
    ) if (root / relative).is_file()}


def inspect_workspace(root, receipt, manifest, args):
    from plugins.db_kb.shard_assembly import pack_status
    from plugins.db_kb.clustering_lab.contracts import contained
    report = pack_status(root / "dispatch", validate=True)
    requested = args.get("shard_ids")
    if requested is not None and set(requested) - set(manifest["tasks"]):
        raise ValueError("Unknown shard_ids")
    selected = list(requested) if requested is not None else sorted(manifest["tasks"])
    offset, limit = args.get("offset", 0), args.get("limit", 5)
    page = selected[offset:offset + limit]
    rows = {}
    for sid in page:
        row = dict(report["tasks"][sid])
        if row.get("iteration_note"):
            row["note"] = contained(root / "dispatch", row["iteration_note"]).read_text(encoding="utf-8-sig")
        row["prompt_file"] = receipt["prompt_files"][sid]
        row["work_dir"] = str(root / "dispatch/tasks" / sid / "work")
        rows[sid] = row
    from .execution import execution_todo
    todo = execution_todo(root, receipt["execution_profile"], report["tasks"]) if receipt.get("execution_profile") else {}
    return {**todo, "status": "inspected", "workspace_dir": str(root), "plan_id": receipt["plan_id"],
            **{key: report[key] for key in ("categories", "expected_shards", "deferred_shards", "unexpected_returns")},
            "structural_ready": all(row["status"] == "validated" for row in report["tasks"].values()),
            "requires_host_review": True, "tasks": rows, "offset": offset,
            "next_offset": offset + limit if offset + limit < len(selected) else None,
            "report_paths": _report_paths(root),
            "review_instruction": "Combine collect_tasks final content with complete review/note and M3 diagnostics. Contract validity alone is not semantic acceptance."}


def finalize_catalog(args, **kwargs):
    """Execute exactly the phase selected by L1; never dispatch or retry agents."""
    _check()
    root, receipt, manifest = _workspace(args["workspace_dir"])
    action = args["action"]
    if receipt.get("mode") == "append":
        from .append import finalize
        return finalize(root, receipt, manifest, args, confirm=kwargs.get("confirm_publication"))
    if "domain_id" in args:
        raise ValueError("domain_id is an append assembly option")
    if action == "inspect":
        return inspect_workspace(root, receipt, manifest, args)
    if action == "assemble":
        from plugins.db_kb.shard_assembly import run_assembly
        result = run_assembly(root / "dispatch", [root / "dispatch/returns" / (sid + ".json")
                              for sid in sorted(manifest["tasks"])], root / "assembled")
    elif action == "synthesize":
        from plugins.db_kb.post_shard_explore import generate
        from .runtime import HostModelClient
        defaults = settings()
        client = HostModelClient(args.get("role"), defaults.get("request_timeout_seconds", 180))
        from core.session import report_tool_progress
        result = generate(root / "prepare", root / "assembled", root / "assembled/catalog", root / "post_shard",
            route=args.get("post_shard_route", defaults.get("post_shard_route", "direct")),
            workers=args.get("workers", defaults.get("post_shard_workers", 2)), llm=client,
            on_progress=report_tool_progress, check_cancel=client.check)
    elif action == "apply":
        from plugins.db_kb.post_shard_lab import apply_post_shard_synthesis
        shutil.copytree(root / "assembled/catalog", root / "post_catalog")
        result = apply_post_shard_synthesis(root / "post_catalog", root / "prepare", root / "assembled",
            synthesis_pack=root / "post_shard/post_shard_synthesis_pack.json", strict_provenance=True)
    elif action == "migrate":
        from plugins.db_kb.catalog_migration import migrate_catalog
        inputs = _read(root / "inputs.json")
        result = migrate_catalog(root / "post_catalog", root / "logical_catalog",
            rules=inputs.get("migration_rules"), catalog_id=receipt["catalog_id"], report_path=root / "migration.json")
    elif action == "publish":
        from plugins.db_kb.catalog_delivery import package_catalog_delivery
        target = Path(args.get("catalog_root") or get_paths()["data_dir"] / "catalogs" / receipt["catalog_id"]).expanduser().resolve()
        source = Path(receipt["source_dir"])
        if target.is_relative_to(source) or source.is_relative_to(target) or root.is_relative_to(target):
            raise ValueError("Delivery must stay separate from materials and workspace")
        from .quality import publication_gate
        from plugins.db_kb.asset_loader import load_knowledge_assets
        from plugins.db_kb.catalog_delivery import delivery_file_fingerprint
        source_catalog = root / "logical_catalog"
        reviewed = delivery_file_fingerprint(source_catalog)
        expected = kwargs.get("expected_publication_fingerprint")
        if expected is not None and reviewed != expected:
            from plugins.db_kb.asset_mutations import StaleCatalogError
            raise StaleCatalogError("Publication files changed since review")
        pending = publication_gate(root, load_knowledge_assets(source_catalog), target,
                                   confirm=kwargs.get("confirm_publication"))
        if pending:
            return {"action": action, "workspace_dir": str(root), "result": pending,
                    "report_paths": {"publication_review": pending["review_path"]}}
        delivery = package_catalog_delivery(source_catalog, target,
            manifest_path=root / "delivery_manifest.json", expected_file_fingerprint=reviewed)
        from plugins.db_kb.engine import get_kb_workspace
        get_kb_workspace().register_catalog_root(target)
        result = {key: delivery[key] for key in ("status", "output_catalog", "summary", "invariants", "output_content_fingerprint")}
    else:
        raise ValueError(f"Unknown finalize action: {action}")
    _check()
    LOG.info("catalog_phase plan=%s phase=%s", receipt["plan_id"], action)
    return {"action": action, "workspace_dir": str(root), "result": result,
            "report_paths": _report_paths(root), "requires_host_review": True,
            "next_step": "Return to L1 for report review and an explicit next-phase decision."}


def _receipt_summary(value):
    """A small navigation summary; complete diagnostics remain in result_path."""
    result = value.get("result", value)
    keys = ("status", "gap_count", "readable_count", "material_count", "material_warning", "catalog_split_warning", "review_path", "message", "todo_path", "todo_done", "todo_total", "view_status", "structural_ready", "core_shards", "deferred_shards",
            "task_prompt", "evidence_units", "evidence_chars", "expected_shards", "exceptions", "domain_count", "node_count", "edge_count", "text_count",
            "route", "model", "workers", "llm_calls", "retries")
    summary = {key: result[key] for key in keys if key in result and
               isinstance(result[key], (str, int, float, bool, type(None)))}
    for key in ("validation", "pack_validation", "invariants"):
        if isinstance(result.get(key), dict):
            summary[key] = {k: v for k, v in result[key].items()
                            if isinstance(v, (bool, int, float, type(None))) or k == "status"}
    if isinstance(result.get("degraded"), list):
        summary["degraded_count"] = len(result["degraded"])
    return summary


def _tool_receipt(action, operation, args, **kwargs):
    """Keep tool transport to execution status + path, including ordinary failures.

    These are immutable call artifacts, not a second task registry or scheduler.
    Success means the operation returned, not that L1 has accepted its content.
    """
    from core.checkpoint import SuspendSignal
    from core.llm_client import LLMUnavailable
    root = None
    completed = False
    try:
        value = operation(args, **kwargs)
        completed = True
        root = Path(value["workspace_dir"])
        folder = root / "receipts"
        identity = f"{action}-{uuid.uuid4().hex}"
        result_path = folder / f"{identity}.result.json"
        path = folder / f"{identity}.json"
        _write(result_path, value)
        _write(path, {"schema": "catalog-tool-receipt/1", "action": action,
                      "execution_status": "success", "workspace_dir": str(root),
                      "summary": _receipt_summary(value), "result_path": str(result_path),
                      "report_paths": value.get("report_paths", _report_paths(root)),
                      "requires_host_review": True,
                      "review_instruction": "Read this summary and the required report/review/note paths before "
                          "choosing another phase. Execution success is not semantic acceptance. "
                          "Read large result files selectively; do not dump a whole Catalog into context."})
        notice = {key: value[key] for key in ("status", "next_step") if value.get("status") in {"no_readable_materials", "no_readable_changes"}}
        notice.update({key: value[key] for key in ("material_warning", "material_report") if value.get("material_warning") and key in value})
        if value.get("todo_path"):
            notice.update({key: value[key] for key in ("todo_path", "todo_total", "todo_done", "next_todos", "supports_subagents")})
        if value.get("result", {}).get("status") == "pending_user_confirmation" and value["result"].get("review_path"):
            notice.update({key: value["result"][key] for key in ("status", "message", "review_path")})
        return {"status": "success", "receipt_path": str(path), **notice}
    except (SuspendSignal, LLMUnavailable):
        raise
    except Exception as exc:
        # Never write under an unvalidated user-supplied workspace on failure.
        if root is None and action != "prepare":
            try:
                root, _, _ = _workspace(args.get("workspace_dir", ""))
            except (ValueError, KeyError, TypeError, OSError):
                pass
        folder = root / "receipts" if root else get_paths()["data_dir"] / "catalog_tool_receipts"
        path = folder / f"{action}-{uuid.uuid4().hex}.json"
        _write(path, {"schema": "catalog-tool-receipt/1", "action": action,
                      "execution_status": "error", "operation_returned": completed,
                      "error_type": type(exc).__name__, "message": str(exc),
                      "workspace_dir": str(root) if root else None,
                      "requested_workspace_dir": args.get("workspace_dir"),
                      "report_paths": _report_paths(root) if root else {},
                      "requires_host_review": True})
        LOG.warning("catalog_tool_failed phase=%s receipt=%s error=%s", action, path, type(exc).__name__)
        return {"status": "error", "receipt_path": str(path)}


def catalog_builder(args, **kwargs):
    return _tool_receipt("prepare", prepare_catalog, args, **kwargs)


def catalog_finalize(args, **kwargs):
    action = args.get("action")
    if action not in {"inspect", "assemble", "synthesize", "apply", "migrate", "publish"}:
        action = "invalid"
    return _tool_receipt(action, finalize_catalog, args, **kwargs)
