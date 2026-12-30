"""Server-selected USD rate through real demo PostgreSQL and API; no CBR network."""
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from lxml import etree as ET
from openpyxl import load_workbook

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.models import Rule, profiles
from billing.snapshots import Snapshots
from billing.web import create_app
from billing.word import W, paragraph_text
from tests.test_act_availability import fixture
from tests.test_calculation import request

D = Decimal
END = date(2026,6,30)


def xml_quote(day, value='92,123456', nominal='1', code='USD'):
    return (f'<ValCurs Date="{day:%d.%m.%Y}"><Valute><CharCode>{code}</CharCode>'
            f'<Nominal>{nominal}</Nominal><Value>{value}</Value></Valute></ValCurs>').encode('ascii')


def official(day=END, *, rate='90', published=None):
    return dict(rate=rate, requested=day, published=published or day)


def synthetic_c3(path):
    """Minimal synthetic document with every legacy C3 service represented."""
    fixture(path)
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = ET.fromstring(parts['word/document.xml'])
    body = root.find(W+'body')
    text = ET.SubElement(ET.SubElement(ET.SubElement(body,W+'p'),W+'r'),W+'t')
    fields = ('mvl_amount','mvl_amount_nds','mvl_source_count','mvl_message_count',
              'summ_nds','abonent_paid','abonent_paid_nds','mq_paid','mq_paid_nds','total_amount_nds')
    text.text = ' | '.join('{{'+field+'}}' for field in fields)
    parts['word/document.xml'] = ET.tostring(root, encoding='utf-8')
    with ZipFile(path,'w') as archive:
        for name,value in parts.items():
            archive.writestr(name,value)


