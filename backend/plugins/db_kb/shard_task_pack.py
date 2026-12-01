"""Prepare a manual session handoff and record which frozen evidence was served."""
import hashlib
import os
from collections import Counter
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .asset_loader import load_knowledge_assets
from .clustering_lab.contracts import contained, file_hash, read_json, separate, write_json
from .processing_contracts import canonical_hash, catalog_fingerprint, compute_plan_id, validate_processing_plan
from .processing_runner import _task_context
from .shard_delivery import LINK, SUPPORTED_VERSIONS, VERSION, delivery_version, is_structural_record, pipeline_receipts, return_schema
from .shard_work import WINDOW_READ_COMMAND, write_enter_ps1, write_task_brief, write_workspace


def classify_task(task, assets):
    kinds = {assets.texts[tid].raw["kind"] for tid in task["owned_text_ids"]}
    has_scripts = "script" in kinds
    has_documents = bool(kinds - {"script"})
    pipelines = set(assets.pipeline_subgraphs)
    owned_nodes = set(task["owned_node_ids"])
    core_nodes = set(task.get("core_node_ids", []))
    owned_tables = bool(owned_nodes - pipelines)
    core_physical_tables = len(core_nodes - pipelines)
    core_pipelines = len(core_nodes & pipelines)
    attached_source_tables = len((owned_nodes - core_nodes) - pipelines)
    basis_counts = Counter(
        (b.get("basis") or b.get("status")) for nid, b in task.get("node_owner_basis", {}).items()
        if nid in (owned_nodes - core_nodes) - pipelines
    )
    pipeline_titles = [
        assets.nodes[nid].raw.get("title") or nid
        for nid in sorted(owned_nodes & pipelines)
    ]
    if core_pipelines > 0 and core_physical_tables == 0 and attached_source_tables > 0:
        category = "管道与附带源表"
    elif owned_tables:
        category = "表与文本" if kinds else "表"
    elif owned_nodes & pipelines:
        category = "管道与文本" if kinds else "管道"
    elif has_scripts and has_documents:
        category = "脚本与文档"
    elif has_scripts:
        category = "脚本"
    else:
        category = "文档"
    return {"category": category, "planner_kind": task["kind"], "reason": task.get("clustering_rationale", ""),
            "core_tables": len(core_nodes),
            "core_physical_tables": core_physical_tables,
            "core_pipelines": core_pipelines,
            "attached_source_tables": attached_source_tables,
            "proven_attached_tables": basis_counts.get("proven_consumer_attachment", 0),
            "fallback_attached_tables": basis_counts.get("unproven_maintenance_fallback", 0),
            "owned_pipeline_titles": pipeline_titles,
            "owned_tables": len(owned_nodes - pipelines),
            "owned_pipelines": len(owned_nodes & pipelines),
            "readonly_tables": len(set(task["readonly_node_ids"]) - pipelines), "owned_edges": len(task["owned_edge_ids"]),
            "owned_scripts": sum(assets.texts[tid].raw["kind"] == "script" for tid in task["owned_text_ids"]),
            "owned_texts": len(task["owned_text_ids"]), "upstream_shards": sorted(task.get("upstream_task_ids", [])),
            "evidence_chars": task.get("workload", {}).get("evidence_chars", 0),
            "primary_chars": task.get("workload", {}).get("primary_chars"),
            "on_demand_chars": task.get("workload", {}).get("on_demand_chars")}


def edge_identity(edge):
    raw = edge.raw
    endpoints = ([raw["from_node_id"], raw["to_node_id"]] if raw["kind"] == "lineage"
                 else sorted(edge.endpoints))
    return {"kind": raw["kind"], "endpoints": endpoints, "transformation_id": raw.get("transformation_id")}


class FrozenTasks:
    def __init__(self, bundle):
        self.bundle = Path(bundle).resolve()
        self.plan = read_json(self.bundle / "processing_plan.json")
        self.catalog = contained(self.bundle, self.plan["candidate_catalog"])
        if catalog_fingerprint(self.catalog) != self.plan["baseline_fingerprint"]:
            raise ValueError("Candidate catalog differs from the frozen plan")
        self.assets = load_knowledge_assets(self.catalog)
        validate_processing_plan(self.plan, self.assets)
        self.tasks = {t["shard_id"]: t for t in self.plan["tasks"]}
        self.index = read_json(contained(self.bundle, self.plan["evidence_manifest"]))
        if self.index["source_fingerprint"] != self.plan["source_fingerprint"]:
            raise ValueError("Evidence source differs from the plan")
        if "document_manifest" not in self.index:
            raise ValueError("Prepare a document-level bundle with 'prepare --assembly'")
        self.documents = self.index["document_manifest"]["paths"]
        self.units = {u["unit_id"]: u for u in self.index["units"]}
        self.sources = {s["source_version_id"]: s for s in self.index["sources"]}

    def template(self, sid):
        task = self.tasks[sid]
        nodes = set(task["owned_node_ids"]) | set(task["readonly_node_ids"])
        owned = set(task["owned_node_ids"])
        edges = set(task["owned_edge_ids"])
        for eid, edge in self.assets.edges.items():
            if edge.endpoints & owned and edge.endpoints <= nodes:
                edges.add(eid)
        def row(key, value):
            return {key: value, "status": "TODO", "evidence": [], "detail": "", "semantic": {}}
        template = {"schema_version": delivery_version(self.plan), "plan_id": self.plan["plan_id"], "shard_id": sid,
                "nodes": [row("node_id", nid) for nid in sorted(nodes)],
                "edges": [{**row("edge_id", eid), **edge_identity(self.assets.edges[eid])} for eid in sorted(edges)],
                "texts": [row("text_id", tid) for tid in sorted(task["owned_text_ids"])],
                "documents": [], "boundaries": []}
        if template["schema_version"] == VERSION:
            template["pipeline_details"] = pipeline_receipts(task, self.assets)
            for edge in template["edges"]:
                if self.assets.edges[edge["edge_id"]].raw.get("lineage_level") == "pipeline_boundary":
                    edge.update(status="observed", detail="Frozen pipeline boundary")
        return template


