"""Standalone independent oracle for synthetic demo only; emits hashes, not document contents."""
import json, sys, re
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from lxml import etree as ET
from openpyxl import load_workbook
from fastapi.testclient import TestClient
from billing.demo import sandbox, ROOT
from billing.engine import run
from billing.models import Request, profiles
from billing.report_data import act_data, display_lines
from billing.web import create_app
from tests.demo_word_fixture import demo_word_fixtures
import hashlib

# Oracle derived independently by hand from fixtures.sql and profiles.demo.json.
# 100000 + 30500 + 12500 = 143000 messages, rounding each service only after sum.
# C3 fixed tariff in USD (50 + 15 +20)*90. Symbols independently ceil at 1e6 each address.
# D4 BAG 43 packages: 10*75 + 33*60, minimum 500 doesn't bind.
expected={
 'A1': {'ALL':(143000,143,100*100+43*90)},
 'B2': {'ALL':(143000,143,100*100+43*90)},
 'C3': {'VVL':(100000,100,100*100),'BSM':(30500,31,31*65),'BTM':(12500,13,13*70),
        'ACCESS':(None,1,50*90),'ADDR1':(None,1,15*90),'MVL1':(1000001,2,2*120*90),'ADDR2':(None,1,20*90),'MVL2':(499000,1,150*90)},
 'D4': {'VVL':(100000,100,100*100),'BAG':(43000,43,10*75+33*60),'MONTH':(None,1,800)},
}
lines={
 'A1':[('ALL',143,13870)],'B2':[('ALL',100,10000),('ALL',43,3870)],
 'C3':[(k,q,n) for k,(v,q,n) in expected['C3'].items()],
 'D4':[('VVL',100,10000),('BAG',10,750),('BAG',33,1980),('MONTH',1,800)]}
act_counts={'A1':1,'B2':1,'C3':8,'D4':3}
traffic_base=[('2026-06-01','MVT',None,100005,100000,0),('2026-06-15','BSM',None,30501,30500,0),('2026-06-30','BTM',None,12501,12500,0)]
traffic={code:traffic_base + ([('2026-06-04','BSM','DEMO001',4,4,450000),('2026-06-05','MVT','DEMO001',0,0,550001),('2026-06-06','BTM','DEMO002',6,6,499000)] if code=='C3' else []) for code in expected}

def fmt(n):
 return f'{n:,}'.replace(',',' ')+',00'

def assert_eq(a,b,msg):
 assert a==b, f'{msg}: {a!r} != {b!r}'

