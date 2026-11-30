---
text_id: storage_fee_rule
kind: metric
title: 仓租阶梯计费口径
domain_ids: [billing, audit]
links:
  - {target_type: node, target_id: node_monthly_invoice, role: describes}
  - {target_type: node, target_id: node_rate_card, role: describes}
  - {target_type: transformation, target_id: calc-monthly-invoice, role: describes}
claims:
  - claim_id: claim_rate_verified
    basis: verified
    text: 仓租计费单价按客户合同阶梯费率执行，基准单价 15.0 元/立方米/月已由财务核实。
    evidence:
      - {source_version_id: src_contract_doc, locator: {lines: [10, 14]}}
  - claim_id: claim_calc_direct
    basis: direct
    text: 月度仓租费用按计费事件在库体积乘以匹配费率逐日累加。
    evidence:
      - {source_version_id: src_calc_invoice_sql, locator: {lines: [16, 20]}}
extensions:
  synthetic_demo:
    usage:
      count: 2
      window: 2026-10-01/2026-10-24
      source: synthetic-demo-fixture
    note: 仅用于多 Catalog 结构演示，不代表真实业务数据。
---
# 仓租阶梯计费口径

仓租费用按月度对账结算，汇总客户月度仓储作业计费事件。

## 计算口径

1. **阶梯费率匹配**：优先按客户与仓库所属货物类型匹配 `billing.rate_card`。
2. **基准单价保底**：未匹配到专属阶梯的客户，按标准基准单价 15.0000 元/立方米/月执行。
3. **核算周期**：上月 1 日 00:00:00 至上月末日 23:59:59。
