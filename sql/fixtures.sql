INSERT INTO billing."Client" (code,name) VALUES
('A1','Авиалинии «Ладога»'),('B2','Авиалинии «Янтарь»'),
('C3','Авиалинии «Северный ветер»'),('D4','Аэропорт «Сосновый»');

INSERT INTO billing."ClientService" (client_id,code,name) VALUES
(1,'ALL','Пакеты сообщений'),(2,'ALL','Пакеты сообщений'),
(3,'VVL','ВВЛ, прочие сообщения'),(3,'BSM','Сообщения BSM'),(3,'BTM','Сообщения BTM'),
(3,'ACCESS','Подключение МВЛ'),(3,'ADDR1','Аренда адреса'),(3,'MVL1','Символы МВЛ'),
(3,'ADDR2','Аренда адреса'),(3,'MVL2','Символы МВЛ'),
(4,'VVL','ВВЛ, прочие сообщения'),(4,'BAG','Багажные сообщения BSM и BTM'),(4,'MONTH','Абонентская плата');

INSERT INTO billing."FixedTariff" (client_service_id,amount,valid_from) VALUES
(6,50,'2025-01-01'),(7,15,'2025-01-01'),(9,20,'2025-01-01'),(13,800,'2025-01-01');
INSERT INTO billing."TieredTariff" (client_service_id, measurement_type, unit_size, minimum_amount, valid_from)
SELECT id, CASE WHEN code LIKE 'MVL%' THEN 'CHARACTER' ELSE 'MESSAGE' END,
       CASE WHEN code IN ('MVL1','MVL2') THEN 1000000 ELSE 1000 END,
       CASE WHEN code='BAG' THEN 500 END, '2025-01-01'::date
FROM billing."ClientService" WHERE id IN (1,2,3,4,5,8,10,11,12) ORDER BY id;

INSERT INTO billing."TariffZone" (tiered_tariff_id,from_units,to_units,unit_price)
SELECT id,1,100,100 FROM billing."TieredTariff" WHERE client_service_id IN (1,2,3,11)
UNION ALL SELECT id,101,NULL,90 FROM billing."TieredTariff" WHERE client_service_id IN (1,2,3,11)
UNION ALL SELECT id,1,NULL,65 FROM billing."TieredTariff" WHERE client_service_id = 4
UNION ALL SELECT id,1,NULL,70 FROM billing."TieredTariff" WHERE client_service_id = 5
UNION ALL SELECT id,1,NULL,120 FROM billing."TieredTariff" WHERE client_service_id = 8
UNION ALL SELECT id,1,NULL,150 FROM billing."TieredTariff" WHERE client_service_id = 10
UNION ALL SELECT id,1,10,75 FROM billing."TieredTariff" WHERE client_service_id = 12
UNION ALL SELECT id,11,NULL,60 FROM billing."TieredTariff" WHERE client_service_id = 12;

-- Одинаковый объём ВВЛ для четырёх вариантов расчёта.
INSERT INTO billing.stat_enriched
SELECT d, 'TEST Авиа (' || code || ')', smi, NULL, paid, written, 0
FROM billing."Client" CROSS JOIN (VALUES
 ('2026-06-01'::date, 'MVT', 100005, 100000),
 ('2026-06-15', 'BSM', 30501, 30500),
 ('2026-06-30', 'BTM', 12501, 12500),
 ('2026-05-31', 'MVT', 999, 999),
 ('2026-07-01', 'MVT', 998, 998),
 ('2026-06-03', 'MVT', 0, 999999)
) AS t(d,smi,paid,written);
INSERT INTO billing.stat_enriched VALUES
('2026-06-04','Северный ветер (C3)','BSM','DEMO001',4,4,450000),
('2026-06-05','Северный ветер (C3)','MVT','DEMO001',0,0,550001),
('2026-06-06','Северный ветер (C3)','BTM','DEMO002',6,6,499000),
('2026-06-06','Другой трафик','BSM',NULL,30000,30000,0);

UPDATE billing.stat_enriched
SET from_client_id = substring(payer_resolved FROM '\(([A-Z0-9]{2,3})\)$'),
    from_sita_origin = 'TST' || smi || 'X', to_client_id = 'TST',
    to_sita_address = 'TSTDEST', priority = 'QU';

-- Эти две строки относятся к другому плательщику. Они видны только в доп. отчёте C3.
INSERT INTO billing.stat_enriched
  (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count,double_signature)
VALUES ('2026-06-11','Доп. пример (X9)','BSM',700,690,0,'C3'),
       ('2026-06-25','Доп. пример (X9)','BTM',810,800,0,'C3');

-- X9 is known external/nonbilling payer: its rows are read solely by C3's
-- explicitly configured double-signature report. Register only after the
-- CROSS JOIN seed above so no ordinary X9 billed traffic is generated.
INSERT INTO billing."Client" (code, name, active)
VALUES ('X9','Внешний плательщик (демо)',false);
