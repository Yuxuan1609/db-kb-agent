---
text_id: rebuild_daily
kind: script
title: 发运日报重算脚本
domain_ids: [dispatch, warehouse]
links:
  - {target_type: node, target_id: node_daily_dispatch, role: describes}
  - {target_type: edge, target_id: edge_shipment_daily_dispatch, role: describes}
  - {target_type: edge, target_id: edge_calendar_daily_dispatch, role: describes}
  - {target_type: transformation, target_id: rebuild-daily, role: describes}
script_versions:
  - version_id: rebuild_v1
    code_path: scripts/rebuild_daily/v1.sql
    content_sha256: 741bd373234a75fa74d79a8d3ec6602fb6da4bd061386914176be213ec62c77c
    language: sql
    dialect: postgresql
    validation:
      status: unexecuted
      detail: 未连接数据库，未执行；仅作结构演示。
    evidence:
      - {source_version_id: src_rebuild_v1, locator: {lines: [1, 14]}}
  - version_id: rebuild_v2
    code_path: scripts/rebuild_daily/v2.sql
    content_sha256: 5f147072e9e4f3c848d0da7b9efca31ffb4f2942d29edc9aa5125636353f0d83
    language: sql
    dialect: postgresql
    supersedes: rebuild_v1
    validation:
      status: unexecuted
      detail: 未连接数据库，未执行；v2 增加仓库日历输入。
    evidence:
      - {source_version_id: src_rebuild_v2, locator: {lines: [1, 18]}}
---
# 发运日报重算脚本

## 用途

删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。

## 版本差异

- `rebuild_v1`：只读取 `ops.shipment`，统计 `status = 'SENT'`。
- `rebuild_v2`：增加 `ops.warehouse_calendar` 作为输入，并要求目标日为工作日，仍只统计 `SENT`。

两个版本均为 `unexecuted`，尚未做静态检查、样例验证或目标环境验证。
