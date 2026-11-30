---
text_id: acceptance_settlement_demo
kind: acceptance
title: 仓储计费合成 Demo 验收任务
domain_ids: [billing, audit]
claims:
  - claim_id: acceptance_invoice_cycle
    basis: inferred
    text: 验证 monthly_invoice 与 storage_event 之间存在结算冲正调整环路，触发 cycle_fallback 环路拆解定位，rate_card 按位置推理归入 reference。
    evidence:
      - {source_version_id: src_billing_ddl, locator: {lines: [1, 28]}}
---
# 仓储计费合成 Demo 验收任务

用于验证多 Catalog 切换、血缘环路拆解（`cycle_fallback`）排布与结算域资产结构完整性。
