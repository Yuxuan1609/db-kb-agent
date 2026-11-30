# Object: ops.warehouse_calendar

## 1. Identity & Logical Variants

ID: `node_warehouse_calendar` · Type: `table` · Basis: `inferred`

Title: 仓库工作日历表

Domains: [dispatch](../domains/dispatch.md)

Schemas: ops

## 2. Business Definition & Rules

维护各仓库自然日维度的营业与工作日标记，供发运日报与履约时效加工过滤非工作日使用。

Effect outlook: {"text":"仅在 v2 重算脚本中参与 INNER JOIN 过滤，若某仓库缺失日历配置将导致对应日期发运数据在日报中被静默剔除。","basis":"inferred"}

## 3. Upstream & Downstream Lineage

### Upstream inputs


### Downstream outputs

- [ops.daily_dispatch](node_daily_dispatch.md) — [edge_calendar_daily_dispatch](../relations.md#edge_calendar_daily_dispatch): v2 脚本关联仓库日历过滤工作日后汇总写入日报结果表 [verified]
  - Scripts: [rebuild_daily](../../texts/rebuild_daily.md)

### Associations

- [ops.shipment](node_shipment.md) — [edge_shipment_calendar](../relations.md#edge_shipment_calendar): 仅由 v2 脚本中的 JOIN 推断仓库与发运日期关联，基数未知 [inferred]
  - Join keys: ["node_shipment.warehouse_id","node_warehouse_calendar.warehouse_id"]

## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| calendar_day | DATE | 自然日主键之一，常与发运单 shipped_at 日期截断结果做等值关联。 · {"nullable":false} | direct |
| warehouse_id | VARCHAR(32) | 仓库编码联合主键，与业务事实表 warehouse_id 关联。 · {"nullable":false} | direct |
| is_workday | BOOLEAN | 工作日过滤标识，v2 日报重算常规条件要求仅保留工作日记录。 · {"nullable":false} | inferred |


## 5. Linked Scripts, Claims & Source Provenance

### Provenance summary

1 evidence references across 1 source versions.

- `src_schema` [original] materials/schema.sql · lines [[10,15]]
