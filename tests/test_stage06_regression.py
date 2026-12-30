"""Independent API/ASGI checks: snapshot data is frozen and export files are cleaned.

All database activity is confined to disposable demo clusters; no external CBR
or live database is used. Office archives are compared by member hashes, not
by ZIP timestamps or temporary filenames; never log report content.
"""
import asyncio
import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.requests import ClientDisconnect

from billing import repository as db
from billing.demo import ROOT, sandbox
from billing.export_storage import DownloadInterrupted, ExportStorage
from billing.models import profiles
from billing.operations import Capacity, LIMITS, Limit
from billing.snapshots import Snapshots
from billing.web import create_app
from tests.test_calculation import request
from tests.demo_word_fixture import demo_word_fixtures


def office_fingerprint(content):
    # openpyxl updates core metadata's modified timestamp when serializing.
    # All other OOXML parts are included (worksheet cells, formula caches,
    # pivot cache, styles, DOCX body/header/footer, images, relationship files).
    with ZipFile(BytesIO(content)) as archive:
        assert archive.testzip() is None
        return {name: sha256(archive.read(name)).hexdigest()
                for name in archive.namelist() if name != 'docProps/core.xml'}


def archive_fingerprint(content):
    with ZipFile(BytesIO(content)) as archive:
        assert archive.testzip() is None
        return {name: office_fingerprint(archive.read(name)) for name in archive.namelist()}


def extract_member(content, name):
    with ZipFile(BytesIO(content)) as archive:
        return archive.read(name)


class FrozenSnapshot(TestCase):
    def test_source_changes_do_not_change_old_or_unrendered_snapshot_documents(self):
        with demo_word_fixtures(), sandbox() as dsn:
            rules = profiles(ROOT/'profiles.demo.json')
            params = request('A1', 'B2', 'C3', 'D4').model_dump(mode='json')
            with TestClient(create_app(dsn, rules, True), base_url='http://localhost') as client:
                def calc():
                    resp = client.post('/api/calculate', json=params)
                    self.assertEqual(resp.status_code, 200)
                    return resp.json()

                def export(token, fmt='zip', code=None):
                    body = dict(snapshot=token, format=fmt)
                    if code is not None:
                        body['client'] = code
                    resp = client.post('/api/export', json=body)
                    self.assertEqual(resp.status_code, 200)
                    return resp.content

                original = calc()
                unrendered = calc()
                self.assertEqual(Decimal(original['total']), 116334)
                self.assertTrue(all(b['act_available'] for b in original['bills']))
                self.assertEqual(original['bills'], unrendered['bills'])
                before = export(original['snapshot'])
                expected = archive_fingerprint(before)
                self.assertEqual(len(expected), 8)
                self.assertEqual(office_fingerprint(export(original['snapshot'], 'xlsx', 'C3')),
                                 expected['C3_2026-06-30.xlsx'])
                self.assertEqual(office_fingerprint(export(original['snapshot'], 'act', 'A1')),
                                 expected['A1_2026-06-30_act.docx'])

                # Modify one existing message group, add one new message group,
                # increase chargeable C3 MCM, and change C3's distinct extra SQL.
                with db.transaction(dsn, write=True) as cur:
                    cur.execute('''UPDATE billing.stat_enriched
                                   SET paid_count_resolved=paid_count_resolved+3000,
                                       written_off_count=written_off_count+3000
                                   WHERE received_date='2026-06-01' AND payer_resolved='TEST Авиа (A1)' ''')
                    self.assertEqual(cur.rowcount, 1)
                    cur.execute('''INSERT INTO billing.stat_enriched
                        (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count)
                        VALUES ('2026-06-02','A1','MVT',1000,1000,0)''')
                    cur.execute('''UPDATE billing.stat_enriched SET paid_symbols_count=paid_symbols_count+1000000
                                   WHERE received_date='2026-06-04' AND payer_resolved='Северный ветер (C3)' ''')
                    self.assertEqual(cur.rowcount, 1)
                    cur.execute('''INSERT INTO billing.stat_enriched
                        (received_date,payer_resolved,smi,paid_count_resolved,written_off_count,paid_symbols_count,double_signature)
                        VALUES ('2026-06-21','X9','BSM',333,222,0,'C3')''')

                # A previously exported snapshot (possibly warm caches) and a
                # second, never exported snapshot must both use the earlier data.
                for snap in (original, unrendered):
                    self.assertEqual(archive_fingerprint(export(snap['snapshot'])), expected)
                    self.assertEqual(office_fingerprint(export(snap['snapshot'], 'xlsx', 'C3')),
                                     expected['C3_2026-06-30.xlsx'])
                    self.assertEqual(office_fingerprint(export(snap['snapshot'], 'act', 'A1')),
                                     expected['A1_2026-06-30_act.docx'])

                # Show that the committed source change was real, not a test
                # that happens to pass when recalculation reads identical data.
                updated = calc()
                new_zip = export(updated['snapshot'])
                revised = archive_fingerprint(new_zip)
                self.assertEqual(Decimal(updated['net']), 108105)
                self.assertEqual(Decimal(updated['total']), 129726)
                for code in ('A1','C3'):
                    self.assertNotEqual(revised[f'{code}_2026-06-30.xlsx'], expected[f'{code}_2026-06-30.xlsx'])
                    self.assertNotEqual(revised[f'{code}_2026-06-30_act.docx'], expected[f'{code}_2026-06-30_act.docx'])
                for code in ('B2','D4'):
                    self.assertEqual(revised[f'{code}_2026-06-30.xlsx'], expected[f'{code}_2026-06-30.xlsx'])
                    self.assertEqual(revised[f'{code}_2026-06-30_act.docx'], expected[f'{code}_2026-06-30_act.docx'])
                with BytesIO(extract_member(before, 'C3_2026-06-30.xlsx')) as old_file, \
                        BytesIO(extract_member(new_zip, 'C3_2026-06-30.xlsx')) as new_file:
                    old_wb = load_workbook(old_file, data_only=True)
                    new_wb = load_workbook(new_file, data_only=True)
                    self.assertEqual(old_wb['двойная подпись'].max_row, 3)
                    self.assertEqual(new_wb['двойная подпись'].max_row, 4)
                    self.assertEqual(old_wb.active['G4'].value, 1499001)
                    self.assertEqual(new_wb.active['G4'].value, 2499001)
                    self.assertEqual(new_wb.active['G10'].value - old_wb.active['G10'].value, 10800)


