# Issues and evidence boundaries

### issue

- [发运量是否包含 RETURNED 的口径冲突](../texts/count_conflict.md) (`count_conflict`) — # 发运量是否包含 RETURNED 的口径冲突 ## 双方说法 - 业务交接说明：发运量包含 SENT 和 RETURNED。 - 维护脚本 v1/v2：只统计 `status = 'SENT'`…
- [发运日期的时区与调度时点未说明](../texts/timezone_unknown.md) (`timezone_unknown`) — # 发运日期的时区与调度时点未说明 `shipped_at` 的时区、`snapshot_day` 的边界解释、调度时点和失败重跑方式均未在合成材料中提供。知识库保留未知，不推断生产时区。 缺少这些…

## Objects with explicit evidence boundaries

| Object | Domain | Evidence boundary |
| --- | --- | --- |
