# Knowledge Base: 仓储计费与月度对账合成 Catalog

Catalog: `demo_settlement_v2` · Format: `0.2`

tables: 3 · pipelines: 0 · edges: 3 · texts: 4 · domains: 2

## 1. Catalog conventions

[Issues and evidence boundaries](views/issues.md) · [Publication checks](checks/report.md)

## 2. Business domains and core anchors

### [对账稽核](views/domains/audit.md)



tables: 3 · pipelines: 0 · texts: 4

- [billing.monthly_invoice](views/objects/node_monthly_invoice.md) — 
- [billing.rate_card](views/objects/node_rate_card.md) — 
- [billing.storage_event](views/objects/node_storage_event.md) — 记录客户货物在仓库内的堆存与出入库计费事件明细，作为月…

### [计费核算](views/domains/billing.md)



tables: 3 · pipelines: 0 · texts: 4

- [billing.monthly_invoice](views/objects/node_monthly_invoice.md) — 
- [billing.rate_card](views/objects/node_rate_card.md) — 
- [billing.storage_event](views/objects/node_storage_event.md) — 记录客户货物在仓库内的堆存与出入库计费事件明细，作为月…