# Small result fixture for failure injection. API and ASGI are real; only the
# business result/renderer is replaced so cancellation is synchronized and no
# database can be touched during these tests.
def fake_result(clients=('A1',), *, large=False):
    row = dict(day=date(2026,6,1), smi='MVT', gateway=None, has_symbols=False,
               service='ALL', included=True, paid=3, written=3, symbols=0,
               sender='SYNTHETIC_LARGE_FIELD_' + ('x' * 1024 * 1024 if large else 'demo'))
    return dict(request={'end': date(2026,6,30)},
                bills=[dict(client={'code': code}, act_format='docx', traffic=[dict(row)])
                       for code in clients])


OK_ACT = dict(act_available=True, act_error='')


class SnapshotBudget(TestCase):
    def test_api_oversize_result_is_not_published_and_old_snapshot_remains(self):
        storage_root = self.enterContext(TemporaryDirectory())
        storage = ExportStorage(directory=storage_root)
        snapshots = Snapshots(max_bytes=64 * 1024)
        app = create_app('unused-no-dsn', {}, True, snapshots=snapshots, export_storage=storage)
        params = request('A1').model_dump(mode='json')
        with TestClient(app, base_url='http://localhost') as client, \
                patch('billing.web.check_act', return_value=OK_ACT), \
                patch('billing.web.run', side_effect=[fake_result(), fake_result(large=True)]):
            good = client.post('/api/calculate', json=params)
            self.assertEqual(good.status_code, 200)
            old = good.json()['snapshot']
            self.assertEqual(set(snapshots.items), {old})
            old_bytes = snapshots.used_bytes
            self.assertGreater(old_bytes, 0)
            bad = client.post('/api/calculate', json=params)
            self.assertEqual(bad.status_code, 422)
            self.assertNotIn('snapshot', bad.json())
            self.assertNotIn('SYNTHETIC_LARGE_FIELD_', bad.text)
            self.assertEqual(set(snapshots.items), {old})
            self.assertEqual(snapshots.used_bytes, old_bytes)
            # The failed publish neither leaks a partial token nor invalidates an
            # existing good calculation. The surviving token still exports.
            with patch('billing.web.excel', return_value=b'demo-detail'):
                resp = client.post('/api/export', json=dict(snapshot=old, client='A1', format='xlsx'))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.content, b'demo-detail')
            self.assertEqual(storage.in_use(), (0,0))

    def test_api_detail_row_cutoff_never_publishes_partial_calculation(self):
        with sandbox() as dsn:
            snapshots = Snapshots()
            app = create_app(dsn,profiles(ROOT/'profiles.demo.json'),True,snapshots=snapshots)
            with TestClient(app,base_url='http://localhost') as client, patch.object(db,'MAX_DETAIL_ROWS',3):
                good = client.post('/api/calculate',json=request('A1').model_dump(mode='json'))
                self.assertEqual(good.status_code,200)
                token = good.json()['snapshot']
                held = snapshots.used_bytes
                bad = client.post('/api/calculate',json=request('A1','B2').model_dump(mode='json'))
                self.assertEqual(bad.status_code,422)
                self.assertIn('Слишком много строк детализации',bad.json()['error'])
                self.assertNotIn('snapshot',bad.json())
                self.assertEqual(set(snapshots.items),{token})
                self.assertEqual(snapshots.used_bytes,held)
                response = client.post('/api/export',json=dict(snapshot=token,client='A1',format='xlsx'))
                self.assertEqual(response.status_code,200)
                wb = load_workbook(BytesIO(response.content),data_only=True)
                self.assertEqual(wb['статистика'].max_row,4)  # all three original groups are intact


