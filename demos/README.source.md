# v0.2 合成只读知识资产 Demo

本目录用于验证 v0.2 三类核心资产契约：数据对象节点、对象关系边和独立文本资产。全部材料、表名、业务规则、脚本和统计窗口均为**人工编写的虚构内容**，不来自使用者私有材料，也没有复制任何真实交接材料；没有调用真实 LLM，也没有连接或执行任何 SQL。

## 目录边界

权威资产（手工维护，只读加载）：

- `materials/`：合成输入材料副本。`materials/copies/handover.md` 与 `materials/handover.md` 字节相同，用于验证重复出现位置。
- `kb/kb.yaml`：知识库身份、资产格式版本和业务域。
- `kb/graph/nodes.yaml`、`kb/graph/edges.yaml`：节点、字段和关系边。
- `kb/texts/`：指标、脚本章节、问题、验收和独立文本。
- `kb/scripts/`：脚本原生命名版本代码。
- `kb/sources/packages.yaml`、`kb/sources/snapshots/`：来源包、快照、内容版本和出现位置。SHA-256 均由最终文件的 LF 字节计算。
- `.gitattributes`：固定本目录使用 LF，避免 Git 检出时改变来源指纹、脚本哈希或派生视图字节。

派生视图（不手工修改，可由权威资产重新生成）：

- `kb/INDEX.md`
- `kb/views/domains/`、`kb/views/objects/`、`kb/views/issues.md`
- `kb/checks/acceptance.md`、`kb/checks/report.md`

生成命令：

```bash
python -c "from pathlib import Path; from plugins.db_kb.asset_loader import load_knowledge_assets; from plugins.db_kb.asset_views import write_asset_views; write_asset_views(load_knowledge_assets(Path('docs/examples/material_driven_kb_v2/kb')))"
```

加载器只读取权威资产；只有上述显式命令会写派生视图。前端和 Agent 工具都读取同一份内存资产，不另存展示数据。

## 已覆盖的结构场景

- 三个表节点：`ops.shipment`（`stage: upstream`, `basis: direct`）、`ops.warehouse_calendar`（`stage: reference`, `basis: inferred`）、`ops.daily_dispatch`（`stage: result`, `basis: verified`）。`ops.shipment` 只保留一个节点记录，同时属于 `dispatch` 与 `warehouse`；全库或 `dispatch` 视图下通过有向血缘 DAG 图拓扑排序定序，`warehouse` 单域视图下无血缘边时回退按 `position.stage` 位置定位。
- 两条共享 `transformation_id=rebuild-daily` 的血缘边（分别标注 `basis: direct` 与 `basis: verified`），以及一条基数为 `unknown`、可靠性为 `inferred`（`basis_detail: inferred_from_join`）的关联边。
- 指标文本 `dispatch_count` 保留两条分别有证据的结论：交接说明要求 `SENT+RETURNED`，v1/v2 脚本仅统计 `SENT`；冲突由 `count_conflict` 问题文本承载，并挂载到节点字段与血缘边。
- 独立文本 `warehouse_note` 没有图链接，仍可通过全局文本检索与大屏底部文本栏发现。
- `rebuild_daily` 与 `probe_status` 脚本资产带原生 SQL 版本；v1 只读取 `ops.shipment`，v2 增加 `ops.warehouse_calendar`；全部版本状态为 `unexecuted`，支持在大屏检查器中直接预览原生 SQL 代码。
- 来源快照 s1/s2、重复 handover 出现位置、未知时区问题和合成材料派生的验收文本。
- 一个有命名空间的合成使用统计扩展，带统计窗口和来源，只作观察数据，不作为证据或核验结论。

## 四条追踪路径

1. **结论 → 证据**：`dispatch_count` 的 `claim_rebuild_v1_sent_only` 指向 `src_rebuild_v1` 第 13 行；`claim_handover_sent_returned` 指向 `src_handover` 第 6 行。
2. **输出表 → 上游关系 → 脚本版本**：`node_daily_dispatch` 通过 `edge_shipment_daily_dispatch` 和 `edge_calendar_daily_dispatch` 追溯两个输入，再进入 `rebuild_daily` 的 `rebuild_v1`/`rebuild_v2`；两个版本均为 `unexecuted`。
3. **文本 → 节点/边**：`dispatch_count`、`count_conflict` 和 `timezone_unknown` 挂载到节点、字段、边或转换；`warehouse_note` 未挂载但可被检索。
4. **来源变化 → 受影响资产**：`src_rebuild_v2` 通过 `supersedes=src_rebuild_v1` 列出受影响节点、边和文本，`automatic_review_update` 恒为 `false`，不自动改写知识。

## 离线验证

聚焦回归（零真实 LLM 调用、零外部网络、零 SQL 执行）：

```bash
python -m pytest tests/test_db_kb_asset_workspace.py tests/test_db_kb_asset_routes.py tests/test_host_and_plugin.py -q
```

全量回归：

```bash
python -m pytest tests/ -q
```

派生视图一致性：

```bash
python -c "from pathlib import Path; from plugins.db_kb.asset_loader import load_knowledge_assets; from plugins.db_kb.asset_views import render_asset_views; root=Path('docs/examples/material_driven_kb_v2/kb'); pages=render_asset_views(load_knowledge_assets(root)); stale=[p for p,c in pages.items() if (root/p).read_text(encoding='utf-8') != c]; print('Derived views: OK' if not stale else stale); raise SystemExit(bool(stale))"
```

2026-10-24 实测：聚焦回归 `103 passed`，全量回归 `106 passed`；派生视图一致。

## 未覆盖范围

本 Demo 不处理真实材料，不执行脚本，不验证生产连接、时区、调度或权限，也不提供资产编辑与自动建库。真实材料的盘点、语义抽取、冲突裁决和增量加工仍属于后续阶段。
