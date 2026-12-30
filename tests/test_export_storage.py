"""Лимиты временных выгрузок, отправка и все пути освобождения файла."""
import asyncio
import traceback
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from starlette.requests import Request

from billing.api_guard import ApiGuard
from billing.export_storage import (CHUNK_SIZE, DownloadInterrupted, ExportLimit,
                                    ExportResponse, ExportStorage)
from billing.operations import Capacity, Expired, Limit, LIMITS, Operation
from billing.pricing import BillingError
from billing.snapshots import Snapshots
from billing.web import create_app


def make_file(storage, content):
    artifact = storage.create()
    try:
        artifact.write(content)
        return artifact.finish()
    except BaseException:
        artifact.close()
        raise


def make_response(storage, operation, content=b"test"):
    return ExportResponse(make_file(storage, content), operation,
                          media_type="application/zip", filename="demo.zip")


class Storage(TestCase):
    def test_seek_growth_quota_and_cleanup(self):
        with TemporaryDirectory() as directory, patch(
                "billing.export_storage.TemporaryFile", side_effect=NamedTemporaryFile):
            storage = ExportStorage(max_file_bytes=12, max_total_bytes=16, max_files=2,
                                    max_member_bytes=12, directory=directory)
            a = storage.create()
            b = storage.create()
            names = [Path(f._stream.name) for f in (a, b)]
            try:
                a.write(b"12345678")
                a.seek(0)
                a.write(b"ABC")
                self.assertEqual(storage.in_use(), (2, 8))
                b.write(b"12345678")
                self.assertEqual(storage.in_use(), (2, 16))
                with self.assertRaises(ExportLimit):
                    b.write(b"9")
                with self.assertRaises(ExportLimit):
                    storage.create()
                a.seek(0)
                self.assertEqual(a.read(8), b"ABC45678")
                self.assertTrue(all(name.exists() for name in names))
                a.close()
                self.assertEqual(storage.in_use(), (1, 8))
                with self.assertRaises(ExportLimit):
                    b.write(b"12345")
            finally:
                a.close()
                b.close()
            self.assertEqual(storage.in_use(), (0, 0))
            self.assertFalse(any(name.exists() for name in names))

    def test_quota_released_if_close_reports_error_after_closing(self):
        storage = ExportStorage()
        artifact = make_file(storage, b"sample")
        stream = artifact._stream

        class CloseError:
            @property
            def closed(self):
                return stream.closed

            def close(self):
                stream.close()
                raise OSError("private-path")

        artifact._stream = CloseError()
        self.assertTrue(artifact.close())
        self.assertTrue(artifact.close())
        self.assertEqual(storage.in_use(), (0, 0))

    def test_still_open_after_close_failure_retried_without_fake_release(self):
        storage = ExportStorage(max_files=1)
        artifact = make_file(storage, b"sample")
        stream = artifact._stream

        class CloseErrorOnce:
            failed = False

            @property
            def closed(self):
                return stream.closed

            def close(self):
                if not self.failed:
                    self.failed = True
                    raise OSError("private-path")
                stream.close()

        artifact._stream = CloseErrorOnce()
        self.assertFalse(artifact.close())
        self.assertEqual(storage.in_use(), (1, 6))
        second = storage.create()  # Повтор закрытия выполняется до проверки квоты.
        second.close()
        self.assertTrue(stream.closed)
        self.assertEqual(storage.in_use(), (0, 0))


