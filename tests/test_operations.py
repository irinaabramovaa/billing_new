"""Контроль занятых слотов, отмены и предельного времени без БД и сети."""
import asyncio
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from billing.api_guard import ApiGuard
from billing.operations import Busy, Capacity, Expired, LIMITS, Limit, Operation
from billing.web import create_app


class Workers(IsolatedAsyncioTestCase):
    async def test_cancelled_worker_keeps_slot_until_actual_completion(self):
        for action in ("cancel", "disconnect"):
            capacity = Capacity(total=1)
            operation = Operation("calculate", capacity)
            disconnected, started = asyncio.Event(), asyncio.Event()
            release = Event()
            loop = asyncio.get_running_loop()

            async def receive():
                await disconnected.wait()
                return {"type": "http.disconnect"}

            def work():
                loop.call_soon_threadsafe(started.set)
                release.wait(5)

            request = Request({"type": "http"}, receive)
            task = asyncio.create_task(operation.run(request, work))
            try:
                await asyncio.wait_for(started.wait(), 2)
                if action == "cancel":
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    disconnected.set()
                    with self.assertRaises(Expired):
                        await task
                self.assertTrue(operation.cancelled.is_set())
                with self.assertRaises(Busy):
                    capacity.acquire("export")
            finally:
                release.set()
            async with asyncio.timeout(2):
                while capacity._active.total():
                    await asyncio.sleep(.01)
            self.assertEqual(await Operation("export", capacity).run(
                Request({"type": "http"}, asyncio.Event().wait), lambda: 10), 10)

    async def test_body_timeout_prevents_handler(self):
        scope = dict(type="http", path="/api/export", method="POST",
                     headers=[(b"content-type", b"application/json")])
        handler, send = AsyncMock(), AsyncMock()
        with patch("billing.api_guard.READ_SECONDS", .02):
            await ApiGuard(handler, Capacity())(scope, asyncio.Event().wait, send)
        handler.assert_not_called()
        self.assertEqual(send.await_args_list[0].args[0]["status"], 408)

    async def test_failure_releases_capacity(self):
        capacity = Capacity(total=1)
        request = Request({"type": "http"}, asyncio.Event().wait)
        with self.assertRaises(ZeroDivisionError):
            await Operation("export", capacity).run(request, lambda: 1 / 0)
        self.assertEqual(capacity._active.total(), 0)


class Timeout(TestCase):
    def test_expired_request_never_publishes_and_busy_request_gets_retry(self):
        capacity = Capacity(dict(LIMITS, calculate=Limit(20, 1, .2)))
        app = create_app("unused", {}, True, capacity=capacity)
        params = dict(start="2026-06-01", end="2026-06-30", clients=["A1"], vat_percent=20)
        release, started = Event(), Event()

        def delayed(*args, **kwargs):
            started.set()
            release.wait(4)
            return {"request": {}, "bills": []}

        with patch("billing.web.run", side_effect=delayed), patch("billing.web.Snapshots.publish") as publish:
            with TestClient(app, base_url="http://localhost") as client:
                try:
                    self.assertEqual(client.post("/api/calculate", json=params).status_code, 504)
                    self.assertTrue(started.is_set())
                    busy = client.post("/api/calculate", json=params)
                    self.assertEqual(busy.status_code, 429)
                    self.assertIn("retry-after", busy.headers)
                finally:
                    release.set()
            publish.assert_not_called()
            self.assertEqual(capacity._active.total(), 0)
