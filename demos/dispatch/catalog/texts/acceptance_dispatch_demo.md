---
text_id: acceptance_dispatch_demo
kind: acceptance
title: 发运日报合成 Demo 验收任务
domain_ids: [dispatch, warehouse]
claims:
  - claim_id: acceptance_metric_trace
    basis: inferred
    text: 能从发运量口径定位交接说明与 v1/v2 脚本的 SENT 条件。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [6, 6]}}
      - {source_version_id: src_rebuild_v1, locator: {lines: [13, 13]}}
      - {source_version_id: src_rebuild_v2, locator: {lines: [16, 16]}}
  - claim_id: acceptance_lineage_trace
    basis: inferred
    text: 能说明 daily_dispatch 同时依赖 shipment 和 warehouse_calendar，并指出脚本尚未执行。
    evidence:
      - {source_version_id: src_schema, locator: {lines: [10, 22]}}
      - {source_version_id: src_rebuild_v2, locator: {lines: [10, 18]}}
  - claim_id: acceptance_source_change
    basis: inferred
    text: 能通过 src_rebuild_v2 的影响查询列出待复核资产，系统不自动改写知识。
    evidence:
      - {source_version_id: src_rebuild_v1, locator: {lines: [1, 14]}}
      - {source_version_id: src_rebuild_v2, locator: {lines: [1, 18]}}
  - claim_id: acceptance_known_gaps
    basis: inferred
    text: 能指出时区、调度配置、生产连接、执行权限与脚本验证仍缺失。
    evidence:
      - {source_version_id: src_handover, locator: {lines: [7, 11]}}
---
# 发运日报合成 Demo 验收任务

以下任务由人工独立阅读合成材料建立，不从已生成知识库反推：

1. 结论到证据：发运量口径能定位到交接说明与脚本中的 SENT 条件。
2. 输出表到上游关系与脚本版本：`ops.daily_dispatch` 的两个输入、共同转换 ID 和未执行状态可复核。
3. 文本到节点与边：挂载文本和独立文本都能发现，正文不复制图定义。
4. 来源变化到受影响资产：`src_rebuild_v2` 能列出待复核资产，且不自动改写。

已知缺口：时区、调度配置、生产连接、执行权限与脚本验证状态。
