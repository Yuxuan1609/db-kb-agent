# Object: ops.shipment

## 1. Identity & Logical Variants

ID: `node_shipment` · Type: `table` · Basis: `direct`

Title: 发运单明细表

Domains: [dispatch](../domains/dispatch.md), [warehouse](../domains/warehouse.md)

Schemas: ops

## 2. Business Definition & Rules

记录仓库发运作业明细流水，每条记录对应一张发运单，覆盖待发运、已发运、已退回及已取消全生命周期状态。

Effect outlook: {"text":"作为日报重算链路的唯一事实源表，其 status 过滤口径与 shipped_at 时区转换直接决定下游日报发运量统计准确性。","basis":"inferred"}

## 3. Upstream & Downstream Lineage

### Upstream inputs


### Downstream outputs

- [ops.daily_dispatch](node_daily_dispatch.md) — [edge_shipment_daily_dispatch](../relations.md#edge_shipment_daily_dispatch): 按发运日与仓库汇总发运单写入日报结果表 [direct]
  - Scripts: [rebuild_daily](../../texts/rebuild_daily.md)

### Associations

- [ops.warehouse_calendar](node_warehouse_calendar.md) — [edge_shipment_calendar](../relations.md#edge_shipment_calendar): 仅由 v2 脚本中的 JOIN 推断仓库与发运日期关联，基数未知 [inferred]
  - Join keys: ["node_shipment.warehouse_id","node_warehouse_calendar.warehouse_id"]

## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| shipment_id | BIGINT | 发运单全局唯一主键，明细去重与单据粒度聚合基准。 · {"nullable":false} | verified |
| warehouse_id | VARCHAR(32) | 逻辑外键关联 ops.warehouse_calendar.warehouse_id，常规按仓汇总分组维。 · {"nullable":false} | direct |
| shipped_at | TIMESTAMP | 常规按日截断统计发运日期，待发运/已取消状态下可能为空，加工时需过滤非空值。 · {"nullable":true,"timezone":"unknown"} | pending |
| status | VARCHAR(20) | PENDING=待发运; SENT=已发运; RETURNED=已退回; CANCELLED=已取消；常规有效发运过滤条件字段；短 SQL 过滤由大模型按确认口径动态生成，长 SQL 逻辑真源见 rebuild_daily。；业务口径与脚本统计口径存在冲突，见 count_conflict。 · {"nullable":false} | conflict |


## 5. Linked Scripts, Claims & Source Provenance

### script

- [发运状态探查脚本](../../texts/probe_status.md) (`probe_status`) — # 发运状态探查脚本 按发运时间范围统计各状态数量，用于核对统计口径。脚本只进入知识库，未连接数据库，未执行。 观察结果只代表查询输出，不自动证明业务含义；时区与执行权限仍然未知。

### issue

- [发运量是否包含 RETURNED 的口径冲突](../../texts/count_conflict.md) (`count_conflict`) — # 发运量是否包含 RETURNED 的口径冲突 ## 双方说法 - 业务交接说明：发运量包含 SENT 和 RETURNED。 - 维护脚本 v1/v2：只统计 `status = 'SENT'`…
- [发运日期的时区与调度时点未说明](../../texts/timezone_unknown.md) (`timezone_unknown`) — # 发运日期的时区与调度时点未说明 `shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。 缺少这些…
- [发运日期的时区与调度时点未说明](../../texts/timezone_unknown.md) (`timezone_unknown`) — # 发运日期的时区与调度时点未说明 `shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。 缺少这些…

### metric

- [发运量口径](../../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…

### Claims

- `count_conflict/conflict_business_scope` [direct]: 交接说明要求发运量包含 SENT 和 RETURNED。
- `count_conflict/conflict_code_scope` [direct]: 维护脚本 v1 与 v2 都只统计 SENT。
- `dispatch_count/claim_handover_sent_returned` [direct]: 交接说明要求发运量包含 SENT 与 RETURNED 两类订单。
- `dispatch_count/claim_rebuild_v1_sent_only` [direct]: rebuild_snapshot_v1.sql 的统计条件为 status = 'SENT'，未包含 RETURNED。
- `dispatch_count/claim_rebuild_v2_sent_only` [direct]: rebuild_snapshot_v2.sql 增加仓库日历输入，但统计条件仍为 s.status = 'SENT'。
- `timezone_unknown/timezone_missing` [direct]: 材料只说明每天 09:00 更新前一日日报，未提供调度配置或执行日志。
- `timezone_unknown/timezone_scope_missing` [direct]: 材料明确说明日期所属时区、生产连接和运行权限未提供。

### Provenance summary

1 evidence references across 1 source versions.

- `src_schema` [original] materials/schema.sql · lines [[2,8]]
