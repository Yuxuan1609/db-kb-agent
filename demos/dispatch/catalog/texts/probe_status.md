---
text_id: probe_status
kind: script
title: 发运状态探查脚本
domain_ids: [dispatch]
links:
  - {target_type: node, target_id: node_shipment, role: describes}
script_versions:
  - version_id: probe_v1
    code_path: scripts/probe_status/v1.sql
    content_sha256: a3150e9c5b96b2a5474df7447ba8e0ff7671167fa16bd1ce187e08dd3e6a222c
    language: sql
    dialect: postgresql
    validation:
      status: unexecuted
      detail: 未连接数据库，未执行；仅作结构演示。
    evidence:
      - {source_version_id: src_probe_v1, locator: {lines: [1, 9]}}
---
# 发运状态探查脚本

按发运时间范围统计各状态数量，用于核对统计口径。脚本只进入知识库，未连接数据库，未执行。

观察结果只代表查询输出，不自动证明业务含义；时区与执行权限仍然未知。
