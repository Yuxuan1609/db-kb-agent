-- 合成设计素材；未执行。:snapshot_day 需要由调用端绑定。
DELETE FROM ops.daily_dispatch
WHERE snapshot_day = CAST(:snapshot_day AS DATE);

INSERT INTO ops.daily_dispatch (snapshot_day, warehouse_id, dispatch_count)
SELECT
    CAST(:snapshot_day AS DATE),
    warehouse_id,
    COUNT(*)
FROM ops.shipment
WHERE shipped_at >= CAST(:snapshot_day AS DATE)
  AND shipped_at < CAST(:snapshot_day AS DATE) + INTERVAL '1 day'
  AND status = 'SENT'
GROUP BY warehouse_id;
