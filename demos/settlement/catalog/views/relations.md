# Relations

Edges remain authoritative in graph/edges.yaml; this is the named reading view.

## 对账稽核

<a id="edge_event_invoice"></a>
### `edge_event_invoice` (lineage)

[billing.storage_event](objects/node_storage_event.md) → [billing.monthly_invoice](objects/node_monthly_invoice.md)

月度结算脚本汇总仓储作业事件生成月度结算账单

- transformation_id: calc-monthly-invoice

| Target field | Source field | Transformation / basis |
| --- | --- | --- |
| node_monthly_invoice.customer_id | node_storage_event.customer_id | direct |
| node_monthly_invoice.total_volume_cbm | node_storage_event.volume_cbm | direct |

### script

- [月度仓储账单计算脚本](../texts/calc_invoice_script.md) (`calc_invoice_script`) — # 月度仓储账单计算脚本 ## 脚本概述 本脚本按月汇总 `billing.storage_event` 计费事件，关联 `billing.rate_card` 计算各客户仓租费用并写入 `bill…
- [月度仓储账单计算脚本](../texts/calc_invoice_script.md) (`calc_invoice_script`) — # 月度仓储账单计算脚本 ## 脚本概述 本脚本按月汇总 `billing.storage_event` 计费事件，关联 `billing.rate_card` 计算各客户仓租费用并写入 `bill…

### metric

- [仓租阶梯计费口径](../texts/storage_fee_rule.md) (`storage_fee_rule`) — # 仓租阶梯计费口径 仓租费用按月度对账结算，汇总客户月度仓储作业计费事件。 ## 计算口径 1. **阶梯费率匹配**：优先按客户与仓库所属货物类型匹配 `billing.rate_card`。…

<a id="edge_event_rate"></a>
### `edge_event_rate` (association)

[billing.storage_event](objects/node_storage_event.md) → [billing.rate_card](objects/node_rate_card.md)

月度结算计算中按仓库与货物类型关联计费阶梯费率

- join_keys: ["node_storage_event.warehouse_id","node_rate_card.warehouse_id"]
- cardinality: N:1

| Target field | Source field | Transformation / basis |
| --- | --- | --- |

<a id="edge_invoice_adjustment"></a>
### `edge_invoice_adjustment` (lineage)

[billing.monthly_invoice](objects/node_monthly_invoice.md) → [billing.storage_event](objects/node_storage_event.md)

月度结算对账差异冲正流水反向回写计费事件明细表，形成闭环调整血缘

- transformation_id: invoice-adjustment-sync

| Target field | Source field | Transformation / basis |
| --- | --- | --- |
| node_storage_event.customer_id | node_monthly_invoice.invoice_id | inferred |
| node_storage_event.volume_cbm | node_monthly_invoice.storage_fee | inferred |
