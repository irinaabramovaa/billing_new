-- Одна выборка услуг и тарифов для выбранных клиентов. Условия периода такие же, как в services.sql.
SELECT s.client_id, s.id, s.code, s.name, s.valid_from, s.valid_to,
       f.id AS fixed_id, f.amount, t.id AS tiered_id,
       t.measurement_type, t.unit_size, t.minimum_amount,
       coalesce(f.valid_from, t.valid_from) AS tariff_start,
       coalesce(f.valid_to, t.valid_to) AS tariff_end
FROM billing."ClientService" s
LEFT JOIN billing."FixedTariff" f ON f.client_service_id = s.id
    AND f.valid_from <= %(end)s AND (f.valid_to IS NULL OR f.valid_to >= %(start)s)
LEFT JOIN billing."TieredTariff" t ON t.client_service_id = s.id
    AND t.valid_from <= %(end)s AND (t.valid_to IS NULL OR t.valid_to >= %(start)s)
WHERE s.client_id = ANY(%(client_ids)s) AND s.active
  AND (s.valid_from IS NULL OR s.valid_from <= %(end)s)
  AND (s.valid_to IS NULL OR s.valid_to >= %(start)s)
ORDER BY s.client_id, s.id
