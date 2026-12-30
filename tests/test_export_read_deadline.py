"""Медленное чтение временного файла не блокирует HTTP и не теряет владение."""
import asyncio
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from billing.export_storage import CHUNK_SIZE, DownloadInterrupted, ExportLimit, ExportStorage
from billing.operations import Capacity, LIMITS, Limit, Operation
from tests.test_export_storage import make_response


class ReadDeadline(IsolatedAsyncioTestCase):
    async def test_blocked_read_heartbeat_deadline_disconnect_cancel_and_retry(self):
        for action in ("deadline", "disconnect", "cancel"):
            with self.subTest(action=action):
                storage = ExportStorage(max_files=1)
                capacity = Capacity(dict(LIMITS, export=Limit(40, 2, .3 if action == "deadline" else 3)))
                operation = Operation("export", capacity)
                content = b"x" * (CHUNK_SIZE + 1)
                response = make_response(storage, operation, content)
                artifact = response.artifact
                original_read = artifact.read
                loop = asyncio.get_running_loop()
                started, disconnect = asyncio.Event(), asyncio.Event()
                release = Event()
                reads = []
                messages = []

                def slow_read(size):
                    reads.append(size)
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(5):
                        raise RuntimeError("test release timeout")
                    return original_read(size)

                async def receive():
                    await disconnect.wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    messages.append(message)

                with patch.object(artifact, "read", side_effect=slow_read):
                    task = asyncio.create_task(response({}, receive, send))
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        # Heartbeat runs while actual disk read remains blocked.
                        await asyncio.wait_for(asyncio.sleep(.01), .1)
                        self.assertFalse(task.done())
                        self.assertFalse(release.is_set())
                        if action == "cancel":
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(task, 1)
                            self.assertEqual(operation.reason, "cancelled")
                        elif action == "disconnect":
                            disconnect.set()
                            await asyncio.wait_for(task, 1)
                            self.assertEqual(operation.reason, "disconnect")
                        else:
                            with self.assertRaises(DownloadInterrupted):
                                await asyncio.wait_for(task, 1)
                            self.assertEqual(operation.reason, "deadline")
                        # Guard's additional close must not interfere with worker.
                        response.close()
                        self.assertFalse(artifact._stream.closed)
                        self.assertEqual(storage.in_use(), (1, len(content)))
                        with self.assertRaises(ExportLimit):
                            storage.create()
                        self.assertEqual(reads, [CHUNK_SIZE])
                        self.assertEqual([m["type"] for m in messages], ["http.response.start"])
                    finally:
                        release.set()
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                        async with asyncio.timeout(2):
                            while storage.in_use() != (0, 0):
                                await asyncio.sleep(.01)
                    self.assertTrue(artifact._stream.closed)
                    self.assertEqual(reads, [CHUNK_SIZE])
                    # Reuse actual storage budget to prove no lingering reservation.
                    retry = make_response(storage, Operation("export", Capacity()), b"retry")
                    messages.clear()
                    await retry({}, asyncio.Event().wait, send)
                    self.assertEqual(b"".join(m["body"] for m in messages[1:]), b"retry")
                    self.assertEqual(storage.in_use(), (0, 0))

    async def test_read_failure_and_premature_eof_do_not_complete_download(self):
        for error in (OSError("PRIVATE_TEST_PATH"), b""):
            with self.subTest(error=type(error)):
                storage = ExportStorage(max_files=1)
                operation = Operation("export", Capacity())
                response = make_response(storage, operation, b"expected")
                messages = []

                async def send(message):
                    messages.append(message)

                with patch.object(response.artifact, "read", side_effect=[error]):
                    with self.assertRaises(DownloadInterrupted) as raised:
                        await response({}, asyncio.Event().wait, send)
                self.assertNotIn("PRIVATE_TEST_PATH", str(raised.exception))
                self.assertEqual(operation.reason, "delivery_error")
                self.assertTrue(operation.cancelled.is_set())
                self.assertEqual([m["type"] for m in messages], ["http.response.start"])
                self.assertEqual(storage.in_use(), (0, 0))
