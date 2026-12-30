"""F01/F02: тарифная единица, маршрутизация и сверка на синтетических данных."""
from contextlib import nullcontext
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from billing import engine
from billing.models import Profile, Request
from billing.pricing import BillingError
from billing.snapshots import Snapshots, preview, statistics_page

START=date(2026,6,1)
END=date(2026,6,30)
CLIENT={'id':1,'code':'X','name':'Тест'}
REQ=Request(start=START,end=END,clients=['X'],vat_percent=20,usd_rate=90)


def tariff(code, *, measure='MESSAGE', size=1000, first=START, last=END, fixed=False):
    return dict(id=code,name=code,fixed_id=1 if fixed else None,tiered_id=None if fixed else 1,
                measurement_type=measure,unit_size=size,first=first,last=last,amount=D(10),
                zones=[dict(from_units=1,to_units=None,unit_price=D(100))],minimum_amount=None)


def group(smi='BSM', day=START, *, written=1000, paid=1000, symbols=0, gateway=None):
    return dict(day=day,smi=smi,gateway=gateway,has_negative=False,has_symbols=symbols>0,
                written=written,paid=paid,symbols=symbols)


def profile(**rules):
    return Profile.model_validate({'rules':rules})


BASE={'VVL':{'kind':'messages'},'BSM':{'kind':'messages','smi':['BSM']}}


