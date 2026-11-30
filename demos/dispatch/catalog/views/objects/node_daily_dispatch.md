# Object: ops.daily_dispatch

## 1. Identity & Logical Variants

ID: `node_daily_dispatch` · Type: `table` · Basis: `verified`

Title: 仓库发运日报结果表

Domains: [dispatch](../domains/dispatch.md)

Schemas: ops

## 2. Business Definition & Rules

按统计日期与仓库维度汇总的发运单量日报结果表，支撑仓储运营日常监控看板。

Effect outlook: {"text":"直接面向管理看板展示；受上游 rebuild_daily v1/v2 脚本切换影响，历史重算前后发运量存在口径跳变风险。","basis":"verified"}

## 3. Upstream & Downstream Lineage

### Upstream inputs

- [ops.warehouse_calendar](node_warehouse_calendar.md) — [edge_calendar_daily_dispatch](../relations.md#edge_calendar_daily_dispatch): v2 脚本关联仓库日历过滤工作日后汇总写入日报结果表 [verified]
  - Scripts: [rebuild_daily](../../texts/rebuild_daily.md)
- [ops.shipment](node_shipment.md) — [edge_shipment_daily_dispatch](../relations.md#edge_shipment_daily_dispatch): 按发运日与仓库汇总发运单写入日报结果表 [direct]
  - Scripts: [rebuild_daily](../../texts/rebuild_daily.md)

### Downstream outputs


### Associations


## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| snapshot_day | DATE | 日报统计日期分区键，常规查询需指定日期范围。 · {"nullable":false} | direct |
| warehouse_id | VARCHAR(32) | Unknown; definition not supplied · {"nullable":false} | direct |
| dispatch_count | BIGINT | 核心产出指标（当日有效发运单数），具体包含/剔除状态取决于最终裁定的业务口径。 · {"nullable":false} | conflict |


## 5. Linked Scripts, Claims & Source Provenance

### script

- [发运日报重算脚本](../../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…

### issue

- [发运日期的时区与调度时点未说明](../../texts/timezone_unknown.md) (`timezone_unknown`) — # 发运日期的时区与调度时点未说明 `shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。 缺少这些…

### metric

- [发运量口径](../../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…

### Claims

- `dispatch_count/claim_handover_sent_returned` [direct]: 交接说明要求发运量包含 SENT 与 RETURNED 两类订单。
- `dispatch_count/claim_rebuild_v1_sent_only` [direct]: rebuild_snapshot_v1.sql 的统计条件为 status = 'SENT'，未包含 RETURNED。
- `dispatch_count/claim_rebuild_v2_sent_only` [direct]: rebuild_snapshot_v2.sql 增加仓库日历输入，但统计条件仍为 s.status = 'SENT'。
- `timezone_unknown/timezone_missing` [direct]: 材料只说明每天 09:00 更新前一日日报，未提供调度配置或执行日志。
- `timezone_unknown/timezone_scope_missing` [direct]: 材料明确说明日期所属时区、生产连接和运行权限未提供。

### Provenance summary

1 evidence references across 1 source versions.

- `src_schema` [original] materials/schema.sql · lines [[17,22]]
