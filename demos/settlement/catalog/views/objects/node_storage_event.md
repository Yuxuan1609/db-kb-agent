# Object: billing.storage_event

## 1. Identity & Logical Variants

ID: `node_storage_event` · Type: `table` · Basis: `direct`

Title: 仓储作业计费事件表

Domains: [billing](../domains/billing.md), [audit](../domains/audit.md)

Schemas: billing

## 2. Business Definition & Rules

记录客户货物在仓库内的堆存与出入库计费事件明细，作为月度仓储费结算的原始计量源表。

Effect outlook: {"text":"若作业系统延迟上报跨月边界事件，将按 event_time 自然月切分规则顺延或漏算当月仓租。","basis":"inferred"}

## 3. Upstream & Downstream Lineage

### Upstream inputs

- [billing.monthly_invoice](node_monthly_invoice.md) — [edge_invoice_adjustment](../relations.md#edge_invoice_adjustment): 月度结算对账差异冲正流水反向回写计费事件明细表，形成闭环调整血缘 [inferred]

### Downstream outputs

- [billing.monthly_invoice](node_monthly_invoice.md) — [edge_event_invoice](../relations.md#edge_event_invoice): 月度结算脚本汇总仓储作业事件生成月度结算账单 [direct]
  - Scripts: [calc_invoice_script](../../texts/calc_invoice_script.md)

### Associations

- [billing.rate_card](node_rate_card.md) — [edge_event_rate](../relations.md#edge_event_rate): 月度结算计算中按仓库与货物类型关联计费阶梯费率 [inferred]
  - Join keys: ["node_storage_event.warehouse_id","node_rate_card.warehouse_id"]

## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| event_id | BIGINT | 计费事件唯一主键，支持幂等重算与审计回溯。 · {"nullable":false} | verified |
| customer_id | VARCHAR(32) | 客户结算主体编码，常规结算账单聚合维度。 · {"nullable":false} | direct |
| warehouse_id | VARCHAR(32) | 逻辑外键关联 billing.rate_card.warehouse_id。 · {"nullable":false} | direct |
| cargo_type | VARCHAR(20) | 货物温层/危化类型，与 warehouse_id 共同决定适用阶梯费率。 · {"nullable":false} | direct |
| volume_cbm | DECIMAL(10,2) | 单次计费事件核定体积（立方米），常规过滤需排除小于等于 0 的冲正异常记录。 · {"nullable":false} | direct |
| event_time | TIMESTAMP | 计费事件发生时间戳，按月截断生成结算账期。 · {"nullable":false} | direct |


## 5. Linked Scripts, Claims & Source Provenance

### Provenance summary

1 evidence references across 1 source versions.

- `src_billing_ddl` [original] materials/billing_schema.sql · lines [[2,10]]
