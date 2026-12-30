"""Тарифы выбираются на пересечении периода запроса и действия услуги (P1-11)."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.models import Request, profiles
from billing.pricing import BillingError


START, END = date(2026, 6, 1), date(2026, 6, 30)
CASES = (("D4", "MONTH", "fixed", 800), ("A1", "ALL", "tiered", 100))


def day(n):
    return date(2026, 6, n) if n is not None else None


def configure_service(cur, client, service, first, last):
    """Только синтетическая песочница. Заменяем тарифы одной тестовой услуги."""
    cur.execute('''UPDATE billing."ClientService" SET valid_from=%s, valid_to=%s
                   WHERE client_id=(SELECT id FROM billing."Client" WHERE code=%s)
                     AND code=%s RETURNING id''', (day(first), day(last), client, service))
    service_id = cur.fetchone()['id']
    cur.execute('''DELETE FROM billing."TariffZone" WHERE tiered_tariff_id IN
                   (SELECT id FROM billing."TieredTariff" WHERE client_service_id=%s)''', (service_id,))
    for table in ('FixedTariff', 'TieredTariff'):
        cur.execute(f'''DELETE FROM billing."{table}" WHERE client_service_id=%s''', (service_id,))
    return service_id


def tariff(cur, service_id, kind, first, last, price):
    if kind == 'fixed':
        cur.execute('''INSERT INTO billing."FixedTariff"(client_service_id,amount,valid_from,valid_to)
                       VALUES (%s,%s,%s,%s) RETURNING id''', (service_id, price, day(first), day(last)))
        return cur.fetchone()['id']
    cur.execute('''INSERT INTO billing."TieredTariff"(client_service_id,measurement_type,unit_size,valid_from,valid_to)
                   VALUES (%s,'MESSAGE',1000,%s,%s) RETURNING id''', (service_id, day(first), day(last)))
    tier_id = cur.fetchone()['id']
    cur.execute('''INSERT INTO billing."TariffZone"(tiered_tariff_id,from_units,to_units,unit_price)
                   VALUES (%s,1,100,%s),(%s,101,NULL,%s)''', (tier_id, price, tier_id, price - 10))
    return tier_id


class TariffServiceInterval(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        # Явный учебный курс; любой незапланированный сетевой запрос — ошибка.
        self.enterContext(patch('billing.engine.usd_on', side_effect=AssertionError('unexpected quote')))
        self.enterContext(patch('billing.cbr.urlopen', side_effect=AssertionError('unexpected network')))

    @contextmanager
    def changes(self):
        with db.transaction(self.dsn, write=True) as cur:
            try:
                yield cur
            finally:
                cur.connection.rollback()

    def both_loads(self, cur, client, start=START, end=END):
        info = db.clients(cur)[client]
        single = db.load_services(cur, info, start, end)
        batch = db.load_services_batch(cur, {client: info}, start, end)[client]
        self.assertEqual(list(single), list(batch))
        self.assertEqual(single, batch)
        return batch

    def both_reject(self, cur, client, service, message):
        info = db.clients(cur)[client]
        with self.assertRaisesRegex(BillingError, f'{service}.*{message}'):
            db.load_services(cur, info, START, END)
        with self.assertRaisesRegex(BillingError, f'{client}.*{service}.*{message}'):
            db.load_services_batch(cur, {client: info}, START, END)

    def test_before_and_after_service_ignored_even_other_tariff_type(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                active = tariff(cur, service_id, kind, 10, 20, price)
                other = 'tiered' if kind == 'fixed' else 'fixed'
                # Оба типа до/после услуги лежат внутри месяца расчёта.
                for outside in (kind, other):
                    tariff(cur, service_id, outside, 1, 9, 70)
                    tariff(cur, service_id, outside, 21, None, 90)
                loaded = self.both_loads(cur, client)[service]
                self.assertEqual((loaded['first'], loaded['last']), (day(10), day(20)))
                self.assertEqual((loaded['tariff_start'], loaded['tariff_end']), (day(10), day(20)))
                key, absent = ('fixed_id', 'tiered_id') if kind == 'fixed' else ('tiered_id', 'fixed_id')
                self.assertEqual(loaded[key], active)
                self.assertIsNone(loaded[absent])
                if kind == 'fixed':
                    self.assertEqual(loaded['amount'], D(price))
                else:
                    self.assertEqual([z['unit_price'] for z in loaded['zones']], [D(price), D(price - 10)])

    def test_intersection_with_partial_request_and_open_service_boundaries(self):
        # Первая услуга имеет открытую левую границу, вторая — правую.
        # Для обеих effective interval ровно 12–16 июня.
        for case, (first, last, req_first, req_last) in zip(CASES, ((None, 16, 12, 25), (12, None, 1, 16))):
            client, service, kind, price = case
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, first, last)
                tariff(cur, service_id, kind, 1, 11, 70)
                active = tariff(cur, service_id, kind, 12, 16, price)
                tariff(cur, service_id, kind, 17, None, 90)
                loaded = self.both_loads(cur, client, day(req_first), day(req_last))[service]
                self.assertEqual((loaded['first'], loaded['last']), (day(12), day(16)))
                self.assertEqual(loaded['fixed_id' if kind == 'fixed' else 'tiered_id'], active)

    def test_one_day_service_and_inclusive_tariff_boundary(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 15, 15)
                tariff(cur, service_id, kind, 1, 14, 70)
                active = tariff(cur, service_id, kind, 15, 15, price)
                tariff(cur, service_id, kind, 16, None, 90)
                loaded = self.both_loads(cur, client)[service]
                self.assertEqual((loaded['first'], loaded['last']), (day(15), day(15)))
                self.assertEqual(loaded['fixed_id' if kind == 'fixed' else 'tiered_id'], active)

    def test_real_change_inside_service_still_rejected(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 10, 14, price)
                tariff(cur, service_id, kind, 15, 20, price + 10)
                # Ни один из двух тарифов не покрывает весь интервал; проверка
                # репозитория может отказать ещё до обнаружения второй строки.
                self.both_reject(cur, client, service, 'не покрывает все дни')

    def test_overlapping_tariffs_at_inclusive_boundary_still_rejected(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 10, 15, price)
                tariff(cur, service_id, kind, 15, 20, price + 10)
                self.both_reject(cur, client, service, 'не покрывает все дни')

    def test_gap_between_tariffs_inside_service_still_rejected(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 10, 14, price)
                tariff(cur, service_id, kind, 16, 20, price)
                self.both_reject(cur, client, service, 'не покрывает все дни')

    def test_duplicate_full_coverage_tariffs_still_rejected(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 10, 20, price)
                tariff(cur, service_id, kind, 10, 20, price + 10)
                self.both_reject(cur, client, service, 'ровно один тариф')

    def test_single_tariff_not_covering_service_still_rejected(self):
        for client, service, kind, price in CASES:
            for first, last in ((11, 20), (10, 19)):
                with self.subTest(kind=kind, first=first, last=last), self.changes() as cur:
                    service_id = configure_service(cur, client, service, 10, 20)
                    tariff(cur, service_id, kind, 1, 9, 70)
                    tariff(cur, service_id, kind, first, last, price)
                    tariff(cur, service_id, kind, 21, None, 90)
                    self.both_reject(cur, client, service, 'не покрывает все дни')

    def test_only_outside_tariffs_is_no_eligible_tariff_not_missing_service(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 1, 9, price)
                tariff(cur, service_id, kind, 21, None, price)
                self.both_reject(cur, client, service, 'ровно один тариф')

    def test_overlapping_fixed_and_tiered_inside_service_still_rejected(self):
        for client, service, kind, price in CASES:
            with self.subTest(kind=kind), self.changes() as cur:
                service_id = configure_service(cur, client, service, 10, 20)
                tariff(cur, service_id, kind, 10, 20, price)
                tariff(cur, service_id, 'fixed' if kind == 'tiered' else 'tiered', 10, 20, 70)
                self.both_reject(cur, client, service, 'ровно один тариф')

    def test_real_engine_control_and_partial_service_finances(self):
        # Транзакция подготовки должна быть видна отдельному соединению run();
        # используем отдельный кластер, чтобы не менять общую тестовую БД.
        rules = profiles(ROOT / 'profiles.demo.json')
        req = Request(start=START, end=END, clients=['A1', 'B2', 'C3', 'D4'],
                      vat_percent=20, usd_rate=90)
        with sandbox() as dsn:
            original = run(dsn, rules, req, demo=True)
            self.assertEqual((original['net'], original['vat'], original['total']), (96945, 19389, 116334))
            with db.transaction(dsn, write=True) as cur:
                for client, service, kind, price in CASES:
                    service_id = configure_service(cur, client, service, 10, 20)
                    tariff(cur, service_id, kind, 1, 9, 70)
                    tariff(cur, service_id, kind, 10, 20, price)
                    tariff(cur, service_id, kind, 21, None, 90)
            result = run(dsn, rules, req, demo=True)
        before, bills = ({b['client']['code']: b for b in calculation['bills']}
                         for calculation in (original, result))
        # Неполная ступенчатая услуга: только BSM 15 июня (30 500/1000 -> 31 пакет).
        a1 = bills['A1']
        self.assertEqual((a1['services'][0]['volume'], a1['services'][0]['units']), (30500, 31))
        self.assertEqual((a1['net'], a1['vat'], a1['total']), (3100, 620, 3720))
        self.assertEqual(a1['excluded'], 2)
        # Фиксированная плата за 11/30 дней, только ставка 800, остальной трафик прежний.
        d4 = bills['D4']
        monthly = next(s for s in d4['services'] if s['code'] == 'MONTH')
        self.assertEqual(monthly['parts'][0]['price'], D('800'))
        self.assertEqual(monthly['amount'], D('293.33'))
        self.assertEqual((d4['net'], d4['vat'], d4['total']), (D('13023.33'), D('2604.67'), D('15628.00')))
        self.assertEqual(bills['A1']['client'], before['A1']['client'])
        for code in ('B2', 'C3'):
            self.assertEqual(bills[code], before[code])
        for metric in ('net', 'vat', 'total'):
            self.assertEqual(result[metric], sum(b[metric] for b in bills.values()))
