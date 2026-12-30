"""Independent proration oracle, synthetic DB and office export regressions."""
from datetime import date
from decimal import Decimal as D
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree as ET
from openpyxl import load_workbook

from billing import repository as db
from billing.calculators import registry
from billing.calculators.base import Calculator, Result
from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.excel import excel
from billing.models import profiles
from billing.pricing import BillingError
from billing.proration import fixed_days
from billing.report_data import act_data
from billing.word import W, paragraph_text, word
from tests.test_amount_words import fixture, table_rows
from tests.test_calculation import request


def oracle(monthly_price, rate, days, month_days):
    """Integer cent rounding of exact fraction; no production pricing helper."""
    cents = Fraction(D(monthly_price)) * Fraction(D(rate)) * days * 100 / month_days
    quotient, remainder = divmod(cents.numerator, cents.denominator)
    if remainder * 2 >= cents.denominator:
        quotient += 1
    return D(quotient).scaleb(-2)


def charges(bill):
    return {s['code']:s for s in bill['services']}


class FixedDays(TestCase):
    def test_calendar_lengths_and_inclusive_overlap(self):
        for start,end,expected in [
            (date(2026,2,1),date(2026,2,28),28),
            (date(2028,2,1),date(2028,2,29),29),
            (date(2026,6,1),date(2026,6,30),30),
            (date(2026,7,1),date(2026,7,31),31),
        ]:
            with self.subTest(start=start):
                self.assertEqual(fixed_days(start,end,start,end),(expected,expected))
                self.assertEqual(fixed_days(end,end,start,end),(1,expected))
        self.assertEqual(fixed_days(date(2026,6,10),date(2026,6,20),date(2026,6,15),date(2026,6,25)),(6,30))
        self.assertEqual(fixed_days(date(2026,6,10),date(2026,6,20),date(2026,6,21),date(2026,6,25)),(0,30))

    def test_invalid_calendar_and_inverted_intervals_rejected(self):
        for args in ((date(2026,6,20),date(2026,6,10),date(2026,6,1),date(2026,6,30)),
                     (date(2026,6,1),date(2026,6,30),date(2026,6,30),date(2026,6,1)),
                     (date(2026,6,1),date(2026,6,30),date(2026,6,1),date(2026,7,1))):
            with self.subTest(args=args), self.assertRaises(BillingError):
                fixed_days(*args)


