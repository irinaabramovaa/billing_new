"""Synthetic stage 06 benchmark: python -m tests.benchmark_snapshots (optional psutil)."""
from contextlib import closing
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter
from zipfile import ZipFile
import gc
import json
import logging
import psycopg2
import psutil
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from billing.demo import ROOT, sandbox
from billing.export_storage import ExportStorage
from billing.snapshots import Snapshots
from billing.models import profiles
from billing.web import create_app

# No payload/credentials in diagnostics or request records.
logging.getLogger('httpx').setLevel(logging.WARNING)
N = 5000

class ObservedStorage(ExportStorage):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.peak_files = 0
        self.peak_bytes = 0
    def observe(self):
        files, size = self.in_use()
        self.peak_files = max(self.peak_files, files)
        self.peak_bytes = max(self.peak_bytes, size)
    def create(self):
        artifact = super().create()
        self.observe()
        return artifact
    def _grow(self, previous, size):
        super()._grow(previous, size)
        self.observe()


def measured(f):
    proc = psutil.Process()
    gc.collect()
    base = proc.memory_info().rss
    rss = [base]
    stop = Event()
    def sample():
        while not stop.wait(.005):
            rss.append(proc.memory_info().rss)
    thread = Thread(target=sample, daemon=True)
    thread.start()
    try:
        start = perf_counter()
        result = f()
        elapsed = perf_counter() - start
        rss.append(proc.memory_info().rss)
    finally:
        stop.set(); thread.join()
    return result, dict(elapsed_ms=round(elapsed*1000,3), rss_baseline=base,
                        rss_peak=max(rss), rss_growth=max(rss)-base)


def req(code):
    return dict(start='2026-06-01', end='2026-06-30', clients=[code],
                usd_rate='90', vat_percent='20')


def token(resp):
    assert resp.status_code == 200, ('calculate', resp.status_code)
    return resp.json()['snapshot']


def export(client, tok, code):
    return client.post('/api/export', json=dict(snapshot=tok, client=code, format='xlsx'))


def clean(storage, directory):
    assert storage.in_use() == (0,0), storage.in_use()
    assert list(Path(directory).iterdir()) == []


def validate_book(resp, code, groups, paid, written):
    assert resp.status_code == 200, ('export', resp.status_code)
    assert int(resp.headers['content-length']) == len(resp.content)
    with ZipFile(BytesIO(resp.content)) as archive:
        assert archive.testzip() is None
    book = load_workbook(BytesIO(resp.content), read_only=True, data_only=True)
    try:
        rows = list(book['статистика'].iter_rows(min_row=2, values_only=True))
        assert len(rows) == groups, len(rows)
        assert all(row[12] == code for row in rows)
        assert sum(row[8] for row in rows) == paid
        assert sum(row[9] for row in rows) == written
        if code == 'A1':
            assert {row[2] for row in rows if str(row[2]).startswith('SYNLOAD')} == {f'SYNLOAD{i:06}' for i in range(1,N+1)}
    finally:
        book.close()

