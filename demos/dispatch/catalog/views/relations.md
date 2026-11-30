# Relations

Edges remain authoritative in graph/edges.yaml; this is the named reading view.

## 发运

<a id="edge_calendar_daily_dispatch"></a>
### `edge_calendar_daily_dispatch` (lineage)

[ops.warehouse_calendar](objects/node_warehouse_calendar.md) → [ops.daily_dispatch](objects/node_daily_dispatch.md)

v2 脚本关联仓库日历过滤工作日后汇总写入日报结果表

- transformation_id: rebuild-daily

| Target field | Source field | Transformation / basis |
| --- | --- | --- |
| node_daily_dispatch.snapshot_day | node_warehouse_calendar.calendar_day | verified |
| node_daily_dispatch.warehouse_id | node_warehouse_calendar.warehouse_id | direct |

### script

- [发运日报重算脚本](../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…
- [发运日报重算脚本](../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…

### issue

- [发运量是否包含 RETURNED 的口径冲突](../texts/count_conflict.md) (`count_conflict`) — # 发运量是否包含 RETURNED 的口径冲突 ## 双方说法 - 业务交接说明：发运量包含 SENT 和 RETURNED。 - 维护脚本 v1/v2：只统计 `status = 'SENT'`…

### metric

- [发运量口径](../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…

<a id="edge_shipment_calendar"></a>
### `edge_shipment_calendar` (association)

[ops.shipment](objects/node_shipment.md) → [ops.warehouse_calendar](objects/node_warehouse_calendar.md)

仅由 v2 脚本中的 JOIN 推断仓库与发运日期关联，基数未知

- join_keys: ["node_shipment.warehouse_id","node_warehouse_calendar.warehouse_id"]
- cardinality: unknown

| Target field | Source field | Transformation / basis |
| --- | --- | --- |

<a id="edge_shipment_daily_dispatch"></a>
### `edge_shipment_daily_dispatch` (lineage)

[ops.shipment](objects/node_shipment.md) → [ops.daily_dispatch](objects/node_daily_dispatch.md)

按发运日与仓库汇总发运单写入日报结果表

- transformation_id: rebuild-daily

| Target field | Source field | Transformation / basis |
| --- | --- | --- |
| node_daily_dispatch.warehouse_id | node_shipment.warehouse_id | 仓库维度直传映射 · direct |
| node_daily_dispatch.snapshot_day | node_shipment.shipped_at | 按日截断映射为统计日期，受 shipped_at 时区未确认影响 · pending |
| node_daily_dispatch.dispatch_count | node_shipment.status | 状态过滤后条件计数汇总，v1/v2 脚本与交接文档口径冲突 · conflict |

### script

- [发运日报重算脚本](../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…
- [发运日报重算脚本](../texts/rebuild_daily.md) (`rebuild_daily`) — # 发运日报重算脚本 ## 用途 删除目标日快照后按发运日与仓库重新汇总写入 `ops.daily_dispatch`。脚本只进入知识库，未连接数据库，也未获得执行授权。 ## 版本差异 - `re…

### issue

- [发运量是否包含 RETURNED 的口径冲突](../texts/count_conflict.md) (`count_conflict`) — # 发运量是否包含 RETURNED 的口径冲突 ## 双方说法 - 业务交接说明：发运量包含 SENT 和 RETURNED。 - 维护脚本 v1/v2：只统计 `status = 'SENT'`…

### metric

- [发运量口径](../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…
- [发运量口径](../texts/dispatch_count.md) (`dispatch_count`) — # 发运量口径 发运量是发运日报的核心指标，业务希望按发运日和仓库查看。 ## 已知口径差异 交接说明要求包含 SENT 与 RETURNED；当前维护脚本仅统计 SENT。冲突记录见 `count…