# ASGI harness drives disconnects explicitly, unlike TestClient (which buffers
# responses and does not model a transport failing part-way through a stream).
async def asgi_post(app, path, body, *, disconnect=None, on_send=None):
    payload = json.dumps(body).encode('utf-8')
    scope = dict(type='http', asgi={'version':'3.0', 'spec_version':'2.4'},
                 http_version='1.1', scheme='http', method='POST', path=path,
                 root_path='', raw_path=path.encode('ascii'), query_string=b'',
                 server=('localhost',80), client=('127.0.0.1',1),
                 headers=[(b'host',b'localhost'),(b'content-type',b'application/json'),
                          (b'content-length',str(len(payload)).encode('ascii'))])
    first = True
    disconnect = disconnect or asyncio.Event()
    sent = []

    async def receive():
        nonlocal first
        if first:
            first = False
            return {'type':'http.request','body':payload,'more_body':False}
        await disconnect.wait()
        return {'type':'http.disconnect'}

    async def send(message):
        sent.append(message)
        if on_send is not None:
            await on_send(message)

    await app(scope, receive, send)
    return sent


def asgi_status(messages):
    return next(m['status'] for m in messages if m['type']=='http.response.start')


def asgi_json(messages):
    return json.loads(b''.join(m.get('body',b'') for m in messages
                              if m['type']=='http.response.body'))


