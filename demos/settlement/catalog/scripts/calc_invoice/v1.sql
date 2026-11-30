-- Synthetic Demo Script: Calc Monthly Invoice
-- Transformation: calc-monthly-invoice
-- Dialect: PostgreSQL

INSERT INTO billing.monthly_invoice (
    invoice_id,
    customer_id,
    billing_month,
    storage_fee,
    total_volume_cbm,
    status
)
SELECT
    concat(e.customer_id, '-', to_char(e.event_time, 'YYYYMM')) AS invoice_id,
    e.customer_id,
    date_trunc('month', e.event_time)::date AS billing_month,
    sum(e.volume_cbm * coalesce(r.unit_price, 15.0000)) AS storage_fee,
    sum(e.volume_cbm) AS total_volume_cbm,
    'CALCULATED' AS status
FROM billing.storage_event e
LEFT JOIN billing.rate_card r
    ON e.warehouse_id = r.warehouse_id
    AND e.cargo_type = r.cargo_type
WHERE e.event_time >= date_trunc('month', current_date - interval '1 month')
  AND e.event_time < date_trunc('month', current_date)
GROUP BY
    e.customer_id,
    date_trunc('month', e.event_time)::date;
