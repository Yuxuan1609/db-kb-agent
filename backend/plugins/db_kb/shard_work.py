"""Worker-local scratch space and versioned publication to a fixed dispatch slot."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from shutil import copyfile

from .clustering_lab.contracts import contained, write_json
from .processing_contracts import canonical_hash


def _ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def write_enter_ps1(folder):
    repo = Path(__file__).resolve().parents[2]
    (folder / "enter.ps1").write_text(
        "$env:DBKB_SHARD = Split-Path -Leaf $PSScriptRoot\n"
        "$env:DBKB_PACK = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)\n"
        "Set-Location -LiteralPath (Join-Path $PSScriptRoot 'work')\n"
        "$env:TEMP = (Resolve-Path -LiteralPath './tmp').Path\n"
        "$env:TMP = $env:TEMP\n$env:TMPDIR = $env:TEMP\n"
        "$env:PYTHONIOENCODING = 'utf-8'\n"
        "$env:PYTHONUTF8 = '1'\n"
        "$OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"
        "try { [Console]::InputEncoding = $OutputEncoding; [Console]::OutputEncoding = $OutputEncoding } catch {}\n"
        "$PSDefaultParameterValues['*:Encoding'] = 'utf8'\n"
        f"$env:PYTHONPATH = {_ps_literal(repo)} + [IO.Path]::PathSeparator + $env:PYTHONPATH\n",
        encoding="utf-8-sig")


WINDOW_READ_COMMAND = ("python -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD "
                       "--read-manifest ../reading/0001.json --compact-text")


def write_workspace(folder, output, sid, classification, owned_tables, *, delivery_format='shard-delivery/3', execution_profile=None):
    work = folder / "work"
    (work / "tmp").mkdir(parents=True)
    copyfile(folder / "return.template.json", work / "return.json")
    write_enter_ps1(folder)
    write_task_brief(folder, output, sid, classification, owned_tables, delivery_format=delivery_format,
                     execution_profile=execution_profile)


def write_task_brief(folder, output, sid, classification, owned_tables, *, delivery_format, execution_profile=None):
    enter = _ps_literal(output / "tasks" / sid / "enter.ps1")
    producer_kinds = ('external_platform、manual_table_init、manual_data_transport、manual_runtime_param'
                      if delivery_format == 'shard-delivery/3' else 'external_platform、manual_configuration')
    read_command = ('python -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD --read-required UNIT_ID'
                    if delivery_format == 'shard-delivery/3' else
                    'python -m plugins.db_kb.shard_assembly read $env:DBKB_PACK $env:DBKB_SHARD UNIT_ID')
    reading = "2. **原文优先必读取证**：用 `--read-required UNIT_ID` 读取清单中的区间并获得证据回执（同族脚本基线在同一分片内只自动展开一次；固定值采样或版本差异单元读齐 `required_ranges` 后即可直接引用整条单元或对应语句区间）。需要核对细节时，可用 `--read-step STEP_ID`、`--read-edge EDGE_ID` 或 `--read-range UNIT_ID START END`。\n"
    title = "分片任务"
    if execution_profile:
        title = "分片执行任务" if execution_profile["supports_subagents"] else "主代理串行任务"
        reading = "2. 打开包内 TODO.md，只读本片列出的批次。每批保存草稿和证据位置，再读下一批。下方以第一批为例。\n"
        read_command = WINDOW_READ_COMMAND
    examples = owned_tables[:4] or classification.get("owned_pipeline_titles", [])[:4]
    breakdown = (
        f"（核心物理表 {classification.get('core_physical_tables', 0)}、核心管道 {classification.get('core_pipelines', 0)}、"
        f"附带源表 {classification.get('attached_source_tables', 0)}"
        f"［实证读取归属 {classification.get('proven_attached_tables', 0)} / 维护兜底 {classification.get('fallback_attached_tables', 0)}］）"
        if "core_physical_tables" in classification else ""
    )
    (folder / "TASK.md").write_text(
        f"# {title} {sid}\n\n"
        f"你负责本片的局部流向图、边界和文档断言。你的工作目录是 `{output / 'tasks' / sid / 'work'}`。"
        "自编脚本和草稿都留在本片 work 中。每个新 PowerShell 进程先执行下行；它会设置本片工作目录、临时目录和 Python 环境。\n\n"
        f"```powershell\n. {enter}\n```\n\n"
        f"本片负责 {classification['owned_tables']} 张物理表、{classification.get('owned_pipelines', 0)} 个管道{breakdown}、{classification['owned_edges']} 条外层边、"
        f"{classification['owned_texts']} 项文本（含 {classification['owned_scripts']} 个脚本资产）。"
        f"主责表示例/管道：{'、'.join(examples) or '无'}。从 work 阅读 `../../../HANDOFF.md`。\n\n"
        "推荐四步 SOP：\n"
        "1. **宏观拓扑与主责定位**：先用 `--tier primary` 列出必读清单，用 `--topology` 查看外层图，用 `--pipeline NODE_ID --todo-only` 直达管道内需填报语义的步骤（`table_instance` 与结构步骤保留程序生成的 `observed` 回执，无需重复重写）。\n"
        f"{reading}"
        "3. **字段骨架与局部步骤核对**：用 `--skeleton NODE_ID|EDGE_ID|LOCAL_ID|TEXT_ID` 查看物理表字段、主责边字段映射候选、管道步骤映射候选或文本槽位说明；用 `--table 限定表名` 查看物理表字段、同组副本与 `code_ledger_actions` 摘要（注意独立只读 `SELECT` 与 Python/文档读写不在 `code_ledger` 中）；`--sql UNIT_ID` 查看轻量结构摘要。\n"
        "4. **分批填报、早失败自检与提交**：用 `python -m plugins.db_kb.shard_work update-return . delta.json` 分批合并草稿（非法字段 ID、非法结构或未读证据会立即拦截且不破坏原稿），再用 `status-local .` 查看剩余缺项与校验状态，收口后执行 `submit .`。\n\n"
        "```powershell\npython -m plugins.db_kb.shard_materials $env:DBKB_PACK $env:DBKB_SHARD --tier primary\n"
        f"{read_command}\n```\n\n"
        "填写当前目录已有的 `return.json`，保留本片身份和全部回执行。正式语义只填主责资产。"
        "先读 HANDOFF.md 的“交付字段与 review 引用”：节点整体说明用 `business_definition`，"
        "局部步骤才用 `summary`；边基数用 `1:1/1:N/N:1/N:M/unknown`；顶层证据写回执 `evidence`。"
        "只读且未查看的行填 `readonly_unchecked`，主责缺证填 `insufficient`。对冻结边有异议时填 "
        "`disputed` 并给出已读证据及理由。部分已读正文用 `{unit_id,char_range:[start,end]}` 引用，"
        "字符区间从 0 起、右端不含。初始化样本只能支撑结构说明，具体枚举值另查原件。"
        "主责文本行 `texts[].semantic` 仅填 `title`、`body`、`basis`；具体的文档/脚本断言与 `links` 统一填在顶层 `documents[]`。"
        "文档 links[].role 限 describes/constrains/exemplifies/supersedes；字段挂载选 target_type=field，"
        "以 --skeleton NODE_ID 返回的登记字段构造 node_id#field.field_id。"
        "边 `join_keys` 支持两端同名字段名、单端独有字段名或 `node_id.field_id` / `{node_id: field_id}`。"
        "管道的整体说明填 nodes，局部步骤填 pipeline_details；table_instance 和管道连接保留程序生成的结构回执，"
        "不强制逐项重写语义。外部平台或人工操作的边界填 `external_source`，附已读证据、"
        f"`producer_name` 和 `producer_kind`/`action`（{producer_kinds}），可填 `step_id`、`affected_node_id`、`scope`、"
        "`original_name`（未入库临时表），并允许与同表的 SQL 读写步骤共存。"
        "跨片的已知表用 `expected_upstream_id` 指向其冻结节点。\n\n"
        "可在本目录另写 `note.md`（自然文本），或依据 `../review.template.json` 写 `review.json`（分片反馈）。"
        "`related_shards` 仅填本轮 `manifest.json.tasks` 的完整 ID；暂缓片写入原因或手记，不放进该列表。"
        "写好 review 后再次运行 `status-local .` 检查 `review_errors`。"
        "完成后在本片 work 目录执行下行，校验、M3 预览和交回均由同一命令完成。\n\n"
        "可先用 `python -m plugins.db_kb.shard_work update-return . delta.json` 按 ID 合并局部草稿，"
        "再用 `python -m plugins.db_kb.shard_work status-local .` 查看缺项、缺证和质量提示。"
        "失败不会覆盖已有草稿，也不会发布正式回传。\n\n"
        "```powershell\npython -m plugins.db_kb.shard_assembly submit .\n```\n\n"
        "请向协调者报告 shard_id、提交返回的 revision、异常数及仍待核实的问题。"
        "如需替换已交回内容，核对旧指纹后对同一命令加 `--replaces 旧指纹`。\n",
        encoding="utf-8")


@contextmanager
def _slot_lock(path):
    """Use an OS lock so a terminated submitting process does not block a retry."""
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Another submission is using this shard slot; retry") from exc
        yield
        # Closing the file also releases the lock on failure.


def _archive(history, digest, value):
    path = contained(history, f"{digest}.json")
    if not path.exists():
        write_json(path, value)
    elif canonical_hash(json.loads(path.read_text(encoding="utf-8-sig"))) != digest:
        raise ValueError(f"Revision archive is inconsistent: {digest}")


def publish_reply(pack, sid, reply, replaces):
    """Publish the already validated value. All publication paths derive from the slot."""
    slot = contained(pack, f"tasks/{sid}")
    history = contained(slot, "revisions")
    history.mkdir(exist_ok=True)
    digest = canonical_hash(reply)
    dest = contained(pack, f"returns/{sid}.json")
    with _slot_lock(contained(history, ".lock")):
        previous = None
        if dest.exists():
            old = json.loads(dest.read_text(encoding="utf-8-sig"))
            previous = canonical_hash(old)
        if previous != digest and replaces != previous:
            if previous is None:
                raise ValueError("No earlier revision exists; omit --replaces")
            raise ValueError(f"Return revision changed; expected --replaces {previous}")
        if previous is not None:
            _archive(history, previous, old)
        if previous != digest:
            _archive(history, digest, reply)
            write_json(dest, reply)
    return digest


def main():
    import argparse
    from .shard_drafts import status_local, update_return

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    update = commands.add_parser('update-return', help='Merge a partial draft by frozen identities')
    update.add_argument('work', type=Path)
    update.add_argument('delta', type=Path)
    status = commands.add_parser('status-local', help='Inspect the local draft without publishing it')
    status.add_argument('work', type=Path)
    args = parser.parse_args()
    try:
        result = (update_return(args.work, json.loads(args.delta.read_text(encoding='utf-8-sig')))
                  if args.command == 'update-return' else status_local(args.work))
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
