---
text_id: timezone_unknown
kind: issue
title: 发运日期的时区与调度时点未说明
domain_ids: [dispatch, warehouse]
status: open
links:
  - {target_type: node, target_id: node_shipment, role: describes}
  - {target_type: field, target_id: node_shipment.shipped_at, role: constrains}
  - {target_type: node, target_id: node_daily_dispatch, role: describes}
claims:
  - claim_id: timezone_missing
    basis: direct
    text: 材料只说明每天 09:00 更新前一日日报，未提供调度配置或执行日志。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [7, 7]}}
  - claim_id: timezone_scope_missing
    basis: direct
    text: 材料明确说明日期所属时区、生产连接和运行权限未提供。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [11, 11]}}
---
# 发运日期的时区与调度时点未说明

`shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。

缺少这些信息时，不能确认跨时区或跨日边界的统计结果。
