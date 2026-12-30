"""Bounded demo API load experiment. Run: python -m tests.benchmark_load_limits.
No database outside sandbox, no real CBR, no artifact contents in output.
"""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Lock
from time import perf_counter, sleep
from unittest.mock import patch
from zipfile import ZipFile
from pathlib import Path
from tempfile import TemporaryDirectory
from argparse import ArgumentParser
import gc
import json
import tracemalloc

from fastapi.testclient import TestClient
from billing import repository as db, web
from billing.demo import sandbox
from billing.operations import Capacity, LIMITS, Limit
from billing.snapshots import Snapshots
from billing.export_storage import ExportStorage
from tests.benchmark_batch import prepare, verify


class Storage(ExportStorage):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.peak_files = 0
        self.peak_bytes = 0

    def observe(self):
        files, size = self.in_use()
        self.peak_files = max(self.peak_files, files)
        self.peak_bytes = max(self.peak_bytes, size)

    def create(self):
        file = super().create()
        self.observe()
        return file

    def _grow(self, previous, size):
        super()._grow(previous, size)
        self.observe()


def params(codes):
    return dict(start='2026-06-01', end='2026-06-30', clients=codes,
                usd_rate='90', vat_percent='20')


def mock_rate(day):
    return {'rate': '90', 'requested': day, 'published': day}


def invoke(app, path, body=None):
    with TestClient(app, base_url='http://localhost') as client:
        return client.get(path) if body is None else client.post(path, json=body)


def measure(call):
    gc.collect()
    start = perf_counter()
    response = call()
    return response, round((perf_counter()-start)*1000, 3)


