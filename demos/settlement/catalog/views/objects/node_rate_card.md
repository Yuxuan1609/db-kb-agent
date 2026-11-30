# Object: billing.rate_card

## 1. Identity & Logical Variants

ID: `node_rate_card` · Type: `table` · Basis: `verified`

Title: 仓租阶梯费率维表

Domains: [billing](../domains/billing.md), [audit](../domains/audit.md)

Schemas: billing

## 2. Business Definition & Rules

Unknown; no business definition supplied.

## 3. Upstream & Downstream Lineage

### Upstream inputs


### Downstream outputs


### Associations

- [billing.storage_event](node_storage_event.md) — [edge_event_rate](../relations.md#edge_event_rate): 月度结算计算中按仓库与货物类型关联计费阶梯费率 [inferred]
  - Join keys: ["node_storage_event.warehouse_id","node_rate_card.warehouse_id"]

## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| rate_id | BIGINT | Unknown; definition not supplied · {"nullable":false} | verified |
| warehouse_id | VARCHAR(32) | Unknown; definition not supplied · {"nullable":false} | direct |
| cargo_type | VARCHAR(20) | Unknown; definition not supplied · {"nullable":false} | direct |
| unit_price | DECIMAL(10,4) | Unknown; definition not supplied · {"nullable":false} | verified |
| tier_min_cbm | DECIMAL(10,2) | Unknown; definition not supplied · {"nullable":false} | direct |


## 5. Linked Scripts, Claims & Source Provenance

### metric

- [仓租阶梯计费口径](../../texts/storage_fee_rule.md) (`storage_fee_rule`) — # 仓租阶梯计费口径 仓租费用按月度对账结算，汇总客户月度仓储作业计费事件。 ## 计算口径 1. **阶梯费率匹配**：优先按客户与仓库所属货物类型匹配 `billing.rate_card`。…

### Claims

- `storage_fee_rule/claim_rate_verified` [verified]: 仓租计费单价按客户合同阶梯费率执行，基准单价 15.0 元/立方米/月已由财务核实。
- `storage_fee_rule/claim_calc_direct` [direct]: 月度仓租费用按计费事件在库体积乘以匹配费率逐日累加。

### Provenance summary

1 evidence references across 1 source versions.

- `src_billing_ddl` [original] materials/billing_schema.sql · lines [[12,19]]
