---
text_id: dispatch_count
kind: metric
title: 发运量口径
domain_ids: [dispatch, warehouse]
links:
  - {target_type: node, target_id: node_daily_dispatch, role: describes}
  - {target_type: field, target_id: node_shipment.status, role: constrains}
  - {target_type: edge, target_id: edge_shipment_daily_dispatch, role: describes}
  - {target_type: transformation, target_id: rebuild-daily, role: describes}
claims:
  - claim_id: claim_handover_sent_returned
    basis: direct
    text: 交接说明要求发运量包含 SENT 与 RETURNED 两类订单。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [6, 6]}}
  - claim_id: claim_rebuild_v1_sent_only
    basis: direct
    text: rebuild_snapshot_v1.sql 的统计条件为 status = 'SENT'，未包含 RETURNED。
    evidence:
      - {source_version_id: src_rebuild_v1, locator: {lines: [13, 13]}}
  - claim_id: claim_rebuild_v2_sent_only
    basis: direct
    text: rebuild_snapshot_v2.sql 增加仓库日历输入，但统计条件仍为 s.status = 'SENT'。
    evidence:
      - {source_version_id: src_rebuild_v2, locator: {lines: [16, 16]}}
extensions:
  synthetic_demo:
    usage:
      count: 3
      window: 2026-10-01/2026-10-24
      source: synthetic-demo-fixture
    note: 仅用于结构演示，不代表知识正确性、来源权威性或人工核验状态。
---
# 发运量口径

发运量是发运日报的核心指标，业务希望按发运日和仓库查看。

## 已知口径差异

交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count_conflict` 文本资产，本文不复制图结构定义。

## 使用边界

本合成 Demo 只描述口径关系，不执行 SQL，也不代表生产数据或业务确认结果。
