---
text_id: discount_gap
kind: issue
title: 免租期跨月折算规则待确认
domain_ids: [billing, audit]
status: open
links:
  - {target_type: text, target_id: storage_fee_rule, role: describes}
  - {target_type: field, target_id: node_monthly_invoice.storage_fee, role: constrains}
claims:
  - claim_id: claim_discount_contract
    basis: pending
    text: 合同约定新入仓客户享有 7 天免租期，但未明确跨月入仓时免租天数如何按月分割。
    evidence:
      - {source_version_id: src_contract_doc, locator: {lines: [18, 22]}}
---
# 免租期跨月折算规则待确认

## 争议背景

客户合同中约定新客户入仓首月享受 7 天免租优惠。当客户于当月 28 日入仓时，当月仅享受 3-4 天免租，剩余天数是否递延至次月尚未明确。

## 影响范围

- 影响 `billing.monthly_invoice.storage_fee` 的减免口径。
- 状态保持待确认（`pending`），不自动调整计费脚本。