class Streaming(IsolatedAsyncioTestCase):
    async def test_complete_stream_and_content_length(self):
        storage = ExportStorage()
        content = b"A" * (CHUNK_SIZE + 10)
        response = make_response(storage, Operation("export", Capacity()), content)
        messages = []

        async def send(message):
            messages.append(message)

        await response({}, asyncio.Event().wait, send)
        self.assertEqual(dict(messages[0]["headers"])[b"content-length"], str(len(content)).encode())
        self.assertEqual(b"".join(m["body"] for m in messages[1:]), content)
        self.assertEqual([len(m["body"]) for m in messages[1:]], [CHUNK_SIZE, 10, 0])
        self.assertEqual(storage.in_use(), (0, 0))

    async def test_disconnect_timeout_cancel_and_send_error(self):
        for action in ("disconnect", "timeout", "cancel", "send_error"):
            with self.subTest(action=action):
                storage = ExportStorage()
                capacity = Capacity(dict(LIMITS, export=Limit(40, 2, .05 if action == "timeout" else 2)))
                operation = Operation("export", capacity)
                response = make_response(storage, operation)
                sent, disconnected = asyncio.Event(), asyncio.Event()

                async def receive():
                    await disconnected.wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    if message["type"] == "http.response.body":
                        sent.set()
                        if action == "send_error":
                            raise OSError("private-path")
                        await asyncio.Event().wait()

                task = asyncio.create_task(response({}, receive, send))
                await asyncio.wait_for(sent.wait(), 1)
                if action == "cancel":
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                elif action == "timeout":
                    with self.assertRaises(DownloadInterrupted):
                        await task
                    self.assertEqual(operation.reason, "deadline")
                else:
                    if action == "disconnect":
                        disconnected.set()
                    await task
                    self.assertEqual(operation.reason, "disconnect")
                self.assertEqual(storage.in_use(), (0, 0))

    async def test_unexpected_delivery_error_is_sanitized_and_releases_quota(self):
        storage = ExportStorage()
        operation = Operation("export", Capacity())
        response = make_response(storage, operation)
        sent = []

        async def send(message):
            sent.append(message["type"])
            if message["type"] == "http.response.body":
                raise RuntimeError("SYNTHETIC_SENSITIVE_SENTINEL")

        try:
            await response({}, asyncio.Event().wait, send)
        except DownloadInterrupted as exc:
            rendered = "".join(traceback.format_exception(exc))
            self.assertNotIn("SYNTHETIC_SENSITIVE_SENTINEL", rendered)
        else:
            self.fail("Incomplete response must be interrupted")
        self.assertEqual(sent, ["http.response.start", "http.response.body"])
        self.assertEqual(operation.reason, "delivery_error")
        self.assertTrue(operation.cancelled.is_set())
        self.assertEqual(storage.in_use(), (0, 0))

    async def test_result_lease_abandoned_before_worker_returns(self):
        storage = ExportStorage()
        capacity = Capacity(dict(LIMITS, export=Limit(40, 1, .05)))
        operation = Operation("export", capacity)
        started = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        def worker():
            response = make_response(storage, operation)
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            return response

        request = Request({"type": "http"}, asyncio.Event().wait)
        task = asyncio.create_task(operation.run(request, worker, discard=lambda result: result.close()))
        try:
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaises(Expired):
                await task
            self.assertEqual(storage.in_use(), (1, 4))
            self.assertEqual(capacity._active.total(), 1)
        finally:
            release.set()
        async with asyncio.timeout(2):
            while capacity._active.total():
                await asyncio.sleep(.01)
        self.assertEqual(storage.in_use(), (0, 0))

    async def test_disconnect_and_worker_completion_in_same_wait(self):
        storage = ExportStorage()
        operation = Operation("export", Capacity())

        async def receive():
            return {"type": "http.disconnect"}

        real_wait = asyncio.wait

        async def wait_both(tasks, **kwargs):
            return await real_wait(tasks, timeout=1, return_when=asyncio.ALL_COMPLETED)

        with patch("billing.operations.asyncio.wait", side_effect=wait_both):
            with self.assertRaises(Expired):
                await operation.run(Request({"type": "http"}, receive),
                                    lambda: make_response(storage, operation),
                                    discard=lambda result: result.close())
        self.assertEqual(operation.reason, "disconnect")
        self.assertEqual(storage.in_use(), (0, 0))

    async def test_guard_closes_result_before_response_is_called(self):
        storage = ExportStorage()
        capacity = Capacity()
        messages = asyncio.Queue()
        messages.put_nowait({"type": "http.request", "body": b"{}", "more_body": False})

        async def handler(scope, receive, send):
            operation = scope["state"]["operation"]
            await operation.run(Request(scope, receive), lambda: make_response(storage, operation),
                                discard=lambda result: result.close())
            self.assertEqual(storage.in_use(), (1, 4))
            raise asyncio.CancelledError

        scope = dict(type="http", path="/api/export", method="POST",
                     headers=[(b"content-type", b"application/json")])
        with self.assertRaises(asyncio.CancelledError):
            await ApiGuard(handler, capacity)(scope, messages.get, None)
        self.assertEqual(storage.in_use(), (0, 0))


class ExportApi(TestCase):
    def client(self, storage):
        snapshots = Snapshots()
        token = snapshots.put({"request": {"end": date(2026, 6, 30)},
                               "bills": [{"client": {"code": "A1"}, "act_format": "docx"}]})
        return TestClient(create_app("unused", {}, True, snapshots=snapshots, export_storage=storage),
                          base_url="http://localhost"), token

    def test_ordinary_zip_and_render_failure_cleanup(self):
        storage = ExportStorage()
        client, token = self.client(storage)
        with patch("billing.web.excel", return_value=b"excel"), \
                patch("billing.web.read_template", return_value=b"synthetic-template"), \
                patch("billing.web.build_act", return_value=b"act") as act:
            req = dict(snapshot=token, format="xlsx", client="A1")
            response = client.post("/api/export", json=req)
            self.assertEqual(response.content, b"excel")
            self.assertEqual(response.headers["content-length"], "5")
            self.assertEqual(response.headers["content-disposition"],
                             'attachment; filename="A1_2026-06-30.xlsx"')
            self.assertEqual(storage.in_use(), (0, 0))
            response = client.post("/api/export", json=dict(snapshot=token, format="zip"))
            self.assertEqual(response.status_code, 200)
            with ZipFile(BytesIO(response.content)) as archive:
                self.assertEqual(archive.testzip(), None)
                self.assertEqual(archive.read("A1_2026-06-30.xlsx"), b"excel")
                self.assertEqual(archive.read("A1_2026-06-30_act.docx"), b"act")
            self.assertEqual(storage.in_use(), (0, 0))
            act.side_effect = BillingError("Синтетическая ошибка акта.")
            with patch("billing.web.read_template", return_value=b"other-template"):
                response = client.post("/api/export", json=dict(snapshot=token, format="zip"))
            self.assertEqual(response.status_code, 422)
            self.assertEqual(storage.in_use(), (0, 0))

    def test_member_and_whole_zip_limit_cleanup(self):
        for storage, format in [(ExportStorage(max_member_bytes=4), "xlsx"),
                                (ExportStorage(max_file_bytes=100), "zip")]:
            client, token = self.client(storage)
            with patch("billing.web.excel", return_value=b"12345"), \
                    patch("billing.web.read_template", return_value=b"synthetic-template"), \
                    patch("billing.web.build_act", return_value=b"act"):
                response = client.post("/api/export", json=dict(snapshot=token, format=format, client="A1"))
            self.assertEqual(response.status_code, 422)
            self.assertEqual(storage.in_use(), (0, 0))
