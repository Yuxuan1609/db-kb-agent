# Domain: 发运

ID: `dispatch` · Objects: 3 · Texts: 6

## 1. Business Overview

No overview supplied.

## 2. Entry & Core Delivery Tables

- No entry declared

## 3. Domain Objects

### Final result / delivery tables

- [ops.daily_dispatch](../objects/node_daily_dispatch.md) — 仓库发运日报结果表 · 按统计日期与仓库维度汇总的发运单量日报结果表，支撑仓储运营日常监控看板。 · In:ops.warehouse_calendar (+1)

### Upstream inputs

- [ops.shipment](../objects/node_shipment.md) — 发运单明细表 · 记录仓库发运作业明细流水，每条记录对应一张发运单，覆盖待发运、已发运、已退回及已取消全生… · Out:ops.daily_dispatch

### Reference objects

- [ops.warehouse_calendar](../objects/node_warehouse_calendar.md) — 仓库工作日历表 · 维护各仓库自然日维度的营业与工作日标记，供发运日报与履约时效加工过滤非工作日使用。 · Out:ops.daily_dispatch


## 4. Linked Scripts & Knowledge Texts

### script

- [发运状态探查脚本](../../texts/probe_status.md) (`probe_status`) — # 发运状态探查脚本 按发运时间范围统计各状态数量，用于核对统计口径。脚本只进入知识库，未连接数据库，未执行。 观察结果只代表查询输出，不自动证明业务含义；时区与执行权限仍然未知。
- [发运日报重算脚本](../../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…

### issue

- [发运量是否包含 RETURNED 的口径冲突](../../texts/count_conflict.md) (`count_conflict`) — # 发运量是否包含 RETURNED 的口径冲突 ## 双方说法 - 业务交接说明：发运量包含 SENT 和 RETURNED。 - 维护脚本 v1/v2：只统计 `status = 'SENT'`…
- [发运日期的时区与调度时点未说明](../../texts/timezone_unknown.md) (`timezone_unknown`) — # 发运日期的时区与调度时点未说明 `shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。 缺少这些…

### acceptance

- [发运日报合成 Demo 验收任务](../../texts/acceptance_dispatch_demo.md) (`acceptance_dispatch_demo`) — # 发运日报合成 Demo 验收任务 以下任务由人工独立阅读合成材料建立，不从已生成知识库反推： 1. 结论到证据：发运量口径能定位到交接说明与脚本中的 SENT 条件。 2. 输出表到上游关系与脚…

### metric

- [发运量口径](../../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…
