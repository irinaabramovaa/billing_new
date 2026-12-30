"""Paging on immutable preview snapshots; no production DB or office files."""
from datetime import date
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from billing.snapshots import Snapshots, _daily_traffic
from billing.web import create_app


class StatisticsPaging(TestCase):
    def setUp(self):
        self.store = Snapshots()
        self.params = dict(start='2026-06-01',end='2026-06-30',clients=['A','B'],vat_percent=20,usd_rate=90)
        self.traffic = [self.row(i) for i in range(205)]
        self.traffic.append(dict(self.traffic[0], paid=7))
        self.traffic.append(dict(self.traffic[0], included=False, route_status='excluded',route_reason='before_service_start'))
        self.raw = dict(request={}, bills=[dict(client={'code':'A'}, traffic=self.traffic,
                    services=[{'code':'MVL','kind':'symbols'},{'code':'ZERO','kind':'symbols'}], excluded=1,
                    extra={'private':'hidden'}, internal_data='hidden'),
                  dict(client={'code':'B'},traffic=[],services=[],excluded=0)])
        self.app = create_app('not-a-db',{},True,snapshots=self.store)
        self.http = self.enterContext(TestClient(self.app, base_url='http://localhost'))

    @staticmethod
    def row(i):
        return dict(day=date(2026,6,1), smi=f'T{i}',gateway='GW',has_symbols=True,service='MVL',
                    included=True,route_status='included',route_reason='included',
                    paid=2**53+i,written=i,symbols=i+1,sender='private-address')

    def calculate(self):
        with patch('billing.web.run', return_value=self.raw), \
             patch('billing.web.check_act',return_value={'act_available':True,'act_error':''}):
            response=self.http.post('/api/calculate',json=self.params)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def page(self, token, **kwargs):
        return self.http.post('/api/statistics',json=dict(snapshot=token,client='A',page=1)|kwargs)

    def test_summary_exact_pages_no_requery_and_snapshot_isolation(self):
        with patch('billing.snapshots._daily_traffic',wraps=_daily_traffic) as aggregate:
            public=self.calculate()
            self.assertEqual(aggregate.call_count,2)
            b=public['bills'][0]
            self.assertEqual(b['traffic_count'],206)
            self.assertNotIn('traffic',b)
            self.assertNotIn('extra',b)
            self.assertNotIn('daily_traffic',b)
            self.assertNotIn('internal_data',b)
            self.assertEqual(b['symbol_sent'],{'MVL':str(sum(2**53+i for i in range(205))+7),'ZERO':'0'})
            expected=list(_daily_traffic(self.traffic))
            self.traffic[0]['paid']=0
            self.traffic.clear()
            token=public['snapshot']
            with patch('billing.repository.transaction',side_effect=AssertionError('unexpected DB read')):
                rows=[]
                for i,n in [(1,100),(2,100),(3,6)]:
                    response=self.page(token,page=i)
                    self.assertEqual(response.status_code,200,response.text)
                    part=response.json()
                    self.assertEqual((part['client'],part['page'],part['page_size'],part['total']),('A',i,100,206))
                    self.assertEqual(len(part['rows']),n)
                    self.assertNotIn('private-address',response.text)
                    rows.extend(part['rows'])
                self.assertEqual(aggregate.call_count,2)
            self.assertEqual(rows,[dict(r,day=r['day'].isoformat(),**{k:str(r[k]) for k in ('paid','written','symbols')}) for r in expected])
            self.assertEqual(sum(r['source_groups'] for r in rows),207)
            self.assertEqual(sum(r['source_groups'] for r in rows if not r['included']),1)
            self.assertGreater(self.store.used_bytes,0)
            with self.store.borrow(token) as snapshot:
                daily=snapshot.result['bills'][0]['daily_traffic']
                self.assertIsInstance(daily,tuple)
                with self.assertRaises(TypeError):
                    daily[0]['paid']=0

    def test_invalid_bounds_foreign_expired_and_empty(self):
        token=self.calculate()['snapshot']
        empty=self.page(token,client='B').json()
        self.assertEqual(empty,dict(client='B',page=1,page_size=100,total=0,rows=[]))
        for fields in [dict(client='B',page=2),dict(page=4),dict(page=0),dict(page=True),
                       dict(page='1'),dict(page=1.0),dict(page_size=201),dict(page_size=0),
                       dict(page_size=True),dict(page_size='20'),dict(client='C'),dict(client=' A'),
                       dict(snapshot=' x'+'x'*31),dict(snapshot='x'*32),dict(extra='x')]:
            with self.subTest(fields=fields):
                result=self.page(token,**fields)
                self.assertEqual(result.status_code,422,result.text)
                self.assertNotIn(token,result.text)
        with patch('billing.snapshots.monotonic',return_value=10**30):
            response=self.page(token)
            self.assertEqual(response.status_code,422)
            self.assertNotIn(token,response.text)

    def test_paging_lease_and_safe_api_log(self):
        from billing.snapshots import statistics_page
        token=self.calculate()['snapshot']
        used=self.store.used_bytes
        def expire_during_page(*args):
            # Worker owns lease while assembling response; expiry removes lookup
            # but memory stays accounted until serialization completes.
            self.assertEqual(self.store.items[token].pins,1)
            with patch('billing.snapshots.monotonic',return_value=10**30):
                self.assertEqual(self.store.used_bytes,used)
                self.assertNotIn(token,self.store.items)
            return statistics_page(*args)
        with patch('billing.web.statistics_page',side_effect=expire_during_page), \
             self.assertLogs('uvicorn.error.billing',level='INFO') as logs:
            response=self.page(token)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.store.used_bytes,0)
        log=' '.join(logs.output)
        self.assertIn('operation=statistics',log)
        self.assertNotIn(token,log)
        self.assertNotIn('private-address',log)
        self.assertEqual(self.page(token).status_code,422)

    def test_statistics_frequency_and_request_body_guards(self):
        from billing.operations import Capacity, LIMITS, Limit
        token=self.calculate()['snapshot']
        capacity=Capacity(dict(LIMITS,statistics=Limit(1,1,15)))
        app=create_app('not-a-db',{},True,snapshots=self.store,capacity=capacity)
        body=dict(snapshot=token,client='A',page=1,page_size=100)
        with TestClient(app,base_url='http://localhost') as client:
            foreign=client.post('/api/statistics',json=body,headers={'Origin':'http://example.invalid'})
            self.assertEqual(foreign.status_code,403)
            # Rejected foreign origin did not consume the statistics quota.
            self.assertEqual(client.post('/api/statistics',json=body).status_code,200)
            busy=client.post('/api/statistics',json=body)
            self.assertEqual(busy.status_code,429)
            self.assertGreaterEqual(int(busy.headers['Retry-After']),1)
            self.assertNotIn(token,busy.text)
        # A separate budget, so body overflow is checked instead of frequency.
        with TestClient(create_app('not-a-db',{},True,snapshots=self.store),base_url='http://localhost') as client:
            large=client.post('/api/statistics',json=dict(body,padding='x'*17000))
            self.assertEqual(large.status_code,413)
            self.assertNotIn(token,large.text)
