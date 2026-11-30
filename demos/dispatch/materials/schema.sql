-- 合成设计素材；未在数据库执行。
CREATE TABLE ops.shipment (
    shipment_id BIGINT PRIMARY KEY,
    warehouse_id VARCHAR(32) NOT NULL,
    shipped_at TIMESTAMP,
    status VARCHAR(20) NOT NULL
);
COMMENT ON COLUMN ops.shipment.status IS 'PENDING=待发运; SENT=已发运; RETURNED=已退回; CANCELLED=已取消';

CREATE TABLE ops.warehouse_calendar (
    calendar_day DATE NOT NULL,
    warehouse_id VARCHAR(32) NOT NULL,
    is_workday BOOLEAN NOT NULL,
    PRIMARY KEY (calendar_day, warehouse_id)
);

CREATE TABLE ops.daily_dispatch (
    snapshot_day DATE NOT NULL,
    warehouse_id VARCHAR(32) NOT NULL,
    dispatch_count BIGINT NOT NULL,
    PRIMARY KEY (snapshot_day, warehouse_id)
);
