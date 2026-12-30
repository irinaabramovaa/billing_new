-- Синтетический пример. Рабочий запрос задаётся индивидуально для клиента.
SELECT received_date AS "Дата UTC", double_signature AS "Двойная подпись",
       smi AS "Тип", sum(paid_count_resolved) AS "Отправлено",
       sum(written_off_count) AS "Списано"
FROM billing.stat_enriched
WHERE received_date >= %(start)s::date AND received_date < %(end)s::date + 1
  AND double_signature = %(code)s
GROUP BY 1,2,3
ORDER BY 1,2,3
