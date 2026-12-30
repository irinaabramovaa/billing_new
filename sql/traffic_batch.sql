-- Карта допущенных точных меток из предварительной проверки.
-- Python проверяет уникальность каждой raw_label до запроса.
WITH selected_payers AS (
    SELECT raw_label COLLATE "C" AS raw_label, payer_code COLLATE "C" AS payer_code
    FROM unnest(%(payer_labels)s::text[], %(payer_codes)s::text[]) AS p(raw_label, payer_code)
), daily AS (
    SELECT p.payer_code, se.received_date::date AS day,
           coalesce(nullif(upper(trim(se.smi)), ''), 'UNKNOWN') AS smi,
           nullif(upper(trim(se.sita_gateway_address)), '') AS gateway,
           se.from_client_id::text AS sender, se.from_sita_origin::text AS origin,
           se.to_client_id::text AS recipient, se.to_sita_address::text AS destination,
           se.priority::text AS priority,
           coalesce(se.paid_count_resolved, 0) AS paid,
           coalesce(se.written_off_count, 0) AS written,
           coalesce(se.paid_symbols_count, 0) AS symbols
    FROM billing.stat_enriched AS se
    JOIN selected_payers p ON se.payer_resolved COLLATE "C" = p.raw_label
    WHERE se.received_date >= %(start)s::date
      AND se.received_date < %(end)s::date + 1
)
SELECT payer_code, day, smi, gateway, (symbols > 0) AS has_symbols,
       sender, origin, recipient, destination, priority,
       sum(paid)::bigint AS paid, sum(written)::bigint AS written,
       sum(symbols)::bigint AS symbols,
       count(*) AS source_rows,
       bool_or(symbols < 0 OR (symbols = 0 AND (paid < 0 OR written < 0))) AS has_negative
FROM daily
WHERE paid <> 0 OR symbols <> 0
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
LIMIT %(row_limit)s
