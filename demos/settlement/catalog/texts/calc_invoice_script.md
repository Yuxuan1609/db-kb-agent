---
text_id: calc_invoice_script
kind: script
title: 月度仓储账单计算脚本
domain_ids: [billing, audit]
links:
  - {target_type: node, target_id: node_monthly_invoice, role: describes}
  - {target_type: edge, target_id: edge_event_invoice, role: describes}
  - {target_type: transformation, target_id: calc-monthly-invoice, role: describes}
script_versions:
  - version_id: calc_invoice_v1
    code_path: scripts/calc_invoice/v1.sql
    content_sha256: ce746b676bc254e0940c4d0eef9718de10477e9038b92dd9eb3cee6faba88d2d
    language: sql
    dialect: postgresql
    validation:
      status: static_checked
      detail: 通过静态语法检查与表/列引用校验。
    evidence:
      - {source_version_id: src_calc_invoice_sql, locator: {lines: [1, 28]}}
---
# 月度仓储账单计算脚本

## 脚本概述

本脚本按月汇总 `billing.storage_event` 计费事件，关联 `billing.rate_card` 计算各客户仓租费用并写入 `billing.monthly_invoice`。

## 验证状态

当前版本 `calc_invoice_v1` 处于 `static_checked` 状态，已通过语法与表列校验，未在目标生产环境执行。
