-- Period preflight: raw label is preserved for exact equality in traffic.sql.
-- NULL measures remain visible; existing billing eligibility (paid <> 0 or symbols <> 0)
-- is intentional and unchanged. Grand total is independently aggregated in the same scan.
WITH source AS (
    SELECT payer_resolved COLLATE "C" AS payer_label,
           paid_count_resolved AS paid,
           written_off_count AS written,
           paid_symbols_count AS symbols
    FROM billing.stat_enriched
    WHERE received_date >= %(start)s::date
      AND received_date < %(end)s::date + 1
), classified AS (
    SELECT *, (coalesce(paid, 0) <> 0 OR coalesce(symbols, 0) <> 0) AS eligible
    FROM source
)
SELECT payer_label, grouping(payer_label) AS grand_total,
       count(*) AS rows,
       coalesce(sum(paid), 0) AS paid,
       coalesce(sum(written), 0) AS written,
       coalesce(sum(symbols), 0) AS symbols,
       count(*) FILTER (WHERE eligible) AS eligible_rows,
       coalesce(sum(paid) FILTER (WHERE eligible), 0) AS eligible_paid,
       coalesce(sum(written) FILTER (WHERE eligible), 0) AS eligible_written,
       coalesce(sum(symbols) FILTER (WHERE eligible), 0) AS eligible_symbols,
       count(*) FILTER (WHERE paid IS NULL) AS null_paid,
       count(*) FILTER (WHERE written IS NULL) AS null_written,
       count(*) FILTER (WHERE symbols IS NULL) AS null_symbols
FROM classified
GROUP BY GROUPING SETS ((payer_label), ())
-- Repository rejects an overflow; no truncated result is accepted.
LIMIT %(row_limit)s