def as_num(x): return None if x is None else D(str(x))

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m tests.verify_demo_oracle out/p1_oracle.json")
    with demo_word_fixtures(), sandbox() as dsn:
     rules=profiles(ROOT/'profiles.demo.json')
     req=Request(start='2026-06-01',end='2026-06-30',clients=list(expected),usd_rate='90',vat_percent='20')
     result=run(dsn,rules,req,demo=True)
     params=result['request']
     artifact={}
     for b in result['bills']:
      code=b['client']['code']; oracle=expected[code]
      got={s['code']:(s['volume'],s['units'],s['amount']) for s in b['services']}
      assert_eq(got,oracle,f'{code} all services')
      net=sum(D(x[2]) for x in oracle.values()); vat=net*D('.2')
      assert_eq((b['net'],b['vat'],b['total']),(net,vat,net+vat),f'{code} totals')
      rows=[(d['code'],d['qty'],d['amount'],d['vat'],d['gross']) for d in display_lines(b,params)]
      exp=[(k,q,n,D(n)*D('.2'),D(n)*D('1.2')) for k,q,n in lines[code]]
      assert_eq(rows,exp,f'{code} display lines')
      data=act_data(b,params)
      act_rows=[(r['code'],r['net'],r['gross']) for rs in data['groups'].values() for r in rs]
      assert_eq(len(act_rows),act_counts[code],f'{code} act row count')
      assert_eq({k:(n,g) for k,n,g in act_rows},{k:(n,D(n)*D('1.2')) for k,(_,_,n) in oracle.items()},f'{code} act rows')
      assert_eq(sorted((r['day'].isoformat(),r['smi'],r['gateway'],r['paid'],r['written'],r['symbols']) for r in b['traffic']),sorted(traffic[code]),f'{code} raw groups')
      artifact[code]={'services':got,'display':rows,'act_rows':act_rows,'totals':(net,vat,net+vat)}
      print(code, 'services=',len(got), 'display=',len(rows),'act=',len(act_rows),'traffic=',len(b['traffic']),'net/vat/gross=',net,vat,net+vat)
     assert_eq((result['net'],result['vat'],result['total']),(96945,19389,116334),'aggregate')
     app=create_app(dsn,rules,True)
     with TestClient(app,base_url='http://localhost') as client:
      calc=client.post('/api/calculate',json=req.model_dump(mode='json')); assert_eq(calc.status_code,200,'api calculate')
      public=calc.json(); assert all(x['act_available'] for x in public['bills']),'acts not ready'
      assert_eq(tuple(D(public[x]) for x in ('net','vat','total')),(96945,19389,116334),'api totals')
      out=client.post('/api/export',json={'snapshot':public['snapshot'],'format':'zip'}); assert_eq(out.status_code,200,'api export')
      with ZipFile(BytesIO(out.content)) as archive:
       assert_eq(set(archive.namelist()),{f'{code}_2026-06-30{suffix}' for code in expected for suffix in ('.xlsx','_act.docx')},'zip files')
       for code in expected:
        stem=f'{code}_2026-06-30';
        with ZipFile(BytesIO(archive.read(stem+'_act.docx'))) as doc:
         w='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
         xml=ET.fromstring(doc.read('word/document.xml'))
         all_text=lambda node: ''.join(n.text or '' for n in node.iter(w+'t'))
         full_text=all_text(xml); assert '{{' not in full_text and '${' not in full_text, 'unresolved markers'
         word_rows=[[all_text(c).strip() for c in r.findall(w+'tc')] for r in xml.iter(w+'tr')]
         # Only number-like cells (for inspection of financial lines, no template text).
         number=lambda s: bool(re.fullmatch(r'[\d\s]+(?:,\d+)?',s))
         numbers=[[c for c in row if number(c)] for row in word_rows]
         rows_expected={
          'A1': [["143 000","143",fmt(13870),fmt(16644)]],
          'B2': [["143 000","143",fmt(13870),fmt(16644)]],
          'C3': [["100 000","100",fmt(100),fmt(10000),fmt(12000)],
                 ["30 500","31",fmt(65),fmt(2015),fmt(2418)],
                 ["12 500","13",fmt(70),fmt(910),fmt(1092)],
                 ["1","1 000 001"],["4"],[fmt(21600),fmt(25920)],
                 ["2","499 000"],["6"],[fmt(13500),fmt(16200)],
                 [fmt(1350),fmt(1620)],[fmt(1800),fmt(2160)],[fmt(4500),fmt(5400)]],
          'D4': [["100 000","100",fmt(10000),fmt(12000)],
                 ["43 000","43",fmt(2730),fmt(3276)],[fmt(800),fmt(960)]],
         }
         for row in rows_expected[code]: assert row in numbers, (code,'missing expected DOCX numeric row',row)
         print(code,'DOCX numeric rows checked:',len(rows_expected[code]))
         totals= {'A1':[16644],'B2':[16644],'C3':[15510,51300,0],'D4':[16236]}
         for n in totals[code]: assert fmt(n) in full_text,(code,n)
         # The synthetic fixture includes a real header/footer and two
         # independent, internally merged 3-row C3 symbol blocks.
         assert_eq(all_text(ET.fromstring(doc.read('word/header1.xml'))),'Учебный заголовок 30.06.2026',code+' header')
         expected_gross=sum(expected[code][service][2] for service in expected[code])*D('1.2')
         assert_eq(all_text(ET.fromstring(doc.read('word/footer1.xml'))),'Учебный итог '+fmt(int(expected_gross)),code+' footer')
         if code=='C3':
          merges=list(xml.iter(w+'vMerge'))
          assert_eq([m.get(w+'val','continue') for m in merges],['restart','continue','continue']*2,'C3 merge structure')
         # verify canonical XML of all generated document and header/footer parts; no doc files saved.
         artifact[code]['docx']={n:hashlib.sha256(doc.read(n)).hexdigest() for n in doc.namelist() if re.fullmatch(r'word/(document|header\d*|footer\d*)\.xml',n)}
        wb=load_workbook(BytesIO(archive.read(stem+'.xlsx')),data_only=True)
        stat=wb['статистика']; stats=[]
        for r in stat.iter_rows(min_row=2,values_only=True):
         stats.append((r[0].date().isoformat(),r[6],r[3],r[8],r[9],r[10]))
         assert_eq(r[12],code,'xlsx payer')
        assert_eq(sorted(stats),sorted(traffic[code]),code+' excel actual rows')
        assert_eq(wb.sheetnames,['Итог','статистика','двойная подпись','справочное'] if code=='C3' else ['Итог','статистика'],code+' excel sheets')
        if code=='C3':
         assert_eq([wb.active[f'G{n}'].value for n in range(4,11)],[1499001,10,35100,3,3150,4500,42750],'excel C3 checked totals')
         assert_eq(wb['двойная подпись'].max_row,3,'C3 extra isolated')
        # Compare values from all sheets across baseline/integration; ignore serialization timestamps.
        artifact[code]['xlsx']={ws.title:list(ws.values) for ws in wb.worksheets}
        wb_formulas=load_workbook(BytesIO(archive.read(stem+'.xlsx')),data_only=False)
        artifact[code]['xlsx_formulas']={ws.title:list(ws.values) for ws in wb_formulas.worksheets}
     result_json=json.dumps(artifact,ensure_ascii=False,default=str,sort_keys=True)
     # Write a stable fingerprint only, without cell values, addresses or document data.
     fingerprint=hashlib.sha256(result_json.encode("utf-8")).hexdigest()
     Path(sys.argv[1]).write_text(json.dumps({"net":96945,"vat":19389,"total":116334,"fingerprint":fingerprint},indent=2)+"\n",encoding="utf-8")
     print('PASS: aggregate total 96945/19389/116334, 13 services, 15 display lines, 13 act lines, 15 traffic groups, API zip with 8 docs; no live/no network.')
