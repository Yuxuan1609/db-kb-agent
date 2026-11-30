# Object: billing.monthly_invoice

## 1. Identity & Logical Variants

ID: `node_monthly_invoice` · Type: `table` · Basis: `direct`

Title: 月度仓储结算单结果表

Domains: [billing](../domains/billing.md), [audit](../domains/audit.md)

Schemas: billing

## 2. Business Definition & Rules

Unknown; no business definition supplied.

## 3. Upstream & Downstream Lineage

### Upstream inputs

- [billing.storage_event](node_storage_event.md) — [edge_event_invoice](../relations.md#edge_event_invoice): 月度结算脚本汇总仓储作业事件生成月度结算账单 [direct]
  - Scripts: [calc_invoice_script](../../texts/calc_invoice_script.md)

### Downstream outputs

- [billing.storage_event](node_storage_event.md) — [edge_invoice_adjustment](../relations.md#edge_invoice_adjustment): 月度结算对账差异冲正流水反向回写计费事件明细表，形成闭环调整血缘 [inferred]

### Associations


## 4. Fields Dictionary

| Field | Type | Business meaning / usage / evidence boundary | Basis |
| --- | --- | --- | --- |
| invoice_id | VARCHAR(64) | Unknown; definition not supplied · {"nullable":false} | direct |
| customer_id | VARCHAR(32) | Unknown; definition not supplied · {"nullable":false} | direct |
| billing_month | DATE | Unknown; definition not supplied · {"nullable":false} | direct |
| storage_fee | DECIMAL(12,2) | Unknown; definition not supplied · {"nullable":false} | direct |
| total_volume_cbm | DECIMAL(12,2) | Unknown; definition not supplied · {"nullable":false} | direct |
| status | VARCHAR(20) | Unknown; definition not supplied · {"nullable":false} | verified |


## 5. Linked Scripts, Claims & Source Provenance

### script

- [月度仓储账单计算脚本](../../texts/calc_invoice_script.md) (`calc_invoice_script`) — # 月度仓储账单计算脚本 ## 脚本概述 本脚本按月汇总 `billing.storage_event` 计费事件，关联 `billing.rate_card` 计算各客户仓租费用并写入 `bill…

### issue

- [免租期跨月折算规则待确认](../../texts/discount_gap.md) (`discount_gap`) — # 免租期跨月折算规则待确认 ## 争议背景 客户合同中约定新客户入仓首月享受 7 天免租优惠。当客户于当月 28 日入仓时，当月仅享受 3-4 天免租，剩余天数是否递延至次月尚未明确。 ## 影响…

### metric

- [仓租阶梯计费口径](../../texts/storage_fee_rule.md) (`storage_fee_rule`) — # 仓租阶梯计费口径 仓租费用按月度对账结算，汇总客户月度仓储作业计费事件。 ## 计算口径 1. **阶梯费率匹配**：优先按客户与仓库所属货物类型匹配 `billing.rate_card`。…

### Claims

- `discount_gap/claim_discount_contract` [pending]: 合同约定新入仓客户享有 7 天免租期，但未明确跨月入仓时免租天数如何按月分割。
- `storage_fee_rule/claim_rate_verified` [verified]: 仓租计费单价按客户合同阶梯费率执行，基准单价 15.0 元/立方米/月已由财务核实。
- `storage_fee_rule/claim_calc_direct` [direct]: 月度仓租费用按计费事件在库体积乘以匹配费率逐日累加。

### Provenance summary

1 evidence references across 1 source versions.

- `src_billing_ddl` [original] materials/billing_schema.sql · lines [[21,29]]