class ServerUsd(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        # Do not read actual client templates or mutate the checkout. The extra
        # SQL is the verified synthetic demo query; use only temporary fixtures.
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root/'static').mkdir()
        for mode in ('clients','demo'):
            for code in ('A1','B2','C3','D4'):
                path = self.root/'templates'/mode/code/'invoice.docx'
                if code=='C3':
                    synthetic_c3(path)
                    (path.parent/'double_signature.sql').write_bytes(
                        (ROOT/'templates/demo/C3/double_signature.sql').read_bytes())
                else:
                    fixture(path)
        self.enterContext(patch('billing.word.ROOT',self.root))
        self.enterContext(patch.object(db,'ROOT',self.root))
        self.rules = profiles(ROOT/'profiles.demo.json')
        # Default fail-closed mock: unexpected provider calls fail the test and
        # cannot contact external services. Individual cases override it.
        self.enterContext(patch('billing.cbr.urlopen',side_effect=AssertionError('unexpected network request')))
        self.store = Snapshots()
        self.client = self.enterContext(TestClient(
            create_app(self.dsn,self.rules,False,snapshots=self.store),base_url='http://localhost'))

    def post(self, codes=('C3',), **changes):
        return self.client.post('/api/calculate',json=request(*codes,usd_rate=None,**changes).model_dump(mode='json'))

    def post_rate(self, rate, codes=('C3',), **changes):
        req = request(*codes,usd_rate=rate,**changes)
        return self.client.post('/api/calculate',json=req.model_dump(mode='json'))

    def assert_info(self, result, day, value, published=None):
        self.assertEqual(D(result['request']['usd_rate']),D(value))
        self.assertEqual(result['usd_rate_info'],dict(source='cbr',rate=value,
            requested=day.isoformat(),published=(published or day).isoformat()))
        with self.store.borrow(result['snapshot']) as snapshot:
            self.assertEqual(snapshot.result['usd_rate_info'],dict(source='cbr',rate=value,
                requested=day,published=published or day))
            self.assertEqual(snapshot.result['request']['usd_rate'],D(value))

    def assert_rejected(self, resp, survivors=()):
        self.assertEqual(resp.status_code,422)
        self.assertNotIn('snapshot',resp.json())
        self.assertNotIn('вручную',resp.json()['error'].lower())
        self.assertEqual(set(self.store.items),set(survivors))

    def test_partial_weekend_and_nominal_automatic_official_rate(self):
        # 07.06.2026 is Sunday. The XML effective date may be earlier.
        last, published = date(2026,6,7), date(2026,6,5)
        with patch('billing.cbr.urlopen',return_value=BytesIO(xml_quote(published,'921,23456','10'))) as provider:
            resp = self.post(('C3',),end=last.isoformat())
        self.assertEqual(resp.status_code,200)
        provider.assert_called_once()
        self.assertIn('date_req=07/06/2026',str(provider.call_args.args[0]))
        result = resp.json()
        self.assert_info(result,last,'92.123456',published)
        # Independent arithmetic: only VVL 100 packages x 100 RUB during first
        # week; C3 transports 2 MCM x 120, 1 MCM x 150. Fixed 50+15+20 USD
        # are monthly charges, here separately rounded after conversion and 7/30 proration.
        expected = {'VVL':'10000','BSM':'0','BTM':'0','ACCESS':'1074.77',
                    'ADDR1':'322.43','MVL1':'22109.63','ADDR2':'429.91','MVL2':'13818.52'}
        bill = result['bills'][0]
        self.assertTrue(bill['act_available'])
        self.assertEqual({s['code']:D(s['amount']) for s in bill['services']},
                         {code:D(value) for code,value in expected.items()})
        for service in bill['services']:
            self.assertEqual(D(service['rate']),D('92.123456') if service['currency']=='USD' else D(1))
        self.assertEqual(D(result['net']),D('47755.26'))
        self.assertEqual(D(result['total']),D('57306.31'))

    def test_all_selected_usd_services_one_quote_and_demo_control_totals(self):
        # One official fetch for the entire calculation even with five USD
        # services and four clients, not one per service or payer.
        with patch('billing.engine.usd_on',return_value=official()) as quote:
            resp = self.post(('A1','B2','C3','D4'))
        quote.assert_called_once_with(END)
        self.assertEqual(resp.status_code,200)
        result = resp.json()
        self.assert_info(result,END,'90')
        self.assertEqual((D(result['net']),D(result['vat']),D(result['total'])),
                         (96945,19389,116334))
        self.assertEqual([D(b['total']) for b in result['bills']],[16644,16644,66810,16236])

    def test_rub_only_and_profile_future_usd_never_request_quote(self):
        # A profile with a genuine USD rule whose DB service starts next month
        # must not trigger CBR for June. C3 is also unselected.
        self.rules['A1'].rules['FUTURE'] = Rule(kind='fixed',currency='USD')
        with sandbox() as dsn:
            with db.transaction(dsn,write=True) as cur:
                cur.execute('''INSERT INTO billing."ClientService" (client_id,code,name,valid_from)
                    VALUES (1,'FUTURE','Synthetic','2026-07-01') RETURNING id''')
                service = cur.fetchone()['id']
                cur.execute('''INSERT INTO billing."FixedTariff" (client_service_id,amount,valid_from)
                    VALUES (%s,1,'2026-07-01')''',(service,))
            with TestClient(create_app(dsn,self.rules,False),base_url='http://localhost') as client, \
                    patch('billing.engine.usd_on',side_effect=AssertionError('unexpected quote')) as quote:
                for supplied in (None,'999'):
                    resp = client.post('/api/calculate',json=request('A1','B2',usd_rate=supplied).model_dump(mode='json'))
                    self.assertEqual(resp.status_code,200)
                    result = resp.json()
                    self.assertIsNone(result['request']['usd_rate'])
                    self.assertIsNone(result['usd_rate_info'])
                    self.assertEqual(D(result['total']),33288)
                quote.assert_not_called()

    def test_equal_rate_accepted_but_mismatch_rejected_before_traffic(self):
        with patch('billing.engine.usd_on',return_value=official()) as quote:
            good = self.post_rate('90.000000')
            self.assertEqual(good.status_code,200)
            result = good.json()
            self.assert_info(result,END,'90')
            # A different submitted course must not silently override server
            # data, load traffic, evict existing snapshot, or expose a token.
            used = self.store.used_bytes
            with patch.object(db,'load_traffic_batch',side_effect=AssertionError('traffic after mismatch')) as traffic:
                bad = self.post_rate('91')
            traffic.assert_not_called()
        self.assertEqual(quote.call_count,2)
        self.assert_rejected(bad,[result['snapshot']])
        self.assertEqual(self.store.used_bytes,used)

    def test_invalid_provider_payloads_and_network_reject_without_snapshot(self):
        samples = (b'<bad',xml_quote(END,code='EUR'),xml_quote(END,'NaN'),
                   xml_quote(END,'0'),xml_quote(END,'90','0'),
                   xml_quote(date(2026,7,1)),xml_quote(END,'1000000000'),
                   xml_quote(END,'0.0000001'),b'<ValCurs/>',
                   xml_quote(END).replace(b'</ValCurs>',b'<Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>1</Value></Valute></ValCurs>'),
                   xml_quote(END)+b' '*500001,
                   xml_quote(END,'90,1234567'),xml_quote(END,'100','3'),
                   xml_quote(END,'9e1'),xml_quote(END,'90','1e0'),
                   xml_quote(END).replace(b'</Value>',b'</Value><Value>1</Value>'),
                   xml_quote(END).replace(b'</Nominal>',b'</Nominal><Nominal>2</Nominal>'))
        for payload in samples:
            with self.subTest(payload=payload[:60]), patch('billing.cbr.urlopen',return_value=BytesIO(payload)) as provider:
                resp = self.post()
                self.assert_rejected(resp)
                provider.assert_called_once()
        with patch('billing.cbr.urlopen',side_effect=OSError('synthetic unreachable')):
            self.assert_rejected(self.post())
        self.assertEqual(self.store.used_bytes,0)

    def test_invalid_quote_contract_rejected_even_if_provider_is_patched(self):
        bogus = [None,{},official(date(2026,6,29)),official(published=date(2026,7,1)),
                 official(rate='0'),official(rate='NaN'),official(rate='1000000000'),
                 official(rate='0.1234567')]
        for value in bogus:
            with self.subTest(value=value), patch('billing.engine.usd_on',return_value=value):
                self.assert_rejected(self.post())
        self.assertEqual(self.store.used_bytes,0)

    def test_future_day_fails_before_network(self):
        with patch('billing.cbr.urlopen',side_effect=AssertionError('future day hit network')) as provider:
            resp = self.post(start='2099-12-01',end='2099-12-31')
        self.assert_rejected(resp)
        provider.assert_not_called()

    def test_snapshot_and_excel_preserve_rate_after_new_server_quote(self):
        with patch('billing.engine.usd_on',side_effect=[official(rate='90'),official(rate='99')]) as quote:
            first = self.post().json()
            second = self.post().json()
            self.assert_info(first,END,'90')
            self.assert_info(second,END,'99')
            self.assertEqual(D(first['total']),66810)
            self.assertEqual(D(second['total']),71940)
            # Export old only after the new quote: rendering must use frozen
            # applied rate, not re-fetch CBR or inspect latest calculation.
            for data,rate,mvl,act_total in ((first,90,42750,'66 810,00'),(second,99,47025,'71 940,00')):
                token = data['snapshot']
                detail = self.client.post('/api/export',json=dict(snapshot=token,client='C3',format='xlsx'))
                self.assertEqual(detail.status_code,200)
                book = load_workbook(BytesIO(detail.content),data_only=True)
                self.assertIn('30.06.2026',book['справочное']['A1'].value)
                self.assertEqual(D(str(book['справочное']['B1'].value)),rate)
                self.assertEqual(D(str(book.active['G10'].value)),mvl)
                act = self.client.post('/api/export',json=dict(snapshot=token,client='C3',format='act'))
                self.assertEqual(act.status_code,200)
                with ZipFile(BytesIO(act.content)) as archive:
                    text = paragraph_text(ET.fromstring(archive.read('word/document.xml')))
                    self.assertIn(act_total,text)
            self.assertEqual(quote.call_count,2)

    def test_demo_manual_rate_is_unchanged(self):
        with TestClient(create_app(self.dsn,self.rules,True),base_url='http://localhost') as client, \
                patch('billing.engine.usd_on',side_effect=AssertionError('demo hit server quote')) as quote:
            resp = client.post('/api/calculate',json=request('A1','B2','C3','D4',usd_rate='90').model_dump(mode='json'))
            self.assertEqual(resp.status_code,200)
            self.assertEqual(D(resp.json()['total']),116334)
            self.assertEqual(D(resp.json()['request']['usd_rate']),90)
            quote.assert_not_called()

    def test_demo_rate_preview_route_still_available_with_mocked_official_date(self):
        with TestClient(create_app(self.dsn,self.rules,True),base_url='http://localhost') as client, \
                patch('billing.cbr.urlopen',return_value=BytesIO(xml_quote(date(2026,6,26),'991,2500000','10'))) as provider:
            response = client.get('/api/rate?day=2026-06-28')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json(),dict(rate='99.125',requested='2026-06-28',published='2026-06-26'))
            provider.assert_called_once()
            self.assertIn('date_req=28/06/2026',str(provider.call_args.args[0]))

    def test_demo_auto_rate_exact_end_date_and_snapshot_detail(self):
        last, published = date(2026,6,7), date(2026,6,5)
        demo_store = Snapshots()
        req = request('C3',end=last.isoformat(),usd_rate=None)
        with TestClient(create_app(self.dsn,self.rules,True,snapshots=demo_store),base_url='http://localhost') as client, \
                patch('billing.cbr.urlopen',side_effect=[
                    BytesIO(xml_quote(published,'921,23456','10')),
                    BytesIO(xml_quote(published,'99')),
                ]) as provider:
            first = client.post('/api/calculate',json=req.model_dump(mode='json'))
            second = client.post('/api/calculate',json=req.model_dump(mode='json'))
            self.assertEqual((first.status_code,second.status_code),(200,200))
            self.assertEqual(provider.call_count,2)
            for call in provider.call_args_list:
                self.assertIn('date_req=07/06/2026',str(call.args[0]))
            for response, rate, net, total in ((first,'92.123456','47755.26','57306.31'),
                                                (second,'99','50573.50','60688.20')):
                data = response.json()
                token = data['snapshot']
                self.assertEqual(data['usd_rate_info'],dict(source='cbr',rate=rate,
                    requested='2026-06-07',published='2026-06-05'))
                self.assertEqual(D(data['request']['usd_rate']),D(rate))
                self.assertEqual(D(data['net']),D(net))
                self.assertEqual(D(data['total']),D(total))
                with demo_store.borrow(token) as frozen:
                    self.assertEqual(frozen.result['usd_rate_info']['published'],published)
                    self.assertEqual(frozen.result['request']['usd_rate'],D(rate))
                # Both snapshots exported after rate changed; no re-query.
                detail = client.post('/api/export',json=dict(snapshot=token,client='C3',format='xlsx'))
                self.assertEqual(detail.status_code,200)
                book = load_workbook(BytesIO(detail.content),data_only=True)
                self.assertIn('07.06.2026',book['справочное']['A1'].value)
                self.assertEqual(D(str(book['справочное']['B1'].value)),D(rate))
                doc = client.post('/api/export',json=dict(snapshot=token,client='C3',format='act'))
                self.assertEqual(doc.status_code,200)
            self.assertEqual(provider.call_count,2)

    def test_demo_auto_provider_failure_never_falls_back_to_90_or_token(self):
        store = Snapshots()
        req = request('C3',usd_rate=None).model_dump(mode='json')
        with TestClient(create_app(self.dsn,self.rules,True,snapshots=store),base_url='http://localhost') as client, \
                patch('billing.cbr.urlopen',side_effect=OSError('synthetic outage')) as provider:
            failed = client.post('/api/calculate',json=req)
            self.assertEqual(failed.status_code,422)
            self.assertNotIn('snapshot',failed.json())
            self.assertNotIn('вручную',failed.json()['error'].lower())
            self.assertEqual(store.used_bytes,0)
            self.assertFalse(store.items)
            provider.assert_called_once()

    def test_demo_auto_rub_only_does_not_call_official_provider(self):
        store = Snapshots()
        with TestClient(create_app(self.dsn,self.rules,True,snapshots=store),base_url='http://localhost') as client, \
                patch('billing.engine.usd_on',side_effect=AssertionError('unexpected quote')) as quote:
            resp = client.post('/api/calculate',json=request('A1','B2',usd_rate=None).model_dump(mode='json'))
            self.assertEqual(resp.status_code,200)
            data = resp.json()
            self.assertIsNone(data['usd_rate_info'])
            self.assertIsNone(data['request']['usd_rate'])
            self.assertEqual(D(data['total']),33288)
            quote.assert_not_called()