def dispatch_tasks(plan, scope):
    if scope not in {"all", "core", "deferred"}:
        raise ValueError(f"Unknown dispatch scope: {scope}")
    return {task["shard_id"]: task for task in plan["tasks"] if scope == "all" or
            (bool(task.get("core_node_ids")) if scope == "core" else not task.get("core_node_ids"))}


def _workload_report(frozen, active):
    rows = {}
    for sid, task in active.items():
        primary = set(task.get('primary_evidence_unit_ids', []))
        sources, kinds = Counter(), Counter()
        for uid in sorted(primary):
            unit = frozen.units[uid]
            if unit.get('parent_unit_id') in primary:
                continue
            sources[unit['rel_path']] += unit['char_count']
            kinds[unit['kind']] += unit['char_count']
        workload = task.get('workload', {})
        rows[sid] = {'candidate_chars': workload.get('evidence_chars'),
                     'primary_chars': workload.get('primary_chars'), 'on_demand_chars': workload.get('on_demand_chars'),
                     'primary_by_kind': dict(kinds),
                     'largest_primary_originals': [{'path': path, 'chars': size} for path, size in sources.most_common(5)]}
    return {'plan_id': frozen.plan['plan_id'], 'review_threshold_chars': 200000,
            'above_threshold': [sid for sid, t in rows.items() if (t['primary_chars'] or 0) > 200000],
            'shards': rows}