def main():
    with sandbox() as dsn, TemporaryDirectory(prefix='synthetic-exports-') as td:
        # Synthetic additive fixture; original June tariff definitions unchanged.
        with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
            cur.execute('''INSERT INTO billing.stat_enriched
                (received_date,payer_resolved,smi,sita_gateway_address,paid_count_resolved,
                 written_off_count,paid_symbols_count,from_client_id,from_sita_origin,
                 to_client_id,to_sita_address,priority)
                SELECT DATE '2026-06-01' + (i %% 30), 'A1', 'MVT', NULL, 11, 10, 0,
                'A1', 'SYNLOAD' || lpad(i::text,6,'0'),'SYN','SYNDEST','QU'
                FROM generate_series(1,%s) i''', (N,))
        rules = profiles(ROOT/'profiles.demo.json')
        normal = Snapshots()
        storage = ObservedStorage(directory=td)
        with TestClient(create_app(dsn,rules,True,snapshots=normal,export_storage=storage),
                        base_url='http://localhost') as client:
            calc, calc_metrics = measured(lambda: client.post('/api/calculate',json=req('A1')))
            tok = token(calc)
            result = calc.json()
            bill = result['bills'][0]
            expected = 143000+10*N
            expected_paid = 143007+11*N
            packages = -(-expected//1000)
            amount = D(10000+max(0,packages-100)*90)
            assert D(bill['net']) == amount
            assert D(bill['total']) == amount*D('1.2')
            snap = normal.get(tok)
            assert len(snap['bills'][0]['traffic']) == 3+N
            # Stage 07 keeps daily rows out of the calculate response. The
            # legacy path also permits comparison on older checkouts.
            daily = bill.get('traffic')
            if daily is None:
                daily = []
                total = bill['traffic_count']
                for page in range(1, max(1, (total + 199) // 200) + 1):
                    resp = client.post('/api/statistics', json=dict(snapshot=tok,client='A1',page=page,page_size=200))
                    assert resp.status_code == 200, ('statistics', resp.status_code)
                    part = resp.json()
                    assert part['total'] == total and part['page'] == page
                    daily.extend(part['rows'])
                assert len(daily) == total
            assert sum(r['source_groups'] for r in daily) == 3+N
            assert sum(int(r['paid']) for r in daily) == expected_paid
            assert sum(int(r['written']) for r in daily) == expected
            assert sum(row['written'] for row in snap['bills'][0]['traffic']) == expected
            assert sum(row['paid'] for row in snap['bills'][0]['traffic']) == expected_paid
            size = normal.used_bytes
            out, export_metrics = measured(lambda: export(client,tok,'A1'))
            validate_book(out,'A1',3+N,expected_paid,expected)
            clean(storage,td)
            assert storage.peak_bytes == len(out.content)
            print(json.dumps(dict(case='normal',groups=3+N,daily_groups=len(daily),paid=expected_paid,written=expected,
                net=str(amount),gross=str(amount*D('1.2')),public_bytes=len(calc.content),snapshot_estimated_bytes=size,
                snapshot_budget_bytes=normal.max_snapshot_bytes,document_bytes=len(out.content),
                storage_peak_bytes=storage.peak_bytes,storage_peak_files=storage.peak_files,
                storage_after=storage.in_use(),calculate=calc_metrics,export=export_metrics)),flush=True)
            # Modify source data after snapshot, same export should keep old statistics.
            with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
                cur.execute("UPDATE billing.stat_enriched SET paid_count_resolved=777,written_off_count=777 WHERE payer_resolved='A1' AND from_sita_origin LIKE 'SYNLOAD%'")
            again = export(client,tok,'A1')
            validate_book(again,'A1',3+N,expected_paid,expected)
            clean(storage,td)
            print(json.dumps(dict(case='old_snapshot_after_db_change',rows=3+N,old_paid=expected_paid,old_written=expected)),flush=True)
        # Small trial snapshot budget: retain previously valid B2 snapshot,
        # reject actual oversized A1 result. No new token or partial result.
        small = Snapshots(max_bytes=64*1024,max_snapshot_bytes=64*1024)
        limited_storage = ObservedStorage(directory=td,max_total_bytes=32*1024)
        with TestClient(create_app(dsn,rules,True,snapshots=small,export_storage=limited_storage),base_url='http://localhost') as client:
            b2 = token(client.post('/api/calculate',json=req('B2')))
            used = small.used_bytes
            refuse = client.post('/api/calculate',json=req('A1'))
            assert refuse.status_code == 422 and 'snapshot' not in refuse.json()
            assert set(small.items) == {b2} and small.used_bytes == used
            validate_book(export(client,b2,'B2'),'B2',3,143007,143000)
            clean(limited_storage,td)
            print(json.dumps(dict(case='small_snapshot_budget',http=refuse.status_code,retained_snapshot_bytes=used,
                                  retained_count=len(small.items),old_snapshot_export_ok=True,storage_after=limited_storage.in_use())),flush=True)
        # Actual large XLSX vs 32 KiB global temp quota; no partial ZIP/attachment.
        limited = ObservedStorage(directory=td,max_total_bytes=32*1024)
        adequate = Snapshots()
        with TestClient(create_app(dsn,rules,True,snapshots=adequate,export_storage=limited),base_url='http://localhost') as client:
            large = token(client.post('/api/calculate',json=req('A1')))
            refuse = export(client,large,'A1')
            assert refuse.status_code == 422 and 'error' in refuse.json(), ('quota',refuse.status_code)
            assert refuse.headers.get('content-type','').startswith('application/json')
            assert 'content-disposition' not in refuse.headers
            clean(limited,td)
            b2 = token(client.post('/api/calculate',json=req('B2')))
            retry = export(client,b2,'B2')
            validate_book(retry,'B2',3,143007,143000)
            clean(limited,td)
            print(json.dumps(dict(case='small_temp_budget',http=refuse.status_code,quota=limited.max_total_bytes,
                storage_after_failure_and_retry=limited.in_use(),small_export_bytes=len(retry.content),small_export_http=retry.status_code)),flush=True)


if __name__ == "__main__":
    main()
