"""Operation-wide deadline and active cancellation on disposable PostgreSQL."""
import asyncio
from time import monotonic
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from threading import Event

from starlette.requests import Request
from billing import repository as db
from billing.demo import sandbox
from billing.operations import Capacity, Expired, Limit, Operation


class SQLDeadline(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def operation(self, seconds):
        return Operation('calculate', Capacity({'calculate': Limit(20, 1, seconds)}, total=1))

    @staticmethod
    def request(receive=None):
        return Request({'type':'http'}, receive or asyncio.Event().wait)

    async def released(self, op):
        async with asyncio.timeout(3):
            while op.capacity._active.total():
                await asyncio.sleep(.01)

    async def test_cumulative_deadline_before_second_statement(self):
        op = self.operation(.7)
        reached, completed = Event(), Event()

        def work():
            with db.transaction(self.dsn) as cur:
                cur.execute('SELECT pg_sleep(.35)')
                reached.set()
                cur.execute('SELECT pg_sleep(.65)')
                completed.set()

        with self.assertRaises(Expired):
            await op.run(self.request(), work)
        await self.released(op)
        self.assertTrue(reached.is_set())
        self.assertFalse(completed.is_set())

    async def test_named_fetch_uses_remaining_deadline(self):
        op = self.operation(.7)
        reached, completed = Event(), Event()

        def work():
            with db.transaction(self.dsn) as cur:
                cur.execute('SELECT pg_sleep(.35)')
                with cur.connection.cursor(name='deadline_cursor', cursor_factory=db._Cursor) as named:
                    named.execute('SELECT pg_sleep(.65)')
                    reached.set()
                    named.fetchmany(1)
                    completed.set()

        with self.assertRaises(Expired):
            await op.run(self.request(), work)
        await self.released(op)
        self.assertTrue(reached.is_set())
        self.assertFalse(completed.is_set())

    async def test_connection_return_after_disconnect_is_closed_without_query(self):
        op = self.operation(10)
        disconnect, entered = asyncio.Event(), asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        conn = Mock()

        async def receive():
            await disconnect.wait()
            return {'type':'http.disconnect'}

        def delayed(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise RuntimeError('test wait expired')
            return conn

        def work():
            with db.transaction('synthetic'):
                self.fail('Connection must not enter query phase after cancellation')

        with patch.object(db.psycopg2, 'connect', side_effect=delayed) as connect:
            task = asyncio.create_task(op.run(self.request(receive), work))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                disconnect.set()
                with self.assertRaises(Expired):
                    await task
                self.assertEqual(op.capacity._active.total(), 1)
            finally:
                release.set()
            await self.released(op)
            conn.close.assert_called_once()
            conn.set_session.assert_not_called()
            self.assertEqual(connect.call_args.kwargs['connect_timeout'], 7)

    async def test_disconnect_cancels_active_statement_and_releases_worker(self):
        op = self.operation(10)
        disconnect, entered = asyncio.Event(), asyncio.Event()
        done = Event()
        loop = asyncio.get_running_loop()
        pid = []

        async def receive():
            await disconnect.wait()
            return {'type':'http.disconnect'}

        def work():
            try:
                with db.transaction(self.dsn) as cur:
                    pid.append(cur.connection.get_backend_pid())
                    loop.call_soon_threadsafe(entered.set)
                    cur.execute('SELECT pg_sleep(8)')
            finally:
                done.set()

        task = asyncio.create_task(op.run(self.request(receive), work))
        await asyncio.wait_for(entered.wait(), 3)
        # Wait until PostgreSQL really entered the sleep (not merely preflight).
        async with asyncio.timeout(3):
            while True:
                with db.transaction(self.dsn) as cur:
                    cur.execute('SELECT wait_event FROM pg_stat_activity WHERE pid=%s',(pid[0],))
                    row = cur.fetchone()
                if row and row['wait_event']=='PgSleep':
                    break
                await asyncio.sleep(.02)
        start = monotonic()
        disconnect.set()
        with self.assertRaises(Expired):
            await task
        await self.released(op)
        self.assertTrue(done.is_set())
        self.assertLess(monotonic()-start, 3)
        with db.transaction(self.dsn) as cur:
            cur.execute('SELECT count(*) AS n FROM pg_stat_activity WHERE pid=%s',(pid[0],))
            self.assertEqual(cur.fetchone()['n'],0)
        # New operation and its own read-only REPEATABLE READ connection work.
        def retry():
            with db.transaction(self.dsn) as cur:
                cur.execute('SHOW transaction_read_only')
                ro = cur.fetchone()['transaction_read_only']
                cur.execute('SHOW transaction_isolation')
                return ro, cur.fetchone()['transaction_isolation']
        self.assertEqual(await Operation('calculate',op.capacity).run(self.request(),retry),
                         ('on','repeatable read'))