class FixedProration(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        self.rules = profiles(ROOT/'profiles.demo.json')
        # Every test supplies an explicit synthetic USD rate for demo. Unexpected
        # external quote calls must fail independent of network availability.
        self.enterContext(patch('billing.engine.usd_on',side_effect=AssertionError('unexpected quote')))
        self.enterContext(patch('billing.cbr.urlopen',side_effect=AssertionError('unexpected network')))

    def bill(self, code, *, dsn=None, **kw):
        return run(dsn or self.dsn,self.rules,request(code,**kw),demo=True)['bills'][0]

    def assert_fixed(self,s,price,rate,days,month_days):
        self.assertEqual(s['calculation']['id'],'fixed')
        self.assertEqual(s['calculation']['version'],'1.1')
        self.assertIn(f'Дни действия: {days}/{month_days}',s['calculation']['explanation'])
        self.assertEqual((s['units'],s['volume']),(1,None))
        self.assertEqual(s['parts'][0]['qty'],1)
        self.assertEqual(s['parts'][0]['price'],D(price))  # monthly tariff unchanged
        expected = oracle(price,rate,days,month_days)
        self.assertEqual(s['amount'],expected)
        self.assertEqual(sum(p['amount'] for p in s['parts']),expected)

    def test_full_month_reference_unchanged(self):
        result = run(self.dsn,self.rules,request('A1','B2','C3','D4'),demo=True)
        self.assertEqual((result['net'],result['vat'],result['total']),(96945,19389,116334))
        bills = {b['client']['code']:charges(b) for b in result['bills']}
        for code,price in (('ACCESS','50'),('ADDR1','15'),('ADDR2','20')):
            self.assert_fixed(bills['C3'][code],price,'90',30,30)
        self.assert_fixed(bills['D4']['MONTH'],'800','1',30,30)

    def test_one_day_month_lengths_minimum_and_zero_traffic_unchanged(self):
        for day,month_days,expected in [('2026-02-01',28,'28.57'),('2028-02-29',29,'27.59'),
                                        ('2026-06-02',30,'26.67'),('2026-07-02',31,'25.81')]:
            with self.subTest(day=day):
                bill = self.bill('D4',start=day,end=day)
                self.assertEqual(bill['traffic'],[])
                s = charges(bill)
                self.assert_fixed(s['MONTH'],'800','1',1,month_days)
                self.assertEqual(s['MONTH']['amount'],D(expected))
                self.assertEqual((s['BAG']['volume'],s['BAG']['units'],s['BAG']['amount']),(0,0,500))
                self.assertEqual(bill['net'],500+D(expected))

    def test_fixed_service_active_interval_and_request_intersection(self):
        with sandbox() as dsn:
            with db.transaction(dsn,write=True) as cur:
                cur.execute('''UPDATE billing."ClientService" SET valid_from='2026-06-10',valid_to='2026-06-20'
                               WHERE code='MONTH' AND client_id=4''')
                self.assertEqual(cur.rowcount,1)
            for start,end,days,expected in [('2026-06-01','2026-06-30',11,'293.33'),
                                             ('2026-06-15','2026-06-25',6,'160.00'),
                                             ('2026-06-20','2026-06-20',1,'26.67')]:
                with self.subTest(start=start,end=end):
                    bill = self.bill('D4',dsn=dsn,start=start,end=end)
                    monthly = charges(bill)['MONTH']
                    self.assert_fixed(monthly,'800','1',days,30)
                    self.assertEqual(monthly['amount'],D(expected))
                    self.assertEqual(monthly['first'],max(date.fromisoformat(start),date(2026,6,10)))
                    self.assertEqual(monthly['last'],min(date.fromisoformat(end),date(2026,6,20)))
            expired = self.bill('D4',dsn=dsn,start='2026-06-21',end='2026-06-29')
            self.assertNotIn('MONTH',charges(expired))
            self.assertEqual(expired['net'],500)  # full minimum still applies

    def test_partial_usd_excel_and_word_amount_words(self):
        req = request('C3',start='2026-06-01',end='2026-06-07',usd_rate='92.123456')
        result = run(self.dsn,self.rules,req,demo=True)
        bill = result['bills'][0]
        s = charges(bill)
        for code,price in (('ACCESS','50'),('ADDR1','15'),('ADDR2','20')):
            self.assert_fixed(s[code],price,'92.123456',7,30)
        self.assertEqual((s['MVL1']['amount'],s['MVL2']['amount']),(D('22109.63'),D('13818.52')))
        self.assertEqual((bill['net'],bill['vat'],bill['total']),(D('47755.26'),D('9551.05'),D('57306.31')))
        detail = excel(bill,result['request'])
        formulas = load_workbook(BytesIO(detail))
        cached = load_workbook(BytesIO(detail),data_only=True)
        g8,g9 = formulas.active['G8'].value,formulas.active['G9'].value
        self.assertEqual(g8,"=ROUND(15.00*'справочное'!$B$1*7/30,2)+ROUND(20.00*'справочное'!$B$1*7/30,2)")
        self.assertEqual(g9,"=ROUND('справочное'!C6*'справочное'!$B$1*7/30,2)")
        self.assertEqual(D(str(cached.active['G8'].value)),D('752.34'))
        self.assertEqual(D(str(cached.active['G9'].value)),D('1074.77'))
        self.assertEqual(D(str(cached.active['G10'].value)),D('37755.26'))
        self.assertEqual(D(str(cached['справочное']['C6'].value)),D('50'))  # monthly price, not prorated
        rows = act_data(bill,result['request'])
        self.assertEqual(sum(t['net'] for t in rows['totals'].values()),bill['net'])
        self.assertEqual(sum(t['gross'] for t in rows['totals'].values()),bill['total'])
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root/'demo.docx'
        fixture(path, ['vvl','mvl','address','connection'])
        data = word(bill,result['request'],demo=True,template=path.read_bytes())
        with ZipFile(BytesIO(data)) as archive:
            doc = ET.fromstring(archive.read('word/document.xml'))
            text = paragraph_text(doc)
            self.assertNotIn('{{',text)
            self.assertIn('Пятьдесят семь тысяч триста шесть рублей 31 копейка',text)
            table = doc.find(W+'body').find(W+'tbl')
            self.assertEqual(table_rows(table)[1:], [['Сумма с НДС','57 306,31'],
                ['Без НДС','47 755,26'],['НДС','9 551,05']])

    def test_each_address_rounds_once_and_individually_different_intervals(self):
        # Synthetic half-kopeck monthly tariffs after division are deliberate.
        # Both .15 USD / 30 are .005: two charges independently become .01 + .01,
        # not .01 after summing unrounded values. Rate .999 proves monthly
        # conversion must not be rounded to .15 before division.
        with sandbox() as dsn:
            with db.transaction(dsn,write=True) as cur:
                cur.execute('''UPDATE billing."FixedTariff" SET amount=0.15
                    WHERE client_service_id IN (6,7,9)''')
                self.assertEqual(cur.rowcount,3)
                cur.execute('''UPDATE billing."ClientService" SET valid_from='2026-06-01',valid_to='2026-06-01'
                    WHERE id=7''')
                cur.execute('''UPDATE billing."ClientService" SET valid_from='2026-06-02',valid_to='2026-06-02'
                    WHERE id=9''')
                cur.execute('''UPDATE billing."ClientService" SET valid_from='2026-06-01',valid_to='2026-06-03'
                    WHERE id=6''')
            for rate,amount in [('1','0.01'),('0.999','0.00')]:
                with self.subTest(rate=rate):
                    req = request('C3',start='2026-06-01',end='2026-06-05',usd_rate=rate)
                    result = run(dsn,self.rules,req,demo=True)
                    s = charges(result['bills'][0])
                    for code in ('ADDR1','ADDR2'):
                        self.assert_fixed(s[code],'0.15',rate,1,30)
                        self.assertEqual(s[code]['amount'],D(amount))
                    self.assert_fixed(s['ACCESS'],'0.15',rate,3,30)
                    detail = excel(result['bills'][0],result['request'])
                    cached = load_workbook(BytesIO(detail),data_only=True)
                    self.assertEqual(D(str(cached.active['G8'].value)),D(amount)*2)
            with db.transaction(dsn,write=True) as cur:
                cur.execute('UPDATE billing."ClientService" SET valid_to=\'2026-06-03\' WHERE id=9')
            req = request('C3',start='2026-06-01',end='2026-06-05',usd_rate='1')
            result = run(dsn,self.rules,req,demo=True)
            s = charges(result['bills'][0])
            self.assert_fixed(s['ADDR1'],'0.15','1',1,30)
            self.assert_fixed(s['ADDR2'],'0.15','1',2,30)
            book = load_workbook(BytesIO(excel(result['bills'][0],result['request'])))
            expr = book.active['G8'].value
            self.assertEqual(expr.count('ROUND('),2)
            self.assertIn('*1/30,2)',expr)
            self.assertIn('*2/30,2)',expr)

    def test_custom_address_calculator_is_not_prorated_by_standard_module(self):
        def custom(ctx, params):
            return Result(units=1,parts=[dict(label='Custom',qty=1,price=D('123.45'),amount=D('123.45'))],
                          amount=D('123.45'),explanation='Synthetic custom fee')
        with patch.dict(registry._modules):
            registry.register(Calculator('test_address','Test','1',frozenset({'address'}),custom))
            self.rules['C3'].rules['ADDR1'].calculator = 'test_address'
            req = request('C3',start='2026-06-01',end='2026-06-07',usd_rate='90')
            result = run(self.dsn,self.rules,req,demo=True)
            s = charges(result['bills'][0])
            self.assertEqual(s['ADDR1']['amount'],D('123.45'))
            self.assertEqual(s['ADDR1']['calculation']['id'],'test_address')
            self.assert_fixed(s['ADDR2'],'20','90',7,30)
            detail = excel(result['bills'][0],result['request'])
            book = load_workbook(BytesIO(detail))
            cached = load_workbook(BytesIO(detail),data_only=True)
            self.assertTrue(book.active['G8'].value.startswith('=123.45+ROUND('))
            self.assertEqual(D(str(cached.active['G8'].value)),D('543.45'))