class RoutingIntegrity(TestCase):
    def test_incompatible_measurement_and_size(self):
        p=profile(VVL={'kind':'messages'})
        for measure,size in [('CHARACTER',1000),(None,1000),('unknown',1000),('MESSAGE',0),('MESSAGE',-1),('MESSAGE',True),('MESSAGE',1.5)]:
            with self.subTest(measure=measure,size=size), self.assertRaises(BillingError):
                engine.calculate(CLIENT,{'VVL':tariff('VVL',measure=measure,size=size)},p,[group()],REQ)
        # Размер пакета сообщений договорный, а не обязательно 1000.
        bill=engine.calculate(CLIENT,{'VVL':tariff('VVL',size=350)},p,[group()],REQ)
        self.assertEqual(bill['net'],D(300))

    def test_fixed_behavior_unchanged(self):
        p=profile(FEE={'kind':'fixed','act_section':'support'})
        b=engine.calculate(CLIENT,{'FEE':tariff('FEE',measure=None,size=None,fixed=True)},p,[],REQ)
        self.assertEqual(b['net'],D(10))
        with self.assertRaises(BillingError):engine.calculate(CLIENT,{'FEE':tariff('FEE')},p,[],REQ)

    def test_absent_specific_never_falls_through(self):
        with self.assertRaisesRegex(BillingError,'BSM.*Перенос'):
            engine.calculate(CLIENT,{'VVL':tariff('VVL')},profile(**BASE),[group()],REQ)
        b=engine.calculate(CLIENT,{'VVL':tariff('VVL')},profile(**BASE),[group('MVT')],REQ)
        self.assertEqual(b['net'],D(100))

    def test_ambiguous_message_smi_rejected_before_assignment(self):
        services={code:tariff(code) for code in BASE}
        for smi in ('\tBSM\t','BSM\n','\u00a0BSM','MVT\u2003','\t','BS\tM','B\nSM','B\u00a0SM','BS M'):
            with self.subTest(smi=smi):
                row=group(smi)
                with self.assertRaisesRegex(BillingError,'SMI.*пробельн') as error:
                    engine.calculate(CLIENT,services,profile(**BASE),[row],REQ)
                self.assertNotIn(smi,str(error.exception))
                self.assertNotIn('service',row)
                self.assertEqual(row['smi'],smi)

    def test_profile_smi_and_sql_compatible_normalization(self):
        # Обычные пробелы внутри явно заданного типа допустимы; неоднозначные
        # варианты не должны нормализоваться молча к другому тарифу.
        p=profile(VVL=BASE['VVL'],BSM={'kind':'messages','smi':['  bsm  ','PAX ACCEPTED ALL API']})
        self.assertEqual(p.rules['BSM'].smi,['BSM','PAX ACCEPTED ALL API'])
        rows=[group('BSM'),group('PAX ACCEPTED ALL API'),group('MVT'),group('OTHER TYPE')]
        services={code:tariff(code) for code in BASE}
        engine.calculate(CLIENT,services,p,rows,REQ)
        self.assertEqual([r['service'] for r in rows],['BSM','BSM','VVL','VVL'])
        for smi in ('BS\tM','BS\nM','B\u00a0SM'):
            with self.subTest(smi=smi),self.assertRaises(ValidationError):
                profile(VVL=BASE['VVL'],BSM={'kind':'messages','smi':[smi]})

    def test_ambiguous_spaced_smi_matches_compact_profile_keys_only_for_rejection(self):
        services={code:tariff(code) for code in ('VVL','PAX')}
        p=profile(VVL=BASE['VVL'],PAX={'kind':'messages','smi':['PAX ACCEPTED ALL API']})
        for smi in ('PAX  ACCEPTED ALL API','PAXACCEPTEDALLAPI','PAXACCEPTED ALL API'):
            with self.subTest(smi=smi):
                row=group(smi)
                with self.assertRaisesRegex(BillingError,'SMI.*пробельн'):
                    engine.calculate(CLIENT,services,p,[row],REQ)
                self.assertNotIn('service',row)
        # Если оба варианта настроены явно, остаётся точная привязка,
        # даже когда их варианты без пробелов совпадают.
        services['PAX2']=tariff('PAX2')
        p=profile(VVL=BASE['VVL'],PAX={'kind':'messages','smi':['PAX ACCEPTED ALL API']},
                  PAX2={'kind':'messages','smi':['PAXACCEPTEDALLAPI']})
        rows=[group('PAX ACCEPTED ALL API'),group('PAXACCEPTEDALLAPI'),group('SOME OTHER TYPE')]
        engine.calculate(CLIENT,services,p,rows,REQ)
        self.assertEqual([r['service'] for r in rows],['PAX','PAX2','VVL'])

    def test_missing_default_and_unknown_smi_fail_closed(self):
        with self.assertRaisesRegex(BillingError,'VVL.*unassigned'):
            engine.calculate(CLIENT,{'BSM':tariff('BSM')},profile(**BASE),[group('MVT')],REQ)
        with self.assertRaisesRegex(BillingError,'Не назначена услуга'):
            engine.calculate(CLIENT,{'BSM':tariff('BSM')},profile(BSM=BASE['BSM']),[group('MVT')],REQ)

    def test_dates_and_reconciliation(self):
        rows=[group(day=date(2026,6,d)) for d in (9,10,20,21)]+[group('MVT')]
        b=engine.calculate(CLIENT,{'VVL':tariff('VVL'),'BSM':tariff('BSM',first=date(2026,6,10),last=date(2026,6,20))},profile(**BASE),rows,REQ)
        self.assertEqual([r['route_reason'] for r in rows],['before_service_start','included','included','after_service_end','included'])
        self.assertEqual([s['volume'] for s in b['services']],[1000,2000])
        self.assertEqual(b['net'],D(300));self.assertEqual(b['excluded'],2)
        rec=b['routing_reconciliation'];self.assertEqual(rec['source']['groups'],5)
        self.assertEqual(rec['included']['written'],3000);self.assertEqual(rec['excluded']['written'],2000)
        self.assertEqual(rec['unassigned']['groups'],0)
        self.assertEqual(rec['excluded_reasons']['before_service_start']['groups'],1)
        self.assertEqual(rec['excluded_reasons']['after_service_end']['paid'],1000)
        for metric in ('groups','paid','written','symbols'):
            self.assertEqual(rec['source'][metric],rec['included'][metric]+rec['excluded'][metric])

    def test_preview_preserves_source_group_count(self):
        rows=[group(day=date(2026,6,1)),group(day=date(2026,6,1))]
        b=engine.calculate(CLIENT,{'VVL':tariff('VVL'),'BSM':tariff('BSM',first=date(2026,6,10))},profile(**BASE),rows,REQ)
        result=Snapshots().prepare({'bills':[b]}).result
        pub=preview(result,'id')['bills'][0]
        self.assertNotIn('traffic',pub)
        self.assertEqual(pub['traffic_count'],1)
        daily=statistics_page(result['bills'][0],1,100)['rows']
        self.assertEqual(len(daily),1)
        self.assertEqual(daily[0]['source_groups'],2)
        self.assertEqual(pub['excluded'],2)
        self.assertEqual(daily[0]['route_reason'],'before_service_start')
        self.assertEqual(pub['routing_reconciliation']['excluded']['paid'],2000)

    def test_symbol_priority_and_units_no_double_count(self):
        p=profile(**BASE,ACCESS={'kind':'connection','group':'MQ'},ADDR={'kind':'address','group':'MQ','gateway':'GW'},MVL={'kind':'symbols','group':'MQ','gateway':'GW'})
        services={'VVL':tariff('VVL'),'BSM':tariff('BSM'),'ACCESS':tariff('ACCESS',fixed=True),'ADDR':tariff('ADDR',fixed=True),'MVL':tariff('MVL',measure='CHARACTER',size=1000000)}
        rows=[group('BSM'),group('BSM',written=9,paid=9,symbols=5,gateway='GW')]
        b=engine.calculate(CLIENT,services,p,rows,REQ)
        self.assertEqual([r['service'] for r in rows],['BSM','MVL'])
        self.assertEqual([s['volume'] for s in b['services']],[0,1000,None,None,5])
        self.assertEqual(b['routing_reconciliation']['included']['symbols'],5)
        symbol_row=group('\tBSM\t',symbols=5,gateway='GW')
        engine.calculate(CLIENT,services,p,[symbol_row],REQ)
        self.assertEqual(symbol_row['service'],'MVL')
        for measure,size in [('MESSAGE',1000000),('CHARACTER',1000)]:
            services['MVL']=tariff('MVL',measure=measure,size=size)
            with self.assertRaises(BillingError):engine.calculate(CLIENT,services,p,rows,REQ)

    def test_duplicate_smi_even_if_one_rule_inactive(self):
        p=profile(**BASE,SECOND={'kind':'messages','smi':['BSM']})
        with self.assertRaisesRegex(BillingError,'входит в несколько услуг'):
            engine.calculate(CLIENT,{'BSM':tariff('BSM'),'VVL':tariff('VVL')},p,[group()],REQ)

    def test_persist_rejects_exclusions_preview_allows(self):
        db=engine.db
        services={'VVL':tariff('VVL'),'BSM':tariff('BSM',first=date(2026,6,10))}
        p={'X':profile(**BASE)}
        with patch.object(db,'transaction',side_effect=lambda *a,**kw:nullcontext(None)),patch.object(db,'payer_aliases',return_value={},create=True),patch.object(db,'validate_payers',return_value=SimpleNamespace(diagnostics={'groups':1}),create=True),patch.object(db,'clients',return_value={'X':CLIENT}),patch.object(db,'load_services_batch',return_value={'X':services}),patch.object(db,'load_traffic_batch',side_effect=lambda *a,**kw:{'X':[group()]}),patch.object(db,'save') as save:
            result=engine.run('dummy',p,REQ)
            self.assertEqual(result['bills'][0]['excluded'],1);self.assertEqual(result['payer_diagnostics'],{'groups':1})
            with self.assertRaisesRegex(BillingError,'Нельзя сохранить'):
                engine.run('dummy',p,REQ,persist=True)
            save.assert_not_called()

    def test_api_missing_service_and_excluded_preview(self):
        from fastapi.testclient import TestClient
        from billing.web import create_app
        db=engine.db
        p={'X':profile(**BASE)}
        services={'VVL':tariff('VVL')}
        http=TestClient(create_app('dummy',p,True),base_url='http://localhost')
        params=dict(start='2026-06-01',end='2026-06-30',clients=['X'],vat_percent='20')
        with patch.object(db,'transaction',side_effect=lambda *a,**kw:nullcontext(None)),patch.object(db,'payer_aliases',return_value={},create=True),patch.object(db,'validate_payers',return_value=SimpleNamespace(diagnostics={'groups':1}),create=True),patch.object(db,'clients',return_value={'X':CLIENT}),patch.object(db,'load_services_batch',return_value={'X':services}),patch.object(db,'load_traffic_batch',side_effect=lambda *a,**kw:{'X':[group()]}),patch('billing.web.check_act',return_value={'act_available':False,'act_error':'Синтетический тест'}):
            response=http.post('/api/calculate',json=params)
            self.assertEqual(response.status_code,422)
            self.assertIn('BSM',response.json()['error'])
            services['BSM']=tariff('BSM',first=date(2026,6,10))
            response=http.post('/api/calculate',json=params)
            self.assertEqual(response.status_code,200)
            b=response.json()['bills'][0]
            self.assertNotIn('traffic',b)
            self.assertEqual(b['traffic_count'],1)
            page=http.post('/api/statistics',json=dict(snapshot=response.json()['snapshot'],client='X',page=1))
            self.assertEqual(page.status_code,200)
            self.assertEqual(page.json()['rows'][0]['route_reason'],'before_service_start')
            self.assertEqual(b['routing_reconciliation']['excluded']['groups'],1)
            self.assertEqual(b['net'],'0.00')


