"""Independent batch-vs-legacy regression checks on isolated PostgreSQL only."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.engine import calculate, run
from billing.models import profiles
from billing.pricing import BillingError
from billing.web import create_app
from tests.test_calculation import request


START = date(2026, 6, 1)
END = date(2026, 6, 30)
DEMO_CODES = ("D4", "A1", "C3", "B2")  # intentionally non-alphabetical


class BatchLoading(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def compare_rows(self, cur, codes, start=START, end=END, *, aliases=None):
        catalog = db.clients(cur)
        clients = {code: catalog[code] for code in codes}
        scope = db.validate_payers(cur, start, end, selected=codes, aliases=aliases)
        expected_services = {
            code: db.load_services(cur, clients[code], start, end) for code in codes
        }
        expected_traffic = {
            code: db.load_traffic(cur, code, start, end, scope=scope) for code in codes
        }
        services = db.load_services_batch(cur, clients, start, end)
        traffic = db.load_traffic_batch(cur, codes, start, end, scope=scope)
        self.assertEqual(list(services), list(codes))
        self.assertEqual(list(traffic), list(codes))
        self.assertEqual(services, expected_services)
        self.assertEqual(traffic, expected_traffic)
        for code in codes:
            self.assertEqual(list(services[code]), list(expected_services[code]))
            # Dict comparison verifies all fields; list comparison also verifies row order.
            self.assertEqual([list(r) for r in traffic[code]],
                             [list(r) for r in expected_traffic[code]])
        return services, traffic, scope

    def insert_client(self, cur, code, active=True):
        cur.execute('INSERT INTO billing."Client" (code,name,active) VALUES (%s,%s,%s) RETURNING id',
                    (code, 'Demo QA', active))
        client_id = cur.fetchone()['id']
        cur.execute('''INSERT INTO billing."ClientService" (client_id,code,name)
                       VALUES (%s,'ALL','Demo QA') RETURNING id''', (client_id,))
        service_id = cur.fetchone()['id']
        cur.execute('''INSERT INTO billing."TieredTariff"
                       (client_service_id,measurement_type,unit_size,valid_from)
                       VALUES (%s,'MESSAGE',1000,'2025-01-01') RETURNING id''', (service_id,))
        tariff_id = cur.fetchone()['id']
        cur.execute('''INSERT INTO billing."TariffZone" (tiered_tariff_id,from_units,unit_price)
                       VALUES (%s,1,100)''', (tariff_id,))

    def insert_rows(self, cur, day, records):
        cur.executemany('''INSERT INTO billing.stat_enriched
            (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count)
            VALUES (%s,%s,'MVT',%s,%s,%s)''', [(day,*r) for r in records])

    def test_batch_matches_legacy_in_same_readonly_snapshot(self):
        with db.transaction(self.dsn) as cur:
            cur.execute('SHOW transaction_read_only')
            self.assertEqual(cur.fetchone()['transaction_read_only'], 'on')
            services, traffic, scope = self.compare_rows(cur, DEMO_CODES)
            self.assertEqual([len(services[c]) for c in DEMO_CODES], [3,1,8,1])
            self.assertEqual([len(traffic[c]) for c in DEMO_CODES], [3,3,6,3])
            self.assertEqual(scope.diagnostics['source']['rows'], 22)
            self.assertEqual(sum(r['symbols'] for r in traffic['C3']), 1499001)

    def test_case_exact_aliases_and_multiple_labels_aggregate_without_mixing(self):
        day = date(2026, 10, 4)
        with db.transaction(self.dsn, write=True) as cur:
            try:
                for code in ('a1','A10','EMPTY'):
                    self.insert_client(cur, code)
                self.insert_rows(cur, day, [
                    (' A1 ',2,2,0), ('Legacy',3,3,0), ('A1',5,5,0),
                    ('legacy',7,7,0), ('Carrier (a1)',11,11,0),
                    ('A10',13,13,0), ('Carrier (A10)',17,17,0),
                    ('B2',19,19,0), ('X9',23,23,0), ('Другой трафик',29,29,0),
                    ('A1',0,31,0),  # ineligible row; must not appear in detail
                ])
                _, traffic, scope = self.compare_rows(
                    cur, ('a1','EMPTY','A10','A1'), day, day,
                    aliases={'Legacy':'A1','legacy':'a1'})
                self.assertEqual({c:sum(r['written'] for r in rows) for c,rows in traffic.items()},
                                 {'a1':18,'EMPTY':0,'A10':30,'A1':10})
                self.assertEqual([len(traffic[c]) for c in ('a1','A10','A1')], [1,1,1])
                self.assertEqual([traffic[c][0]['source_rows'] for c in ('a1','A10','A1')], [2,2,3])
                self.assertEqual(scope.diagnostics['statuses']['inactive']['paid'], 23)
                self.assertEqual(scope.diagnostics['statuses']['nonselected']['paid'], 19)
                self.assertEqual(scope.diagnostics['statuses']['other_traffic']['paid'], 29)
                self.assertNotIn('X9', traffic)
                self.assertNotIn('B2', traffic)
            finally:
                cur.connection.rollback()

    def test_unknown_zero_and_ambiguous_alias_fail_preflight_without_raw_label(self):
        day = date(2026, 11, 4)
        with db.transaction(self.dsn, write=True) as cur:
            try:
                self.insert_rows(cur, day, [('SYNTHETIC_UNKNOWN_LABEL',0,0,0)])
                with self.assertRaisesRegex(BillingError, 'нет точного соответствия') as error:
                    db.validate_payers(cur, day, day, selected=['A1','B2'])
                self.assertNotIn('SYNTHETIC_UNKNOWN_LABEL', str(error.exception))
                with self.assertRaisesRegex(BillingError,'payer_aliases'):
                    db.validate_payers(cur, day, day, selected=['A1'], aliases={'Carrier (B2)':'A1'})
            finally:
                cur.connection.rollback()

    def test_per_client_reconciliation_detects_balanced_global_mismatch(self):
        with db.transaction(self.dsn) as cur:
            scope = db.validate_payers(cur, START, END, selected=('A1','B2'))
            expected = deepcopy(scope.expected)
            expected['A1']['eligible_written'] += 1
            expected['B2']['eligible_written'] -= 1
            # The global written total is unchanged; reconciliating only global sum would pass.
            with self.assertRaisesRegex(BillingError, '(A1|B2).*не совпадает'):
                db.load_traffic_batch(cur, ('A1','B2'), START, END,
                                      scope=replace(scope, expected=expected))
            with self.assertRaisesRegex(BillingError, 'не относится'):
                db.load_traffic_batch(cur, ('A1','D4'), START, END, scope=scope)
            with self.assertRaisesRegex(BillingError, 'не относится'):
                db.load_traffic_batch(cur, ('A1','B2'), START, date(2026,6,29), scope=scope)

    def test_damaged_scope_duplicate_labels_fail_even_without_source_rows(self):
        day = date(2027, 1, 4)
        with db.transaction(self.dsn) as cur:
            scope = db.validate_payers(cur, day, day, selected=('A1','B2'))
            self.assertEqual(scope.labels, {'A1':(), 'B2':()})
            # Artificial map corruption: no source rows, so reconciliation alone would pass.
            for labels in ({'A1':('A1',), 'B2':('A1',)},
                           {'A1':('A1','A1'), 'B2':()}):
                with self.subTest(labels=labels):
                    with self.assertRaisesRegex(BillingError, 'неоднозначная карта'):
                        db.load_traffic_batch(cur, ('A1','B2'), day, day,
                                              scope=replace(scope, labels=labels))

    def test_repeatable_read_excludes_concurrent_insert_after_preflight(self):
        day = date(2027, 2, 4)
        with db.transaction(self.dsn, write=True) as cur:
            self.insert_rows(cur, day, [('A1',2,2,0), ('B2',3,3,0)])
        try:
            with db.transaction(self.dsn) as cur:
                scope = db.validate_payers(cur, day, day, selected=('A1','B2'))
                with db.transaction(self.dsn, write=True) as writer:
                    self.insert_rows(writer, day, [('A1',5,5,0)])
                batch = db.load_traffic_batch(cur, ('A1','B2'), day, day, scope=scope)
                for code in ('A1','B2'):
                    self.assertEqual(batch[code], db.load_traffic(cur,code,day,day,scope=scope))
                self.assertEqual([sum(r['written'] for r in batch[c]) for c in ('A1','B2')], [2,3])
            # A fresh transaction sees the committed insert, proving it actually happened.
            with db.transaction(self.dsn) as cur:
                scope = db.validate_payers(cur, day, day, selected=('A1','B2'))
                batch = db.load_traffic_batch(cur, ('A1','B2'), day, day, scope=scope)
                self.assertEqual([sum(r['written'] for r in batch[c]) for c in ('A1','B2')], [7,3])
        finally:
            with db.transaction(self.dsn, write=True) as cur:
                cur.execute('DELETE FROM billing.stat_enriched WHERE received_date=%s', (day,))

    def test_negative_and_null_counters_match_legacy(self):
        day = date(2026, 12, 4)
        with db.transaction(self.dsn, write=True) as cur:
            try:
                # A compensating positive row must not hide a negative source row; preserve bool_or.
                self.insert_rows(cur, day, [
                    ('A1',-5,-3,0), ('A1',7,7,0), ('A1',None,None,100),
                    ('B2',0,123,0), ('B2',None,None,200), ('B2',3,None,None),
                ])
                _, traffic, scope = self.compare_rows(cur, ('B2','A1'), day, day)
                self.assertTrue(any(r['has_negative'] for r in traffic['A1']))
                self.assertFalse(any(r['has_negative'] for r in traffic['B2']))
                self.assertEqual(sum(r['paid'] for r in traffic['A1']), 2)
                self.assertEqual(sum(r['written'] for r in traffic['A1']), 4)
                self.assertEqual(scope.expected['B2']['eligible_written'], 0)
                self.assertEqual(scope.expected['B2']['null_written'], 2)
            finally:
                cur.connection.rollback()

    def test_duplicate_tariff_and_no_cover_name_correct_client(self):
        with db.transaction(self.dsn, write=True) as cur:
            try:
                catalog = db.clients(cur)
                selected = {c:catalog[c] for c in ('A1','B2')}
                cur.execute('''INSERT INTO billing."FixedTariff"(client_service_id,amount,valid_from)
                               VALUES (2,100,'2026-06-05')''')
                with self.assertRaisesRegex(BillingError, 'B2.*один тариф'):
                    db.load_services_batch(cur, selected, START, END)
            finally:
                cur.connection.rollback()
        with db.transaction(self.dsn, write=True) as cur:
            try:
                catalog = db.clients(cur)
                selected = {c:catalog[c] for c in ('B2','A1')}
                cur.execute('''UPDATE billing."TieredTariff" SET valid_from='2026-06-02'
                               WHERE client_service_id=1''')
                with self.assertRaisesRegex(BillingError, 'A1.*не покрывает'):
                    db.load_services_batch(cur, selected, START, END)
            finally:
                cur.connection.rollback()

    def test_no_active_service_name_correct_client(self):
        with db.transaction(self.dsn, write=True) as cur:
            try:
                catalog = db.clients(cur)
                selected = {c:catalog[c] for c in ('B2','A1')}
                cur.execute('UPDATE billing."ClientService" SET active=false WHERE client_id=1')
                with self.assertRaisesRegex(BillingError, 'A1.*нет действующих услуг'):
                    db.load_services_batch(cur, selected, START, END)
            finally:
                cur.connection.rollback()

    def test_readonly_engine_matches_legacy_complete_financial_results(self):
        rules = profiles(ROOT/'profiles.demo.json')
        req = request(*DEMO_CODES)
        with db.transaction(self.dsn) as cur:
            catalog = db.clients(cur)
            scope = db.validate_payers(cur, req.start, req.end, selected=req.clients,
                                       aliases=db.payer_aliases(rules))
            legacy = []
            for code in req.clients:
                bill = calculate(catalog[code], db.load_services(cur,catalog[code],req.start,req.end),
                                 rules[code], db.load_traffic(cur,code,req.start,req.end,scope=scope),req)
                if rules[code].double_signature:
                    bill['extra'] = db.load_extra(cur,code,req.start,req.end,demo=True)
                legacy.append(bill)
        result = run(self.dsn,rules,req,demo=True)
        self.assertIsNone(result['run_id'])
        self.assertEqual(result['bills'], legacy)
        self.assertEqual(result['payer_diagnostics'], scope.diagnostics)
        self.assertEqual((result['net'],result['vat'],result['total']),
                         (Decimal('96945'),Decimal('19389'),Decimal('116334')))
        self.assertEqual([b['net'] for b in result['bills']], [13530,13870,55675,13870])

    def test_query_count_is_constant_except_explicit_extra_sql(self):
        rules = profiles(ROOT/'profiles.demo.json')
        original = db._Cursor.execute
        counts = {}
        for codes in [('A1',),('A1','B2','D4'),('A1','B2','C3','D4')]:
            calls = Counter()
            def counted(cursor, query, vars=None):
                calls['execute'] += 1
                return original(cursor, query, vars)
            with patch.object(db._Cursor,'execute',counted):
                run(self.dsn,rules,request(*codes),demo=True)
            counts[codes] = calls['execute']
        self.assertEqual(counts[('A1',)], counts[('A1','B2','D4')])
        self.assertEqual(counts[('A1','B2','C3','D4')], counts[('A1',)] + 1)
        self.assertLessEqual(counts[('A1',)], 7)

    def test_api_control_and_persist_remain_separate(self):
        # Private cluster per test: no dependency on test execution order or persisted runs elsewhere.
        with sandbox() as dsn:
            rules = profiles(ROOT/'profiles.demo.json')
            req = request('C3','A1')
            app = create_app(dsn,rules,True)
            with TestClient(app,base_url='http://localhost') as client:
                resp = client.post('/api/calculate',json=req.model_dump(mode='json'))
                self.assertEqual(resp.status_code, 200)
                bills = resp.json()['bills']
                self.assertEqual([b['client']['code'] for b in bills], ['C3','A1'])
                self.assertEqual([Decimal(str(b['total'])) for b in bills], [66810,16644])
            with db.transaction(dsn) as cur:
                cur.execute('SELECT count(*) AS n FROM billing."BillingRun"')
                self.assertEqual(cur.fetchone()['n'], 0)
            saved = run(dsn,rules,req,persist=True,demo=True)
            with db.transaction(dsn) as cur:
                cur.execute('''SELECT count(*) AS n,sum(amount) AS net FROM billing."BillingResult"
                               WHERE billing_run_id=%s''', (saved['run_id'],))
                self.assertEqual(dict(cur.fetchone()), {'n':9,'net':Decimal('69545')})
            with self.assertRaisesRegex(BillingError,'уже сохранён черновик'):
                run(dsn,rules,req,persist=True,demo=True)
