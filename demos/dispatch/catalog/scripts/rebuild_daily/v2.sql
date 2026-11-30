-- 合成设计素材；未执行。:snapshot_day 需要由调用端绑定。
DELETE FROM ops.daily_dispatch
WHERE snapshot_day = CAST(:snapshot_day AS DATE);

INSERT INTO ops.daily_dispatch (snapshot_day, warehouse_id, dispatch_count)
SELECT
    CAST(:snapshot_day AS DATE),
    s.warehouse_id,
    COUNT(*)
FROM ops.shipment s
JOIN ops.warehouse_calendar c
  ON s.warehouse_id = c.warehouse_id
 AND c.calendar_day = CAST(:snapshot_day AS DATE)
WHERE s.shipped_at >= CAST(:snapshot_day AS DATE)
  AND s.shipped_at < CAST(:snapshot_day AS DATE) + INTERVAL '1 day'
  AND s.status = 'SENT'
  AND c.is_workday = TRUE
GROUP BY s.warehouse_id;
