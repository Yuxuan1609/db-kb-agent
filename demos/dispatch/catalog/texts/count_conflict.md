---
text_id: count_conflict
kind: issue
title: 发运量是否包含 RETURNED 的口径冲突
domain_ids: [dispatch, warehouse]
status: open
links:
  - {target_type: text, target_id: dispatch_count, role: describes}
  - {target_type: field, target_id: node_shipment.status, role: constrains}
  - {target_type: edge, target_id: edge_shipment_daily_dispatch, role: constrains}
  - {target_type: edge, target_id: edge_calendar_daily_dispatch, role: constrains}
claims:
  - claim_id: conflict_business_scope
    basis: direct
    text: 交接说明要求发运量包含 SENT 和 RETURNED。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [6, 6]}}
  - claim_id: conflict_code_scope
    basis: direct
    text: 维护脚本 v1 与 v2 都只统计 SENT。
    evidence:
      - {source_version_id: src_rebuild_v1, locator: {lines: [13, 13]}}
      - {source_version_id: src_rebuild_v2, locator: {lines: [16, 16]}}
---
# 发运量是否包含 RETURNED 的口径冲突

## 双方说法

- 业务交接说明：发运量包含 SENT 和 RETURNED。
- 维护脚本 v1/v2：只统计 `status = 'SENT'`。

## 影响与状态

影响发运量指标、`ops.shipment.status` 字段解释以及两条重算血缘边。当前没有优先级依据，状态保持待确认，不自动修改知识。
