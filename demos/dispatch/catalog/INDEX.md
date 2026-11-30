# Knowledge Base: 仓库发运日报合成 Catalog

Catalog: `demo_dispatch_v2` · Format: `0.2`

tables: 3 · pipelines: 0 · edges: 3 · texts: 7 · domains: 2

## 1. Catalog conventions

[Issues and evidence boundaries](views/issues.md) · [Publication checks](checks/report.md)

## 2. Business domains and core anchors

### [发运](views/domains/dispatch.md)



tables: 3 · pipelines: 0 · texts: 6

- [ops.daily_dispatch](views/objects/node_daily_dispatch.md) — 按统计日期与仓库维度汇总的发运单量日报结果表，支撑仓储…
- [ops.shipment](views/objects/node_shipment.md) — 记录仓库发运作业明细流水，每条记录对应一张发运单，覆盖…
- [ops.warehouse_calendar](views/objects/node_warehouse_calendar.md) — 维护各仓库自然日维度的营业与工作日标记，供发运日报与履…

### [仓库](views/domains/warehouse.md)



tables: 1 · pipelines: 0 · texts: 6

- [ops.shipment](views/objects/node_shipment.md) — 记录仓库发运作业明细流水，每条记录对应一张发运单，覆盖…