class PostgreSQLRouting(TestCase):
    @classmethod
    def setUpClass(cls):
        from billing.demo import pg_bin, sandbox
        from billing.models import profiles
        from billing.repository import ROOT
        try:
            pg_bin()
        except RuntimeError as err:
            from unittest import SkipTest
            raise SkipTest(str(err)) from err
        cls.dsn=cls.enterClassContext(sandbox())
        cls.profiles=profiles(ROOT/'profiles.demo.json')
        cls.req=Request(start=START,end=END,clients=['C3'],vat_percent=20,usd_rate=90)

    def update(self, sql, params=()):
        # Только отдельная БД из billing.demo.sandbox().
        with engine.db.transaction(self.dsn,write=True) as cur:
            cur.execute(sql,params)

    def test_db_measurement_mismatch_rejected(self):
        sql='''UPDATE billing."TieredTariff" SET measurement_type=%s WHERE client_service_id=(SELECT s.id FROM billing."ClientService" s JOIN billing."Client" c ON c.id=s.client_id WHERE c.code='C3' AND s.code='BSM')'''
        self.update(sql,('CHARACTER',))
        self.addCleanup(self.update,sql,('MESSAGE',))
        with self.assertRaisesRegex(BillingError,'BSM.*MESSAGE'):
            engine.run(self.dsn,self.profiles,self.req,demo=True)

    def test_db_inactive_explicit_smi_never_falls_through(self):
        sql='''UPDATE billing."ClientService" SET active=%s WHERE client_id=(SELECT id FROM billing."Client" WHERE code='C3') AND code='BSM' '''
        self.update(sql,(False,))
        self.addCleanup(self.update,sql,(True,))
        with self.assertRaisesRegex(BillingError,'BSM.*unassigned'):
            engine.run(self.dsn,self.profiles,self.req,demo=True)

    def test_db_c3_bsm_rejects_tabs_and_accepts_sql_trim(self):
        sql="""UPDATE billing.stat_enriched SET smi=%s
               WHERE from_client_id='C3' AND received_date='2026-06-15'
                 AND written_off_count=30500"""
        self.addCleanup(self.update,sql,('BSM',))
        for smi in ('\tBSM\t',' \tBSM\t ', '\u00a0BSM', 'BS\tM','BS M'):
            with self.subTest(smi=smi):
                self.update(sql,(smi,))
                with self.assertRaisesRegex(BillingError,'C3.*SMI.*пробельн'):
                    engine.run(self.dsn,self.profiles,self.req,demo=True)

        self.update(sql,('  bsm  ',))
        bill=engine.run(self.dsn,self.profiles,self.req,demo=True)['bills'][0]
        volumes={s['code']:s['volume'] for s in bill['services']}
        self.assertEqual(volumes['BSM'],30500)
        self.assertEqual(volumes['VVL'],100000)
        self.assertEqual(bill['net'],D(55675))

    def test_db_api_bad_smi_has_no_partial_snapshot_and_retry_is_correct(self):
        from fastapi.testclient import TestClient
        from billing.snapshots import Snapshots
        from billing.web import create_app

        sql="""UPDATE billing.stat_enriched SET smi=%s
               WHERE from_client_id='C3' AND received_date='2026-06-15'
                 AND written_off_count=30500"""
        self.addCleanup(self.update,sql,('BSM',))
        self.update(sql,('BS\tM',))
        snapshots=Snapshots()
        req=dict(start='2026-06-01',end='2026-06-30',clients=['A1','B2','C3','D4'],vat_percent=20,usd_rate=90)
        with patch('billing.web.Snapshots',return_value=snapshots), \
                patch('billing.web.check_act',return_value={'act_available':False,'act_error':'Учебный тест'}) as check_act, \
                TestClient(create_app(self.dsn,self.profiles,True),base_url='http://localhost') as http:
            bad=http.post('/api/calculate',json=req)
            self.assertEqual(bad.status_code,422)
            self.assertRegex(bad.json()['error'],'C3.*SMI.*пробельн')
            self.assertNotIn('snapshot',bad.json())
            self.assertEqual(len(snapshots.items),0)
            check_act.assert_not_called()
            self.update(sql,('  bsm  ',))
            good=http.post('/api/calculate',json=req)
            self.assertEqual(good.status_code,200)
            result=good.json()
            self.assertEqual(D(result['net']),D(96945))
            self.assertEqual(D(result['total']),D(116334))
            billed={b['client']['code']:D(b['net']) for b in result['bills']}
            self.assertEqual(billed,dict(A1=D(13870),B2=D(13870),C3=D(55675),D4=D(13530)))
            c3=next(b for b in result['bills'] if b['client']['code']=='C3')
            self.assertEqual({s['code']:s['volume'] for s in c3['services']},
                             dict(VVL=100000,BSM=30500,BTM=12500,ACCESS=None,ADDR1=None,MVL1=1000001,ADDR2=None,MVL2=499000))
            self.assertEqual(len(snapshots.items),1)

    def test_db_partial_service_exclusions(self):
        sql='''UPDATE billing."ClientService" SET valid_from=%s WHERE client_id=(SELECT id FROM billing."Client" WHERE code='C3') AND code='BSM' '''
        self.update(sql,(date(2026,6,16),))
        self.addCleanup(self.update,sql,(None,))
        b=engine.run(self.dsn,self.profiles,self.req,demo=True)['bills'][0]
        self.assertEqual(b['routing_reconciliation']['excluded']['written'],30500)
        self.assertEqual(b['routing_reconciliation']['excluded_reasons']['before_service_start']['groups'],1)
        self.assertEqual(next(s for s in b['services'] if s['code']=='VVL')['volume'],100000)
        with self.assertRaisesRegex(BillingError,'Нельзя сохранить'):
            engine.run(self.dsn,self.profiles,self.req,demo=True,persist=True)