def measure_memory(call):
    gc.collect()
    tracemalloc.start()
    try:
        result = call()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def overload(app, target, original, path, body, slots):
    """Hold real workers at entry; deterministic capacity, not racing wall time."""
    ready, release, lock = Event(), Event(), Lock()
    entered = 0

    def blocked(*args, **kwargs):
        nonlocal entered
        with lock:
            entered += 1
            if entered >= slots:
                ready.set()
        if not release.wait(20):
            raise RuntimeError('synthetic gate timed out')
        return original(*args, **kwargs)

    with patch(target, side_effect=blocked), ThreadPoolExecutor(slots+1) as pool:
        jobs = [pool.submit(invoke, app, path, body) for _ in range(slots)]
        try:
            assert ready.wait(12), 'workers not admitted'
            denied, delay = measure(lambda: invoke(app, path, body))
            assert denied.status_code == 429
            assert int(denied.headers['Retry-After']) >= 1
        finally:
            release.set()
        successes = [j.result(timeout=40).status_code for j in jobs]
        assert successes == [200]*slots
    with patch(target, side_effect=original):
        retry = invoke(app, path, body)
    assert retry.status_code == 200
    return dict(admitted=successes, rejected=429, retry_after=denied.headers['Retry-After'],
                rejection_ms=delay, retry=retry.status_code)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--groups', type=int, default=250)
    parser.add_argument('--output', type=Path, default=Path('out/load-limits.json'))
    args = parser.parse_args()
    if not 120 <= args.groups <= 300:
        parser.error('bounded synthetic groups/client: 120..300')
    results = {'groups_per_client': args.groups, 'limits': {k: vars(v) for k,v in LIMITS.items()},
               'calculations': [], 'concurrency': {}}
    with sandbox() as dsn, TemporaryDirectory(prefix='demo-load-') as tmp, patch('billing.web.usd_on', side_effect=mock_rate):
        rules, codes, expected = prepare(dsn, args.groups)
        store, storage, capacity = Snapshots(), Storage(directory=tmp), Capacity()
        app = web.create_app(dsn, rules, True, snapshots=store, export_storage=storage, capacity=capacity)
        for count in (1,10,50,100):
            selected = codes[:count]
            def call():
                return invoke(app, '/api/calculate', params(selected))
            response, elapsed = measure(call)
            assert response.status_code == 200, (count,response.status_code)
            first = response.json()
            verify(store.get(first['snapshot']), selected, expected)
            response2, peak = measure_memory(call)
            assert response2.status_code == 200
            body = response2.json()
            verify(store.get(body['snapshot']), selected, expected)
            assert first['total'] == body['total']
            results['calculations'].append(dict(clients=count, groups=count*args.groups, elapsed_ms=elapsed,
                peak_python_bytes=peak, store_used_bytes=store.used_bytes, response_bytes=len(response.content),
                total=str(body['total'])))
            print('calculate',results['calculations'][-1],flush=True)
        # Real XLSX, no client DOCX templates read for clone codes.
        one = invoke(app,'/api/calculate',params(codes[:1])).json()
        export_body = dict(snapshot=one['snapshot'], client=codes[0],format='xlsx')
        export, ms = measure(lambda: invoke(app,'/api/export',export_body))
        assert export.status_code == 200
        with ZipFile(BytesIO(export.content)) as archive:
            assert archive.testzip() is None
        assert storage.in_use()==(0,0)
        results['xlsx'] = dict(bytes=len(export.content),elapsed_ms=ms,storage_peak_bytes=storage.peak_bytes,
                               peak_files=storage.peak_files)
        # Each endpoint's normal real path except explicitly mocked CBR.
        for name,target,original,path,body,slots in [
          ('calculate','billing.web.run',web.run,'/api/calculate',params(codes[:1]),LIMITS['calculate'].parallel),
          ('export','billing.web.excel',web.excel,'/api/export',export_body,LIMITS['export'].parallel),
          ('rate','billing.web.usd_on',mock_rate,'/api/rate?day=2026-06-30',None,LIMITS['rate'].parallel)]:
            # Keep current token fresh (capacity limit and snapshot eviction can otherwise hide overload).
            if name=='export':
                token=invoke(app,'/api/calculate',params(codes[:1])).json()['snapshot']
                body=dict(snapshot=token,client=codes[0],format='xlsx')
            results['concurrency'][name]=overload(app,target,original,path,body,slots)
            assert storage.in_use()==(0,0)
            print('concurrency',name,results['concurrency'][name],flush=True)
        # Scaled boundary uses actual SQL row limiting; never changes production constants.
        before=store.used_bytes
        with patch.object(db,'MAX_DETAIL_ROWS',args.groups-1):
            rejected=invoke(app,'/api/calculate',params(codes[:1]))
        assert rejected.status_code==422 and 'snapshot' not in rejected.json() and store.used_bytes==before
        results['row_boundary']={'test_cap':args.groups-1,'actual_groups':args.groups,'status':422,'store_unchanged':True}
        # One deliberately blocked worker exceeds a shortened test deadline.
        limits=dict(LIMITS,calculate=Limit(20,2,.25)); cap=Capacity(limits)
        timeout_store=Snapshots(); timeout_app=web.create_app(dsn,rules,True,capacity=cap,snapshots=timeout_store)
        entered=Event(); original=web.run
        def slow(*a,**kw):
            entered.set(); sleep(.65); return original(*a,**kw)
        with patch('billing.web.run',side_effect=slow):
            failed=invoke(timeout_app,'/api/calculate',params(codes[:1]))
            assert entered.is_set()
            assert failed.status_code==504 and 'snapshot' not in failed.json()
            for _ in range(100):
                if cap._active.total()==0: break
                sleep(.02)
            assert cap._active.total()==0 and timeout_store.used_bytes==0
        results['deadline']={'test_seconds':.25,'status':504,'worker_released':True,'store_empty':True}
        assert storage.in_use()==(0,0) and not list(Path(tmp).iterdir())
        results["storage_high_water"]={"bytes":storage.peak_bytes,"files":storage.peak_files,"final":storage.in_use()}
        results["snapshot_max_observed_bytes"]=max(row["store_used_bytes"] for row in results["calculations"])
    args.output.parent.mkdir(exist_ok=True,parents=True)
    args.output.write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('PASS bounded synthetic API load; no live data/CBR',flush=True)

if __name__=='__main__':
    main()
