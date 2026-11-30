-- 合成设计素材；未执行。:start_at、:end_at 需要由调用端绑定。
SELECT
    status,
    COUNT(*) AS shipment_count
FROM ops.shipment
WHERE shipped_at >= CAST(:start_at AS TIMESTAMP)
  AND shipped_at < CAST(:end_at AS TIMESTAMP)
GROUP BY status
ORDER BY status;