def make_pack(bundle, output, *, scope="all", execution_profile=None, append=False):
    from .shard_materials import write_material_index

    frozen = FrozenTasks(bundle)
    active = dispatch_tasks(frozen.plan, scope)
    deferred = sorted(frozen.tasks.keys() - active.keys())
    output = separate(output, frozen.bundle)
    if output.exists():
        raise ValueError(f"Pack already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "pack"
        write_json(stage / "return.schema.json", return_schema(frozen.plan))
        write_json(stage / "documents.json", frozen.index["document_manifest"])
        manifest = {"format": delivery_version(frozen.plan), "plan_id": frozen.plan["plan_id"], "scope": scope, "worker_layout": 1,
                    "deferred_shard_ids": deferred,
                    "algorithm": frozen.plan.get("clustering", {}).get("algorithm_id"),
                    "algorithm_version": frozen.plan.get("clustering", {}).get("algorithm_version"),
                    "bundle": os.path.relpath(frozen.bundle, output), "tasks": {}}
        if execution_profile:
            manifest["execution_profile"] = execution_profile
        if append:
            manifest["append"] = True
        result_samples = frozen.index.get("metadata_only_materials", {})
        if result_samples:
            materials = {path: {k: meta[k] for k in ("role", "processing", "source_version_id", "sha256", "byte_count")}
                         for path, meta in sorted(result_samples.items())}
            samples_path = stage / "result_samples.json"
            write_json(samples_path, {"plan_id": frozen.plan["plan_id"], "materials": materials})
            manifest["result_samples_hash"] = file_hash(samples_path)
        if deferred:
            inventory = {}
            for sid in deferred:
                task = frozen.tasks[sid]
                inventory[sid] = {k: task[k] for k in ("kind", "owned_tables", "owned_node_ids", "owned_edge_ids", "owned_text_ids")}
                inventory[sid]["source_paths"] = sorted({path for uid in task["candidate_evidence_unit_ids"]
                                                         for path in frozen.units[uid]["rel_paths"]})
                inventory[sid]["referenced_by"] = sorted(s for s, t in active.items() if
                    sid in t.get("upstream_task_ids", []) or set(task["owned_text_ids"]).intersection(t.get("readonly_text_ids", [])))
            write_json(stage / "deferred_tasks.json", {"plan_id": frozen.plan["plan_id"], "tasks": inventory})
        for sid, task in active.items():
            if PurePosixPath(sid).name != sid or Path(sid).name != sid or sid in {".", ".."}:
                raise ValueError(f"Unsafe shard directory: {sid}")
            folder = stage / "tasks" / sid
            template = frozen.template(sid)
            write_json(folder / "return.template.json", template)
            context = _task_context(task, frozen.assets)
            classification = classify_task(task, frozen.assets)
            classification["deferred_upstream_shards"] = sorted(set(classification["upstream_shards"]).intersection(deferred))
            context["classification"] = classification
            context["core_node_ids"] = task.get("core_node_ids", [])
            context["readonly_text_ids"] = task["readonly_text_ids"]
            context["text_owners"] = {tid: frozen.plan["ownership"]["texts"][tid] for tid in
                                      task["owned_text_ids"] + task["readonly_text_ids"]}
            context["edge_owners"] = {r["edge_id"]: frozen.plan["ownership"]["edges"][r["edge_id"]]
                                     for r in template["edges"]}
            # Navigation has a wider scope than writable semantic work. Keep
            # authorized boundary/readonly connections even when the runner
            # correctly omits them from its semantic-edit workload.
            context['graph_edges'] = [
                {**{key: frozen.assets.edges[row['edge_id']].raw[key] for key in
                    ('edge_id', 'kind', 'from_node_id', 'to_node_id', 'node_ids', 'lineage_level')
                    if key in frozen.assets.edges[row['edge_id']].raw},
                 'writable': row['edge_id'] in task['owned_edge_ids'] and
                    frozen.assets.edges[row['edge_id']].raw.get('lineage_level') != 'pipeline_boundary'}
                for row in template['edges']]
            if delivery_version(frozen.plan) == VERSION:
                context.pop("pipeline_details", None)
                context["pipeline_subgraphs"] = {
                    nid: frozen.assets.pipeline_subgraphs[nid] for nid in sorted(
                        set(task["owned_node_ids"] + task["readonly_node_ids"]) & frozen.assets.pipeline_subgraphs.keys())}
                context["work_items"] = []
                for nid in sorted(task["owned_node_ids"]):
                    context["work_items"].append({"kind": "pipeline" if nid in frozen.assets.pipeline_subgraphs else "physical_asset",
                                                  "node_id": nid, "owner": sid})
                for eid in sorted(task["owned_edge_ids"]):
                    boundary = frozen.assets.edges[eid].raw.get("lineage_level") == "pipeline_boundary"
                    context["work_items"].append({"kind": "pipeline_connection" if boundary else "direct_conversion",
                                                  "edge_id": eid, "owner": sid, "structural": boundary})
                for nid, rows in template["pipeline_details"].items():
                    for lid in rows:
                        record = frozen.assets.pipeline_subgraphs[nid]["records"][lid]
                        context["work_items"].append({"kind": "pipeline_step" if record["kind"] == "step" else "pipeline_instance",
                                                      "pipeline_node_id": nid, "local_id": lid, "owner": sid,
                                                      "source_version_id": record["source_version_id"],
                                                      "structural": is_structural_record(record)})
                context["work_items"].extend({"kind": "text_contribution", "text_id": tid, "owner": sid}
                                             for tid in sorted(task["owned_text_ids"]))
            if "node_owner_basis" in task:
                context["node_owner_basis"] = task["node_owner_basis"]
            context["evidence"] = {}
            if "primary_evidence_unit_ids" in task:
                context["primary_evidence_unit_ids"] = task["primary_evidence_unit_ids"]
            for key in ("required_evidence_ranges", "planned_range_chars"):
                if key in task:
                    context[key] = task[key]
            if "reading_plan" in task:
                compact_rp = {}
                for uid, rp in task["reading_plan"].items():
                    entry_rp = {k: v for k, v in rp.items() if k != "version_diff"}
                    if "version_diff" in rp:
                        vd = rp["version_diff"]
                        entry_rp["version_diff"] = {
                            k: v for k, v in vd.items() if k not in {"differences", "shared_ranges"}
                        }
                        entry_rp["version_diff"]["difference_count"] = len(vd.get("differences", []))
                        entry_rp["version_diff"]["shared_range_count"] = len(vd.get("shared_ranges", []))
                    compact_rp[uid] = entry_rp
                context["reading_plan"] = compact_rp
            for uid in task["candidate_evidence_unit_ids"]:
                unit = frozen.units[uid]
                source = frozen.sources[unit["source_version_id"]]
                context["evidence"][uid] = {k: unit[k] for k in (
                    "source_version_id", "rel_paths", "locator", "title", "kind", "text_ids",
                    "char_count", "text_path", "text_sha256")}
                context["evidence"][uid].update(snapshot_path=source["snapshot_path"], sha256=source["sha256"])
                for key in ("parent_unit_id", "sql_step", "sql_steps", "sql_outline"):
                    if key in unit:
                        context["evidence"][uid][key] = unit[key]
                if "sql_structure" in unit:
                    ss = {k: v for k, v in unit["sql_structure"].items() if k not in {"query_blocks", "observed_fields"}}
                    ss["query_block_count"] = len(unit["sql_structure"].get("query_blocks", []))
                    context["evidence"][uid]["sql_structure"] = ss
            write_json(folder / "context.json", context)
            manifest["tasks"][sid] = {"context_hash": canonical_hash(context), "kind": task["kind"],
                                      "owned_tables": task["owned_tables"], "units": len(context["evidence"]),
                                      "classification": classification, "materials_hash": write_material_index(folder, frozen, task)}
            write_json(folder / "review.template.json", {"plan_id": frozen.plan["plan_id"], "shard_id": sid,
                       "verdict": "TODO", "reason": "", "related_shards": []})
            write_workspace(folder, output, sid, classification, task["owned_tables"],
                            delivery_format=delivery_version(frozen.plan), execution_profile=execution_profile)
        write_json(stage / "manifest.json", manifest)
        write_json(stage / "workload_report.json", _workload_report(frozen, active))
        write_task_index(stage, manifest)
        write_master_brief(stage, manifest, final_pack=output)
        (stage / "returns").mkdir()
        (stage / "reviews").mkdir()
        (stage / "notes").mkdir()
        guide = Path(__file__).with_name("shard_handoff.md")
        (stage / "HANDOFF.md").write_bytes(guide.read_bytes())
        stage.rename(output)
    return {"pack": str(output), "tasks": len(active), "deferred": len(deferred), "plan_id": frozen.plan["plan_id"],
            "master_task": str(output / "MASTER_TASK.md"), "dispatch_prompts": str(output / "dispatch_prompts.json")}


def write_task_index(pack, manifest):
    lines = ["# 本轮派发表", "", f"基线算法 `{manifest['algorithm']}` v{manifest['algorithm_version']}，计划 `{manifest['plan_id']}`，"
             f"本轮派发 {len(manifest['tasks'])} 片。每片在下表恰好出现一次。",
             "分片边界取自正式计划，分类按每片主责资产构成计算。任务上下文保留核心节点、分片依据及跨片依赖。"
             "协调者编排说明见 [MASTER_TASK](MASTER_TASK.md) 与 [机读提示词清单](dispatch_prompts.json)，"
             "原文阅读、交回及分类反馈见 [HANDOFF](HANDOFF.md)。"]
    if manifest["deferred_shard_ids"]:
        selected_scope = '仅派发含核心表的簇' if manifest['scope'] == 'core' else '仅派发核心簇之外的任务'
        lines.append(f"{selected_scope}。另有 {len(manifest['deferred_shard_ids'])} 项主责本轮不派发，"
                     "保留只读引用，本轮不启动 session 或等待其回传。[暂缓清单](deferred_tasks.json)")
    groups = {}
    for sid, item in manifest["tasks"].items():
        groups.setdefault(item["classification"]["category"], []).append((sid, item))
    for category, items in sorted(groups.items()):
        lines.extend(["", f"## {category}（{len(items)} 片）", "",
                      "| 任务 | 主责表示例 | 主责表 / 管道 / 只读表 / 边 / 文本 | 上游片数 | 候选单元 / 字符 | 必读 / 按需字符 |",
                      "| --- | --- | --- | ---: | ---: | ---: |"])
        for sid, item in items:
            c = item["classification"]
            tables = "、".join(item["owned_tables"][:3] or c.get("owned_pipeline_titles", [])[:3]) or "—"
            budget = ("旧计划" if c.get("primary_chars") is None else
                      f"{c['primary_chars']:,} / {c['on_demand_chars']:,}")
            lines.append(f"| [{sid}](tasks/{sid}/TASK.md) | {tables} | {c['owned_tables']} / {c.get('owned_pipelines', 0)} / {c['readonly_tables']}"
                         f" / {c['owned_edges']} / {c['owned_texts']} | {len(c['upstream_shards'])} |"
                         f" {item['units']} / {c['evidence_chars']:,} | {budget} |")
    (pack / "TASKS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _asset_breakdown_text(c):
    if "core_physical_tables" not in c:
        return f"物理表 {c['owned_tables']} / 管道 {c.get('owned_pipelines', 0)} / 外层边 {c['owned_edges']} / 文本 {c['owned_texts']}"
    return (
        f"核心表 {c.get('core_physical_tables', 0)} / 核心管道 {c.get('core_pipelines', 0)} / "
        f"附带源表 {c.get('attached_source_tables', 0)}"
        f"({c.get('proven_attached_tables', 0)}实证+{c.get('fallback_attached_tables', 0)}兜底) / "
        f"只读表 {c.get('readonly_tables', 0)} / 外层边 {c['owned_edges']} / 文本 {c['owned_texts']}"
    )


def build_subagent_prompt(pack_dir, sid, item, *, execution_profile=None):
    pack_dir = Path(pack_dir).resolve()
    c = item["classification"]
    task_dir = pack_dir / "tasks" / sid
    work_dir = task_dir / "work"
    enter_ps1 = task_dir / "enter.ps1"
    task_md = task_dir / "TASK.md"
    handoff_md = pack_dir / "HANDOFF.md"
    examples = "、".join(item["owned_tables"][:4] or c.get("owned_pipeline_titles", [])[:4]) or "无"
    budget = ("旧计划" if c.get("primary_chars") is None else
              f"primary {c['primary_chars']:,} chars / on_demand {c.get('on_demand_chars', 0):,} chars")
    identity = "你是本片的执行者"
    report = "完成后向协调者汇报"
    read_instruction = "对 primary 单元用 --read-required UNIT_ID 取得证据回执。"
    if execution_profile:
        if not execution_profile["supports_subagents"]:
            identity = "你是当前会话的主代理，亲自串行处理本片"
            report = "记录本片结果并刷新 TODO"
        read_instruction = (f"打开 {pack_dir / 'TODO.md'}，只处理本片列出的阅读批次。"
                            f"在本片 work 中按编号逐份读取，例如第一批用 `{WINDOW_READ_COMMAND}`。"
                            "每批保存摘录和证据位置，再进入下一批。")
    return (
        f"{identity}，负责独立完成分片 `{sid}`（分类：{c['category']}，{ _asset_breakdown_text(c) }，"
        f"主责示例：{examples}，证据预算：{budget}）。\n\n"
        f"### 1. 环境初始化（每个新 PowerShell 会话首条命令必跑）\n"
        f"```powershell\n. '{enter_ps1}'\n```\n"
        f"该脚本会自动切换到你的专属工作目录 `{work_dir}`，并配置 `$env:DBKB_PACK`、`$env:DBKB_SHARD`、`$env:PYTHONPATH` 与独立临时目录。\n"
        f"**严禁修改 `{work_dir}` 以外的其他分片目录或仓库源码。**\n\n"
        f"### 2. 必读任务说明\n"
        f"请先阅读：\n"
        f"1. 本片任务书：`{task_md}`（在 work 目录下即 `../TASK.md`）\n"
        f"2. 通用交接与命令手册：`{handoff_md}`（在 work 目录下即 `../../../HANDOFF.md`）\n\n"
        f"### 3. 推荐四步执行 SOP\n"
        "交付前先核对 HANDOFF 的“交付字段与 review 引用”：节点用 `business_definition`，局部步骤用 `summary`；"
        "边基数限 `1:1/1:N/N:1/N:M/unknown`；顶层证据放回执 `evidence`，不写 `semantic.evidence`。\n"
        f"文档 links[].role 可用 {', '.join(LINK['properties']['role']['enum'])}；字段目标用本片节点及已登记 field_id。\n"
        f"1. **宏观拓扑与主责定位**：\n"
        f"   - `python -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD --tier primary`\n"
        f"   - `python -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD --topology`\n"
        f"   - 若含管道资产，用 `python -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD --pipeline NODE_ID --todo-only` 直达需填报语义的步骤（`table_instance` 与结构性步骤保留 `observed` 回执即可，无需重写）。\n"
        f"2. **原文优先必读取证**：\n"
        f"   - {read_instruction}\n"
        f"   - 按需使用 `--read-step STEP_ID`、`--read-edge EDGE_ID` 或 `--read-range UNIT_ID START END`。\n"
        f"3. **字段骨架与局部步骤核对**：\n"
        f"   - 用 `--skeleton NODE_ID|EDGE_ID|LOCAL_ID|TEXT_ID` 查看物理表字段、边映射候选、管道步骤映射候选或文本槽位说明；\n"
        f"   - 用 `--table SCHEMA.TABLE` 查看物理表字段与 `code_ledger_actions` 提示；用 `--sql UNIT_ID` 查看轻量结构摘要。\n"
        f"4. **分批合并、早失败自检与正式提交**：\n"
        f"   - 将增量草稿写到 `{work_dir}\\delta.json`，执行 `python -m plugins.db_kb.shard_work update-return . delta.json` 合并（注意：`texts[].semantic` 仅填 `title`/`body`/`basis`，具体的文档/脚本断言与 `links` 填在顶层 `documents[]`；边 `join_keys` 支持两端共用字段名、单端字段名或 `node_id.field_id`）；\n"
        f"   - 执行 `python -m plugins.db_kb.shard_work status-local .` 检查剩余 `TODO`、缺证或边界异常；\n"
        f"   - 依据 `../review.template.json` 在 `{work_dir}\\review.json` 填写分片评估（`verdict` 取 `合理` / `需拆分` / `需合并` / `需移动资产` / `待判断`），并在 `{work_dir}\\note.md` 记录完整执行体验、遇到的工具/边界问题与改进建议；\n"
        "   - `related_shards` 仅填本轮 `manifest.json.tasks` 中完整 ID，暂缓 ID 写进原因/手记；写好 review 后再跑 `status-local .`，确认 `review_errors=[]`；\n"
        f"   - 最后在 `{work_dir}` 执行正式提交：\n"
        f"     ```powershell\n     python -m plugins.db_kb.shard_assembly submit .\n     ```\n\n"
        f"### 4. {report}\n"
        f"请返回：`shard_id`、`submit .` 输出的 `revision` 与 `m3_preview` 摘要、最终工具调用次数与阅读字符数（`--metrics`）、以及 `note.md` 中的关键发现。"
    )


def _ordered_shards_for_dispatch(tasks_dict, selected_shards=None):
    selected = set(selected_shards) if selected_shards else None
    category_order = {"表与文本": 0, "表": 1, "管道与附带源表": 2, "管道与文本": 3, "管道": 4, "脚本与文档": 5, "脚本": 6, "文档": 7}
    items = [
        (sid, item) for sid, item in tasks_dict.items()
        if selected is None or sid in selected
    ]
    items.sort(key=lambda pair: (
        category_order.get(pair[1]["classification"]["category"], 99),
        pair[1]["classification"].get("primary_chars") or 0,
        pair[0],
    ))
    return items


def write_master_brief(pack, manifest, *, final_pack=None, batch_size=4, selected_shards=None):
    pack = Path(pack)
    target_pack = Path(final_pack).resolve() if final_pack is not None else pack.resolve()
    repo_root = Path(__file__).resolve().parents[2]
    bundle_dir = (target_pack / manifest["bundle"]).resolve()
    ordered = _ordered_shards_for_dispatch(manifest["tasks"], selected_shards=selected_shards)
    profile = manifest.get("execution_profile")
    serial = bool(profile and not profile["supports_subagents"])
    if serial:
        ordered = sorted(ordered)
    batch_size = 1 if serial else max(1, int(batch_size))

    batches = []
    shard_entries = {}
    for idx in range(0, len(ordered), batch_size):
        chunk = ordered[idx:idx + batch_size]
        batch_no = (idx // batch_size) + 1
        batch_sids = [sid for sid, _ in chunk]
        batches.append({
            "batch_index": batch_no,
            "label": f"Batch {batch_no} ({len(batch_sids)} shards)",
            "shard_ids": batch_sids,
            "total_primary_chars": sum((item["classification"].get("primary_chars") or 0) for _, item in chunk),
        })
        for sid, item in chunk:
            c = item["classification"]
            task_dir = target_pack / "tasks" / sid
            work_dir = task_dir / "work"
            prompt = build_subagent_prompt(target_pack, sid, item, execution_profile=profile)
            relative = Path("prompts") / (sid + ".md")
            if manifest.get("append"):
                relative = Path("tasks") / sid / "append_prompt.md"
                prompt += "\n本批已有节点与说明见 " + str(target_pack.parent / "matched_nodes.json")
            dest = pack / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(prompt, encoding="utf-8")
            shard_entries[sid] = {
                "shard_id": sid,
                "batch_index": batch_no,
                "category": c["category"],
                "owned_tables": item["owned_tables"],
                "classification": c,
                "paths": {
                    "task_dir": str(task_dir),
                    "work_dir": str(work_dir),
                    "enter_ps1": str(task_dir / "enter.ps1"),
                    "task_md": str(task_dir / "TASK.md"),
                    "handoff_md": str(target_pack / "HANDOFF.md"),
                    "work_return_json": str(work_dir / "return.json"),
                    "work_review_json": str(work_dir / "review.json"),
                    "work_note_md": str(work_dir / "note.md"),
                    "published_return_json": str(target_pack / "returns" / f"{sid}.json"),
                    "published_review_json": str(target_pack / "reviews" / f"{sid}.json"),
                    "published_note_md": str(target_pack / "notes" / f"{sid}.md"),
                },
                "prompt_file": str(target_pack / relative),
                "subagent_prompt": prompt,
            }

    coordinator_commands = {
        "status_validate": f'python -m plugins.db_kb.shard_assembly status "{target_pack}" --validate',
        "preview_assemble": f'python -m plugins.db_kb.shard_assembly assemble "{target_pack}" "{target_pack / "preview_m3"}" --preview',
        "final_assemble": f'python -m plugins.db_kb.shard_assembly assemble "{target_pack}" "{target_pack / "final_m3"}"',
        "refresh_brief": f'python "{repo_root / "scripts" / "setup_shard_dispatch.py"}" --refresh-pack "{target_pack}"',
    }
    prompts_payload = {
        "plan_id": manifest["plan_id"],
        "format": manifest["format"],
        "algorithm": manifest.get("algorithm"),
        "algorithm_version": manifest.get("algorithm_version"),
        "scope": manifest.get("scope", "all"),
        "active_shard_count": len(ordered),
        "total_pack_shard_count": len(manifest["tasks"]),
        "deferred_shard_count": len(manifest.get("deferred_shard_ids", [])),
        "batch_size": batch_size,
        "repo_root": str(repo_root),
        "bundle_dir": str(bundle_dir),
        "pack_dir": str(target_pack),
        "master_task_md": str(target_pack / "MASTER_TASK.md"),
        "tasks_md": str(target_pack / "TASKS.md"),
        "handoff_md": str(target_pack / "HANDOFF.md"),
        "coordinator_commands": coordinator_commands,
        "recommended_batches": batches,
        "shards": shard_entries,
    }
    if profile:
        prompts_payload["execution_profile"] = profile
    write_json(pack / "dispatch_prompts.json", prompts_payload)

    if profile:
        mode = "主代理串行" if serial else "允许子代理并行"
        instructions = ("主代理先向用户展示 TODO，再按顺序亲自完成每一片。每片提交后 inspect，按回执续做。"
                        if serial else
                        "主代理按 recommended_batches 分配独立分片，也可亲自处理。每片只指定一个执行者，"
                        "收齐报告后用 inspect 核对正式提交。")
        lines = [f"# {mode}", "", instructions,
                 "打开 [分片 TODO](TODO.md) 查看阅读批次。每批保存草稿和证据位置，再继续下一批。",
                 "在 dispatch_prompts.json 的 shards 中按编号取 prompt_file 或完整任务说明 subagent_prompt。",
                 "", "## 本次分片", ""]
        lines.extend(f"- [{sid}](tasks/{sid}/TASK.md)" for sid, _ in ordered)
        (pack / "MASTER_TASK.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return prompts_payload

    lines = [
        f"# DB-KB Stage-2 协调者总任务说明书（Master Dispatch Brief）",
        "",
        f"> **可直接将本文件（`{target_pack / 'MASTER_TASK.md'}`）交给并行主控 Session，由主控按批次启动子代理完成全量或指定分片加工。**",
        "",
        "## 1. 全局上下文与核心路径",
        "",
        f"- **计划标识 (`plan_id`)**：`{manifest['plan_id']}`",
        f"- **分片算法**：`{manifest.get('algorithm')}` v`{manifest.get('algorithm_version')}`（交付协议 `{manifest['format']}`）",
        f"- **派发范围 (`scope`)**：`{manifest.get('scope', 'all')}`（本说明书涵盖 **{len(ordered)}** 个分片 / 包内共 **{len(manifest['tasks'])}** 个派发分片，另有 **{len(manifest.get('deferred_shard_ids', []))}** 个暂缓分片记录于 `deferred_tasks.json`）",
        f"- **代码仓库根目录**：`{repo_root}`",
        f"- **冻结材料包 (`bundle`)**：`{bundle_dir}`",
        f"- **派发工作包 (`pack`)**：`{target_pack}`",
        f"- **分类汇总表**：`{target_pack / 'TASKS.md'}`",
        f"- **子代理通用手册**：`{target_pack / 'HANDOFF.md'}`",
        f"- **机读派发清单与全量 Prompt**：`{target_pack / 'dispatch_prompts.json'}`（含每个分片可直接下发的 `subagent_prompt` 字符串与预期产物路径）",
        "",
        "## 2. 协调者（Coordinator Session）标准编排流程",
        "",
        "### Step 1：盘点当前进度（支持断点续跑与跨平台混合下发）",
        "在启动任何子代理前，先在仓库根目录执行：",
        "```powershell",
        coordinator_commands["status_validate"],
        "```",
        "- 输出中 `status == \"valid\"` 的分片表示已完成正式交回并通过本地契约与证据回执校验，**无需重复派发**。",
        "- 仅对 `status == \"missing\"`（尚未交回）或 `status == \"invalid\"`（交回异常）的分片按下方批次并发启动子代理。",
        "",
        f"### Step 2：按批次并发派发子代理（推荐每批 {batch_size} 个）",
        "- 每个分片拥有完全隔离的工作目录 `<pack>/tasks/<shard_id>/work`、证据回执目录 `<pack>/reads/<shard_id>/` 与发布槽位 `<pack>/returns/<shard_id>.json`，不同分片子代理之间**零共享写状态**，可安全并行。",
        "- **获取子代理 Prompt 的两种方式**：",
        "  1. **机读直取（推荐）**：读取 `dispatch_prompts.json` 中 `shards[<shard_id>].subagent_prompt`，原样作为子代理任务说明下发；",
        "  2. **模板填充**：使用本文第 3 节的标准模板，填入对应 `<shard_id>` 路径后下发。",
        "",
        "### Step 3：分批验收与增量 M3 预览",
        "每批子代理报告完成后，协调者执行：",
        "```powershell",
        coordinator_commands["status_validate"],
        coordinator_commands["preview_assemble"],
        "```",
        "- 核对 `returns/<shard_id>.json` 已生成且 `status == \"valid\"`；",
        "- 查看子代理同步发布的 `reviews/<shard_id>.json`（分片边界合理性反馈）与 `notes/<shard_id>.md`（过程体验与遗留问题）。",
        "",
        "### Step 4：全量收口与正式 M3 汇编",
        "当全部派发分片均达到 `valid` 后，执行正式汇编：",
        "```powershell",
        coordinator_commands["final_assemble"],
        "```",
        "",
        "## 3. 子代理标准任务说明模板（单分片通用）",
        "",
        "若手动或通过脚本构造子代理 Prompt，请向每个子代理提供以下说明（将其中的 `<SHARD_ID>` 替换为实际分片 ID）：",
        "",
        "```markdown",
        "你是本片执行者，负责独立完成分片 `<SHARD_ID>`。",
        "",
        "1. 每个新 PowerShell 会话首条命令必须先执行：",
        f"   . '{target_pack}\\tasks\\<SHARD_ID>\\enter.ps1'",
        f"   该命令会将工作目录切到 `{target_pack}\\tasks\\<SHARD_ID>\\work` 并配好环境变量。严禁修改其他分片目录或仓库源码。",
        f"2. 先阅读 `../TASK.md`（即 `{target_pack}\\tasks\\<SHARD_ID>\\TASK.md`）与 `../../../HANDOFF.md`（即 `{target_pack}\\HANDOFF.md`）。",
        "3. 严格按四步 SOP 推进：",
        "   - Step 1：用 `--tier primary` 查必读清单，用 `--topology` 看宏观图，用 `--pipeline NODE_ID --todo-only` 看管道内待填步骤；",
        "   - Step 2：用 `--read-required UNIT_ID` 读取必读证据并获取回执，按需用 `--read-step` / `--read-edge` / `--read-range`；",
        "   - Step 3：用 `--skeleton NODE_ID|EDGE_ID|LOCAL_ID`、`--table SCHEMA.TABLE`、`--sql UNIT_ID` 核对字段与结构；",
        "   - Step 4：用 `python -m plugins.db_kb.shard_work update-return . delta.json` 分批合并草稿，用 `status-local .` 自检缺项，写好 `review.json` 与 `note.md` 后执行 `python -m plugins.db_kb.shard_assembly submit .` 正式发布。",
        "4. 完成后向协调者报告：`shard_id`、`submit .` 返回的 `revision` 与 `m3_preview` 摘要、`--metrics` 阅读统计、以及 `note.md` 中的关键问题。",
        "```",
        "",
        "## 4. 推荐并发批次与全量分片派发明细表",
        "",
        "| 批次 | 分片 ID (`shard_id`) | 分类 | 主责资产拆解 | 主责表示例 / 管道 | 必读 / 按需字符 | 任务书 (`TASK.md`) | 工作目录 (`work`) | 预期正式回传 (`returns`) |",
        "| :---: | --- | --- | --- | --- | ---: | --- | --- | --- |",
    ]
    for sid, item in ordered:
        entry = shard_entries[sid]
        c = item["classification"]
        examples = "、".join(item["owned_tables"][:2] or c.get("owned_pipeline_titles", [])[:2]) or "—"
        budget = ("旧计划" if c.get("primary_chars") is None else
                  f"{c['primary_chars']:,} / {c.get('on_demand_chars', 0):,}")
        lines.append(
            f"| Batch {entry['batch_index']} | `{sid}` | {c['category']} | {_asset_breakdown_text(c)} | {examples} | {budget} | "
            f"[TASK.md](tasks/{sid}/TASK.md) | `tasks/{sid}/work` | `returns/{sid}.json` |"
        )
    lines.extend([
        "",
        "## 5. 批次速查表（按 Batch 分组）",
        "",
    ])
    for b in batches:
        sids_inline = "、".join(f"`{s}`" for s in b["shard_ids"])
        lines.append(f"- **{b['label']}**（必读合计 `{b['total_primary_chars']:,}` chars）：{sids_inline}")
    (pack / "MASTER_TASK.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return prompts_payload


def refresh_master_brief(pack, *, batch_size=4, selected_shards=None):
    pack, manifest, bundle, plan = pack_input(pack)
    # Packs created before profiles were stored in the manifest still carry their workspace receipt.
    receipt_path = pack.parent / "workspace.json"
    if "execution_profile" not in manifest and receipt_path.is_file():
        receipt = read_json(receipt_path)
        if receipt.get("plan_id") == manifest["plan_id"]:
            manifest = {**manifest, "execution_profile": receipt.get("execution_profile"),
                        "append": receipt.get("mode") == "append"}
    guide = Path(__file__).with_name("shard_handoff.md")
    (pack / "HANDOFF.md").write_bytes(guide.read_bytes())
    for sid in manifest["tasks"]:
        slot = pack / "tasks" / sid
        if slot.is_dir():
            write_enter_ps1(slot)
            item = manifest["tasks"][sid]
            write_task_brief(slot, pack, sid, item["classification"], item["owned_tables"],
                             delivery_format=manifest["format"], execution_profile=manifest.get("execution_profile"))
    write_task_index(pack, manifest)
    payload = write_master_brief(pack, manifest, final_pack=pack, batch_size=batch_size, selected_shards=selected_shards)
    return {
        "pack": str(pack),
        "plan_id": manifest["plan_id"],
        "active_shard_count": payload["active_shard_count"],
        "batch_count": len(payload["recommended_batches"]),
        "master_task_md": str(pack / "MASTER_TASK.md"),
        "dispatch_prompts_json": str(pack / "dispatch_prompts.json"),
        "tasks_md": str(pack / "TASKS.md"),
    }


def pack_input(pack):
    pack = Path(pack).resolve()
    manifest = read_json(pack / "manifest.json")
    if manifest["format"] not in SUPPORTED_VERSIONS:
        raise ValueError("Unsupported pack format")
    bundle = (pack / manifest["bundle"]).resolve()
    separate(pack, bundle)
    plan = read_json(bundle / "processing_plan.json")
    if plan["plan_id"] != manifest["plan_id"] or plan['plan_id'] != compute_plan_id(plan):
        raise ValueError("Pack and plan identity differ")
    if ((delivery_version(plan) == VERSION) != (manifest["format"] == VERSION)):
        raise ValueError("Pack format differs from frozen plan version")
    expected = dispatch_tasks(plan, manifest.get("scope", "all"))
    deferred = sorted({task["shard_id"] for task in plan["tasks"]} - expected.keys())
    if manifest["tasks"].keys() != expected.keys() or manifest.get("deferred_shard_ids", []) != deferred:
        raise ValueError("Pack task selection differs from frozen dispatch scope")
    return pack, manifest, bundle, plan


def serve_units(pack, sid, ids, *, page=None):
    from .shard_reads import record_read_event

    pack, manifest, bundle, plan = pack_input(pack)
    if sid not in manifest["tasks"]:
        raise ValueError(f"Unknown shard {sid}")
    context = read_json(contained(pack, f"tasks/{sid}/context.json"))
    if canonical_hash(context) != manifest["tasks"][sid]["context_hash"]:
        raise ValueError("Task context changed")
    catalog = contained(bundle, plan["candidate_catalog"])
    served = []
    for uid in ids:
        if uid not in context["evidence"]:
            raise ValueError(f"Unit outside shard evidence scope: {uid}")
        meta = context["evidence"][uid]
        data = contained(catalog, meta["text_path"]).read_bytes()
        if (hashlib.sha256(data).hexdigest() != meta["text_sha256"]
                or file_hash(contained(catalog, meta["snapshot_path"])) != meta["sha256"]):
            raise ValueError(f"Frozen evidence changed: {uid}")
        text = data.decode("utf-8")
        pages = max(1, (len(text) + 11999) // 12000)
        if page is not None:
            if not 1 <= page <= pages:
                raise ValueError(f"Page outside evidence unit {uid} (1..{pages})")
            text = text[(page - 1) * 12000:page * 12000]
        served.append({"unit_id": uid, "original_paths": meta["rel_paths"], "locator": meta["locator"],
                       "page": page, "pages": pages, "text": text})
    for item in served:
        uid = item["unit_id"]
        receipt = {"plan_id": plan["plan_id"], "unit_id": uid, "text_sha256": context["evidence"][uid]["text_sha256"]}
        if page is not None:
            folder = contained(pack, f"reads/{sid}/pages/{uid}")
            start = (page - 1) * 12000
            write_json(folder / f"{page}.json", {**receipt, "char_range": [start, start + len(item["text"])]})
            if any(not (folder / f"{n}.json").exists() for n in range(1, item["pages"] + 1)):
                continue
            length = context["evidence"][uid]["char_count"]
            for n in range(1, item["pages"] + 1):
                lo = (n - 1) * 12000
                expected = {**receipt, "char_range": [lo, min(n * 12000, length)]}
                recorded = read_json(folder / f"{n}.json")
                if recorded != expected and not (manifest["format"] == "shard-delivery/1" and recorded == receipt):
                    raise ValueError(f"Invalid previously read page {n} for {uid}")
        write_json(contained(pack, f"reads/{sid}/{uid}.json"), receipt)
    record_read_event(pack, sid, plan["plan_id"], served, mode="page" if page is not None else "whole")
    return served