class ExportLifecycle(IsolatedAsyncioTestCase):
    def make_app(self, capacity=None, **storage_kwargs):
        path = Path(self.enterContext(TemporaryDirectory()))
        storage = ExportStorage(directory=path, **storage_kwargs)
        snapshots = Snapshots()
        capacity = capacity or Capacity()
        app = create_app('unused-no-dsn', {}, True, capacity=capacity,
                         snapshots=snapshots, export_storage=storage)
        return app, storage, path, capacity

    async def calculate_token(self, app, codes=('A1','B2')):
        params = request(*codes).model_dump(mode='json')
        with patch('billing.web.run', return_value=fake_result(codes)), \
                patch('billing.web.check_act', return_value=OK_ACT):
            messages = await asgi_post(app, '/api/calculate', params)
        self.assertEqual(asgi_status(messages),200)
        return asgi_json(messages)['snapshot']

    def assert_clean(self, storage, path, capacity):
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(capacity._active.total(), 0)
        # Assert quota accounting too; on Linux TemporaryFile is unnamed and
        # a directory listing alone cannot detect an open leaked descriptor.
        self.assertEqual(storage.in_use(), (0,0))

    async def wait_clean(self, storage, path, capacity):
        # Worker slots remain occupied until the synchronous function finishes.
        async with asyncio.timeout(5):
            while capacity._active.total() or storage.in_use() != (0,0):
                await asyncio.sleep(.01)
        self.assert_clean(storage, path, capacity)

    async def test_successful_streamed_detail_and_zip_release_storage(self):
        app, storage, path, capacity = self.make_app()
        token = await self.calculate_token(app)
        detail = b'd' * (600 * 1024)  # intentionally spans > one 256 KiB output chunk
        observed = []

        async def watch(message):
            if message['type']=='http.response.body' and message.get('body'):
                observed.append((len(message['body']), storage.in_use()))

        with patch('billing.web.excel', return_value=detail), \
                patch('billing.web.read_template', return_value=b'demo-template'), \
                patch('billing.web.build_act', return_value=b'demo-act'):
            for fmt, code in [('xlsx','A1'),('zip',None)]:
                body = dict(snapshot=token, format=fmt)
                if code:
                    body['client'] = code
                observed.clear()
                msgs = await asgi_post(app,'/api/export',body,on_send=watch)
                self.assertEqual(asgi_status(msgs),200)
                payload = b''.join(m.get('body',b'') for m in msgs if m['type']=='http.response.body')
                self.assertGreater(len(observed),1)
                self.assertTrue(all(size <= 256 * 1024 for size,_ in observed))
                self.assertTrue(all(usage != (0,0) for _,usage in observed))
                self.assert_clean(storage,path,capacity)
                if fmt=='xlsx':
                    self.assertEqual(payload,detail)
                else:
                    with ZipFile(BytesIO(payload)) as archive:
                        self.assertEqual(len(archive.namelist()),4)
                        self.assertEqual(archive.testzip(),None)
                        self.assertEqual(archive.read('A1_2026-06-30.xlsx'),detail)
                        self.assertEqual(archive.read('B2_2026-06-30_act.docx'),b'demo-act')

    async def test_second_zip_member_error_releases_partial_archive(self):
        app, storage, path, capacity = self.make_app()
        token = await self.calculate_token(app)
        observed = []
        calls = 0

        def render(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                observed.append(storage.in_use())
                raise RuntimeError('SYNTHETIC_RENDER_FAILURE')
            return b'first-complete-detail'

        with patch('billing.web.excel',side_effect=render), \
                patch('billing.web.read_template',return_value=b'demo-template'), \
                patch('billing.web.build_act',return_value=b'demo-act'):
            msgs = await asgi_post(app,'/api/export',dict(snapshot=token,format='zip'))
        self.assertEqual(asgi_status(msgs),500)
        self.assertEqual(calls,2)
        self.assertTrue(observed and observed[0] != (0,0))
        self.assertNotIn('SYNTHETIC_RENDER_FAILURE', str(asgi_json(msgs)))
        self.assert_clean(storage,path,capacity)
        # Retry existing snapshot after failure, proving file budget/lease freed.
        with patch('billing.web.excel',return_value=b'retry'):
            msgs = await asgi_post(app,'/api/export',dict(snapshot=token,format='xlsx',client='A1'))
        self.assertEqual(asgi_status(msgs),200)
        self.assert_clean(storage,path,capacity)

    async def test_quota_failure_releases_storage_and_allows_retry(self):
        app, storage, path, capacity = self.make_app(max_file_bytes=128,max_total_bytes=128)
        token = await self.calculate_token(app)
        with patch('billing.web.excel',return_value=b'x'*129):
            msgs = await asgi_post(app,'/api/export',dict(snapshot=token,format='xlsx',client='A1'))
        self.assertEqual(asgi_status(msgs),422)
        self.assert_clean(storage,path,capacity)
        with patch('billing.web.excel',return_value=b'ok'):
            msgs = await asgi_post(app,'/api/export',dict(snapshot=token,format='xlsx',client='A1'))
        self.assertEqual(asgi_status(msgs),200)
        self.assert_clean(storage,path,capacity)

    async def test_cancel_disconnect_and_timeout_release_worker_archive(self):
        for action in ('cancel','disconnect','timeout'):
            with self.subTest(action=action):
                capacity = Capacity(dict(LIMITS, export=Limit(40,2,.7))) if action=='timeout' else Capacity()
                app, storage, path, capacity = self.make_app(capacity)
                token = await self.calculate_token(app)
                loop = asyncio.get_running_loop()
                started, disconnect = asyncio.Event(), asyncio.Event()
                release = Event()
                calls = 0

                def render(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        loop.call_soon_threadsafe(started.set)
                        if not release.wait(5):
                            raise RuntimeError('test release timeout')
                    return b'demo-detail'

                with patch('billing.web.excel',side_effect=render), \
                        patch('billing.web.read_template',return_value=b'demo-template'), \
                        patch('billing.web.build_act',return_value=b'demo-act'):
                    task = asyncio.create_task(asgi_post(
                        app,'/api/export',dict(snapshot=token,format='zip'),disconnect=disconnect))
                    try:
                        await asyncio.wait_for(started.wait(),3)
                        self.assertNotEqual(storage.in_use(),(0,0))
                        if action=='cancel':
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                        elif action=='disconnect':
                            disconnect.set()
                            msgs = await asyncio.wait_for(task,3)
                            self.assertFalse(any(m['type']=='http.response.start' for m in msgs))
                        else:
                            msgs = await asyncio.wait_for(task,3)
                            self.assertEqual(asgi_status(msgs),504)
                        self.assertEqual(capacity._active.total(),1)
                    finally:
                        release.set()
                        if not task.done():
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                        await self.wait_clean(storage,path,capacity)

    async def test_transport_failure_mid_stream_closes_export_file(self):
        app, storage, path, capacity = self.make_app()
        token = await self.calculate_token(app)
        for error in (OSError,asyncio.CancelledError):
            with self.subTest(error=error.__name__):
                seen = []

                async def fail(message):
                    if message['type']=='http.response.body' and message.get('body'):
                        seen.append((len(message['body']),storage.in_use()))
                        raise error('synthetic transport failure')

                with patch('billing.web.excel',return_value=b'x'*(600*1024)):
                    try:
                        await asgi_post(app,'/api/export',dict(snapshot=token,format='xlsx',client='A1'),on_send=fail)
                    except (OSError,ClientDisconnect,asyncio.CancelledError):
                        pass  # transport failures may propagate to the ASGI server
                self.assertEqual(len(seen),1)
                self.assertTrue(0 < seen[0][0] <= 256*1024)
                self.assertNotEqual(seen[0][1],(0,0))
                self.assert_clean(storage,path,capacity)

    async def test_real_receive_disconnect_and_deadline_during_stream_release_file(self):
        for action in ('disconnect','timeout'):
            with self.subTest(action=action):
                capacity = Capacity(dict(LIMITS,export=Limit(40,2,.7))) if action=='timeout' else Capacity()
                app, storage, path, capacity = self.make_app(capacity)
                token = await self.calculate_token(app)
                started, disconnect, never = asyncio.Event(), asyncio.Event(), asyncio.Event()
                seen = []

                async def blocked_send(message):
                    seen.append(message['type'])
                    if message['type']=='http.response.body' and message.get('body'):
                        started.set()
                        await never.wait()  # a blocked transport must be cancelled

                with patch('billing.web.excel',return_value=b'x'*(600*1024)):
                    task = asyncio.create_task(asgi_post(
                        app,'/api/export',dict(snapshot=token,format='xlsx',client='A1'),
                        disconnect=disconnect,on_send=blocked_send))
                    try:
                        await asyncio.wait_for(started.wait(),3)
                        self.assertEqual(storage.in_use(),(1,600*1024))
                        if action=='disconnect':
                            disconnect.set()
                            await asyncio.wait_for(task,3)
                        else:
                            # Headers have already gone out. No second JSON error
                            # or misleading complete short file may be emitted.
                            with self.assertRaises(DownloadInterrupted):
                                await asyncio.wait_for(task,3)
                    finally:
                        if not task.done():
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                        await self.wait_clean(storage,path,capacity)
                self.assertEqual(seen,['http.response.start','http.response.body'])
