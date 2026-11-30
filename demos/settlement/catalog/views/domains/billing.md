# Domain: 计费核算

ID: `billing` · Objects: 3 · Texts: 4

## 1. Business Overview

No overview supplied.

## 2. Entry & Core Delivery Tables

- No entry declared

## 3. Domain Objects

### Final result / delivery tables

- [billing.monthly_invoice](../objects/node_monthly_invoice.md) — 月度仓储结算单结果表 · In:billing.storage_event · Out:billing.storage_event

### Upstream inputs

- [billing.storage_event](../objects/node_storage_event.md) — 仓储作业计费事件表 · 记录客户货物在仓库内的堆存与出入库计费事件明细，作为月度仓储费结算的原始计量源表。 · In:billing.monthly_invoice · Out:billing.monthly_invoice

### Reference objects

- [billing.rate_card](../objects/node_rate_card.md) — 仓租阶梯费率维表


## 4. Linked Scripts & Knowledge Texts

### script

- [月度仓储账单计算脚本](../../texts/calc_invoice_script.md) (`calc_invoice_script`) — # 月度仓储账单计算脚本 ## 脚本概述 本脚本按月汇总 `billing.storage_event` 计费事件，关联 `billing.rate_card` 计算各客户仓租费用并写入 `bill…

### issue

- [免租期跨月折算规则待确认](../../texts/discount_gap.md) (`discount_gap`) — # 免租期跨月折算规则待确认 ## 争议背景 客户合同中约定新客户入仓首月享受 7 天免租优惠。当客户于当月 28 日入仓时，当月仅享受 3-4 天免租，剩余天数是否递延至次月尚未明确。 ## 影响…

### acceptance

- [仓储计费合成 Demo 验收任务](../../texts/acceptance_settlement_demo.md) (`acceptance_settlement_demo`) — # 仓储计费合成 Demo 验收任务 用于验证多 Catalog 切换、血缘环路拆解（`cycle_fallback`）排布与结算域资产结构完整性。

### metric

- [仓租阶梯计费口径](../../texts/storage_fee_rule.md) (`storage_fee_rule`) — # 仓租阶梯计费口径 仓租费用按月度对账结算，汇总客户月度仓储作业计费事件。 ## 计算口径 1. **阶梯费率匹配**：优先按客户与仓库所属货物类型匹配 `billing.rate_card`。…
