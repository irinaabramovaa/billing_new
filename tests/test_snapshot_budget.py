"""Synthetic snapshot budget, isolation, expiry and cancellation regressions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Event, current_thread
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from billing.operations import Expired
from billing.pricing import BillingError
from billing.snapshots import ActCache, Snapshots, preview
from billing.web import create_app


class SnapshotBudgetTests(TestCase):
    def test_isolation_and_preview_encoder(self):
        day = date(2026, 6, 30)
        money = Decimal("10.12")
        row = dict(day=day, smi="MVT", gateway=None, has_symbols=False,
                   service="ALL", included=True, paid=3, written=3, symbols=0,
                   sender="private-sender")
        bill = dict(client={"code": "A"}, traffic=[row], net=money,
                    extra={"headers": ["test"], "rows": [("private-extra",)]})
        result = dict(request={"end": day, "clients": ["A"]}, bills=[bill])
        token = "x" * 32
        expected = jsonable_encoder(preview(result, token), custom_encoder={Decimal: str})
        store = Snapshots()
        prepared = store.prepare(result, token=token)
        self.assertEqual(store.used_bytes, 0)
        with self.assertRaises(BillingError):
            store.get(token)
        self.assertEqual(jsonable_encoder(preview(prepared.result, token), custom_encoder={Decimal: str}), expected)
        row["paid"] = 999
        bill["client"]["code"] = "B"
        bill["extra"]["rows"].append(("another",))
        result["request"]["clients"].append("B")
        self.assertEqual(store.publish(prepared), token)
        with store.borrow(token) as snapshot:
            self.assertEqual(snapshot.result["bills"][0]["traffic"][0]["paid"], 3)
            self.assertEqual(snapshot.result["request"]["clients"], ("A",))
            self.assertEqual(snapshot.result["bills"][0]["extra"]["rows"], (("private-extra",),))
            with self.assertRaises(TypeError):
                snapshot.result["bills"][0]["traffic"][0]["paid"] = 123
            with self.assertRaises(AttributeError):
                snapshot.result["bills"].append(bill)
            self.assertEqual(jsonable_encoder(preview(snapshot.result, token), custom_encoder={Decimal: str}), expected)
            self.assertNotIn("private-", str(expected))

    def test_cutoff_before_copy_and_no_eviction_on_oversize(self):
        store = Snapshots(limit=1, max_bytes=1024, max_snapshot_bytes=512)
        old = store.put({"x": 1})
        before = store.used_bytes
        # Объект не поддерживается, но обход даже не начинается: контейнер
        # уже больше лимита. Проверяем причину отказа, не только его факт.
        with self.assertRaisesRegex(BillingError, "лимит памяти снимка"):
            store.prepare({"large": [object()] * 1000}, token="a" * 32)
        with self.assertRaisesRegex(BillingError, "лимит памяти снимка"):
            store.put({"large": "x" * 1024}, token="b" * 32)
        self.assertEqual(store.used_bytes, before)
        self.assertEqual(list(store.items), [old])
        self.assertEqual(store.get(old)["x"], 1)

    def test_aggregate_budget_evicts_oldest_unpinned(self):
        data = {"x": "x" * 100}
        size = Snapshots().prepare(data).bytes
        store = Snapshots(limit=4, max_bytes=2 * size)
        a, b = store.put(data), store.put(data)
        self.assertEqual(store.used_bytes, 2 * size)
        with store.borrow(a):
            c = store.put(data)
            self.assertEqual(list(store.items), [a, c])
            with self.assertRaises(BillingError):
                store.get(b)
            with store.borrow(c):
                before = store.used_bytes
                with self.assertRaisesRegex(BillingError, "Недостаточно памяти"):
                    store.put(data)
                self.assertEqual(list(store.items), [a, c])
                self.assertEqual(store.used_bytes, before)
        d = store.put(data)
        self.assertEqual(list(store.items), [c, d])
        self.assertEqual(store.used_bytes, 2 * size)

    def test_failed_publication_does_not_evict_unpinned_items(self):
        data = {"x": "a" * 100}
        large = {"x": "a" * 700}
        probe = Snapshots()
        small_size = probe.prepare(data).bytes
        large_size = probe.prepare(large).bytes
        store = Snapshots(limit=4, max_bytes=max(2 * small_size, large_size))
        a, b = store.put(data), store.put(data)
        with store.borrow(a):
            prepared = store.prepare(large)
            expected = small_size + prepared.bytes
            self.assertGreater(expected, store.max_bytes)
            with self.assertRaisesRegex(BillingError, "Недостаточно памяти"):
                store.publish(prepared)
            self.assertEqual(list(store.items), [a, b])
            self.assertEqual(store.used_bytes, 2 * small_size)
            with self.assertRaises(BillingError):
                store.get(prepared.token)

    def test_cancelled_publication_leaves_original_snapshot(self):
        store = Snapshots(limit=1)
        a = store.put({"x": 1})
        prepared = store.prepare({"x": 2})
        before = store.used_bytes
        with self.assertRaises(Expired):
            store.publish(prepared, check=Mock(side_effect=Expired))
        self.assertEqual(list(store.items), [a])
        self.assertEqual(store.used_bytes, before)
        with self.assertRaises(BillingError):
            store.get(prepared.token)

    def test_expired_pinned_snapshot_retains_budget_until_last_reader(self):
        store = Snapshots(limit=1, ttl=30)
        with patch("billing.snapshots.monotonic", return_value=100) as clock:
            token = store.put({"x": "demo"})
            before = store.used_bytes
            with store.borrow(token) as first:
                with store.borrow(token) as second:
                    clock.return_value = 130
                    self.assertIs(first, second)
                    with self.assertRaises(BillingError):
                        with store.borrow(token):
                            self.fail("Истёкший токен снова доступен")
                    self.assertFalse(store.items)
                    self.assertEqual(store.used_bytes, before)
                    self.assertEqual(second.result["x"], "demo")
                    with self.assertRaisesRegex(BillingError, "Недостаточно памяти"):
                        store.put({"x": 1})
                self.assertEqual(store.used_bytes, before)
            self.assertEqual(store.used_bytes, 0)
            replacement = store.put({"x": 2})
            self.assertEqual(store.get(replacement)["x"], 2)

    def test_export_thread_holds_budget_after_request_expiration(self):
        store = Snapshots(limit=1, ttl=30)
        entered, release = Event(), Event()

        def work(token):
            with store.borrow(token) as snapshot:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test timeout")
                self.assertEqual(snapshot.result["x"], 1)
                raise Expired

        with patch("billing.snapshots.monotonic", return_value=100) as clock, ThreadPoolExecutor(1) as pool:
            token = store.put({"x": 1})
            held = store.used_bytes
            future = pool.submit(work, token)
            try:
                self.assertTrue(entered.wait(5))
                clock.return_value = 130
                self.assertEqual(store.used_bytes, held)
                self.assertFalse(store.items)
                with self.assertRaisesRegex(BillingError, "Недостаточно памяти"):
                    store.put({"x": 2})
            finally:
                release.set()
            with self.assertRaises(Expired):
                future.result(timeout=5)
            self.assertEqual(store.used_bytes, 0)

    def test_invalid_result_never_visible_and_no_payload_in_error(self):
        store = Snapshots()
        cycle = []
        cycle.append(cycle)
        for value in (cycle, object()):
            with self.subTest(kind=type(value)), self.assertRaises(BillingError) as err:
                store.put({"private-value": value})
            self.assertNotIn("private-value", str(err.exception))
            self.assertEqual(store.used_bytes, 0)
            self.assertFalse(store.items)
        with self.assertRaises(BillingError):
            store.publish(Snapshots().prepare({"x": 1}))

    def test_oversized_api_result_fails_before_preview(self):
        store = Snapshots(max_bytes=1024, max_snapshot_bytes=512)
        params = dict(start="2026-06-01", end="2026-06-30", clients=["A"], vat_percent=20)
        bill = dict(client={"code": "A"}, traffic=[], act_format="docx", extra="x" * 1024)
        with patch("billing.web.Snapshots", return_value=store), \
                patch("billing.web.run", return_value=dict(request={}, bills=[bill])), \
                patch("billing.web.check_act", return_value=dict(act_available=True, act_error="")), \
                patch("billing.web.preview") as summarize, \
                TestClient(create_app("synthetic-test", {}, True), base_url="http://localhost") as client:
            response = client.post("/api/calculate", json=params)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("snapshot", response.json())
            self.assertRegex(response.json()["error"], "лимит памяти снимка")
            summarize.assert_not_called()
            self.assertEqual(store.used_bytes, 0)
            self.assertFalse(store.items)


class ActCacheCancellationTests(TestCase):
    def test_cancelled_build_is_not_cached(self):
        cache = ActCache()
        cancelled = Event()

        def check():
            if cancelled.is_set():
                raise Expired

        def build(template):
            cancelled.set()
            return template

        with patch("billing.snapshots.checkpoint", side_effect=check):
            with self.assertRaises(Expired):
                cache.get_or_build("A", lambda: b"demo", build)
            cancelled.clear()
            render = Mock(return_value=b"demo")
            self.assertEqual(cache.get_or_build("A", lambda: b"demo", render), b"demo")
            render.assert_called_once()

    def test_waiter_can_cancel_before_read_or_render(self):
        cache = ActCache()
        rendering, release, waiting = Event(), Event(), Event()
        waiter_thread = None

        def check():
            if current_thread() is waiter_thread:
                raise Expired

        def render(template):
            rendering.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return b"doc"

        read = Mock(return_value=b"demo")
        build = Mock(return_value=b"doc")

        def waiter():
            nonlocal waiter_thread
            waiter_thread = current_thread()
            waiting.set()
            return cache.get_or_build("A", read, build)

        with patch("billing.snapshots.checkpoint", side_effect=check), ThreadPoolExecutor(2) as pool:
            owner = pool.submit(cache.get_or_build, "A", lambda: b"demo", render)
            try:
                self.assertTrue(rendering.wait(5))
                task = pool.submit(waiter)
                self.assertTrue(waiting.wait(5))
                with self.assertRaises(Expired):
                    task.result(timeout=3)
                read.assert_not_called()
                build.assert_not_called()
            finally:
                release.set()
            self.assertEqual(owner.result(timeout=3), b"doc")
