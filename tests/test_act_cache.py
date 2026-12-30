from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import Mock, patch

from billing.pricing import BillingError
from billing.snapshots import ActCache, Snapshots


class ActCacheTests(TestCase):
    def test_limit_evicts_least_recently_used_and_skips_oversize(self):
        cache = ActCache(max_bytes=4)
        build = Mock(side_effect=lambda template: template)

        def download(key):
            return cache.get_or_build(key, lambda: key, build)

        for key in (b"aa", b"bb", b"aa", b"cc", b"large", b"large", b"aa", b"bb"):
            self.assertEqual(download(key), key)
        self.assertEqual([call.args[0] for call in build.call_args_list],
                         [b"aa", b"bb", b"cc", b"large", b"large", b"bb"])

    def test_parallel_requests_share_render_without_blocking_other_clients(self):
        cache = ActCache()
        start = Barrier(3, timeout=5)
        rendering, release = Event(), Event()

        def render(template):
            rendering.set()
            self.assertTrue(release.wait(5))
            return b"document"

        build = Mock(side_effect=render)

        def download():
            start.wait()
            return cache.get_or_build("A", lambda: b"template", build)

        with ThreadPoolExecutor(max_workers=3) as pool:
            requests = [pool.submit(download) for _ in range(2)]
            start.wait()
            try:
                self.assertTrue(rendering.wait(5))
                other = pool.submit(cache.get_or_build, "B", lambda: b"B", bytes)
                self.assertEqual(other.result(timeout=3), b"B")
            finally:
                release.set()
            self.assertEqual([request.result() for request in requests], [b"document"] * 2)
        build.assert_called_once_with(b"template")

    def test_cached_act_expires_with_snapshot(self):
        snapshots = Snapshots(limit=1, ttl=30)
        with patch("billing.snapshots.monotonic", return_value=100) as clock:
            token = snapshots.put({})
            snapshots.get_snapshot(token).acts.get_or_build("A", lambda: b"A", bytes)
            clock.return_value = 130
            with self.assertRaises(BillingError):
                snapshots.get_snapshot(token)
            self.assertFalse(snapshots.items)
