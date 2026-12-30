"""Локальная проверка ограничений и журнала без подключения к сети и PostgreSQL."""
from contextlib import nullcontext
from datetime import date
import json
from time import monotonic
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response

from billing import repository as db
from billing.api_guard import ApiGuard, BODY_LIMIT, logger
from billing.models import MAX_CLIENTS
from billing.operations import Capacity, LIMITS, Limit
from billing.web import create_app


PARAMS = dict(start="2026-06-01", end="2026-06-30", clients=["TestCode"], vat_percent=20)


class BodyLimits(IsolatedAsyncioTestCase):
    async def post(self, chunks, lengths=()):
        scope = dict(type="http", method="POST", path="/api/calculate",
                     headers=[(b"content-type", b"application/json")] +
                             [(b"content-length", value) for value in lengths])
        receive = AsyncMock(side_effect=[
            dict(type="http.request", body=data, more_body=i < len(chunks) - 1)
            for i, data in enumerate(chunks)
        ])
        send = AsyncMock()
        parsed = []

        async def handler(scope, receive, send):
            parsed.append(await Request(scope, receive).json())
            await Response(status_code=204)(scope, receive, send)

        await ApiGuard(handler, Capacity())(scope, receive, send)
        return send.await_args_list[0].args[0]["status"], receive.await_count, parsed

    async def test_exact_limit_and_streamed_overflow_without_content_length(self):
        body = json.dumps(PARAMS).encode().ljust(BODY_LIMIT)
        self.assertEqual(await self.post([body[:5], body[5:]]), (204, 2, [PARAMS]))
        for lengths in ([], [b"9"]):
            with self.subTest(lengths=lengths):
                # Последнюю часть не читаем, отклоняем запрос до разбора JSON.
                self.assertEqual(await self.post([body, b" ", b" "], lengths), (413, 2, []))

    async def test_declared_length_checked_before_read_and_after_stream(self):
        for lengths, expected in [([str(BODY_LIMIT + 1).encode()], 413),
                                  ([b"abc"], 400), ([b"2", b"2"], 400), ([b"-1"], 400)]:
            with self.subTest(lengths=lengths):
                self.assertEqual(await self.post([b"{}"], lengths), (expected, 0, []))
        self.assertEqual(await self.post([b"{}"], [b"3"]), (400, 1, []))


class ApiLimits(TestCase):
    def client(self, rules=None, capacity=None):
        app = create_app("private-test-dsn", rules or {}, True, capacity=capacity)
        return self.enterContext(TestClient(app, base_url="http://localhost"))

    def test_bad_origin_or_mime_rejected_before_calculation(self):
        client = self.client()
        with patch("billing.web.run") as run:
            for headers in [{"origin": "http://example.invalid"}, {"content-type": "text/plain"}]:
                with self.subTest(headers=headers):
                    response = client.post("/api/calculate", json=PARAMS, headers=headers)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertTrue(response.headers["x-request-id"])
            run.assert_not_called()

    def test_calculation_and_download_validation(self):
        client = self.client()
        codes = [f"A{i}" for i in range(MAX_CLIENTS)]
        codes[0] = "A_123456-0"
        with patch("billing.web.run", return_value={"request": {}, "bills": []}) as run:
            for clients in [codes + ["Extra"], ["A" * 11], ["A 1"], ["A", "A"], [], [""]]:
                with self.subTest(size=len(clients)):
                    self.assertEqual(client.post("/api/calculate", json=dict(PARAMS, clients=clients)).status_code, 422)
            run.assert_not_called()
            self.assertEqual(client.post("/api/calculate", json=dict(PARAMS, clients=codes)).status_code, 200)
            run.assert_called_once()
        with patch("billing.web.Snapshots.get_snapshot") as get:
            for token, code in [("X" * 31, "A"), ("X" * 33, "A"), ("!" * 32, "A"),
                                ("X" * 32, "A" * 11), ("X" * 32, None)]:
                body = dict(snapshot=token, client=code, format="act")
                self.assertEqual(client.post("/api/export", json=body).status_code, 422)
            get.assert_not_called()

    def test_missing_profile_or_inactive_client_rejected_before_payer_scan(self):
        client = self.client({"A": object(), "B": object()})
        with patch.object(db, "transaction", return_value=nullcontext(None)), \
                patch.object(db, "clients", return_value={"A": {}}), \
                patch.object(db, "validate_payers") as preflight:
            for code in ("B", "UNKNOWN"):
                result = client.post("/api/calculate", json=dict(PARAMS, clients=["A", code]))
                self.assertEqual(result.status_code, 422)
            preflight.assert_not_called()

    def test_rate_window_retry_after_and_separate_budgets(self):
        capacity = Capacity(dict(LIMITS, rate=Limit(1, 1, 10)))
        client = self.client(capacity=capacity)
        url = "/api/rate?day=2026-06-30"
        now = monotonic()
        with patch("billing.web.usd_on", return_value={"rate": "90"}) as quote, \
                patch("billing.operations.monotonic", return_value=now - 60) as clock:
            self.assertEqual(client.get(url).status_code, 200)
            clock.return_value = now - 1
            denied = client.get(url)
            self.assertEqual(denied.status_code, 429)
            self.assertEqual(denied.headers["retry-after"], "1")
            quote.assert_called_once()
            self.assertEqual(client.post("/api/calculate", json=PARAMS).status_code, 422)
            clock.return_value = now
            self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(quote.call_count, 2)

    def test_correlated_log_excludes_payload_and_token(self):
        client = self.client()
        bill = dict(client={"code": "TestCode"}, traffic=[], act_format="docx")
        result = dict(request={"end": date(2026, 6, 30)}, bills=[bill])
        with patch("billing.web.run", return_value=result), \
                patch("billing.web.check_act", return_value=dict(act_available=False, act_error="private-label")), \
                patch("billing.web.excel", return_value=b"private-document"), \
                self.assertLogs(logger, level="INFO") as logs:
            calc = client.post("/api/calculate?test=private-query", json=PARAMS)
            self.assertEqual(calc.status_code, 200)
            token = calc.json()["snapshot"]
            download = client.post("/api/export", json=dict(snapshot=token, format="xlsx", client="TestCode"))
            self.assertEqual(download.content, b"private-document")
        calculation_id = calc.headers["x-calculation-id"]
        self.assertEqual(download.headers["x-calculation-id"], calculation_id)
        self.assertNotEqual(calc.headers["x-request-id"], download.headers["x-request-id"])
        for response in (calc, download):
            entries = [line for line in logs.output if "request_id=" + response.headers["x-request-id"] in line]
            self.assertEqual(len(entries), 1)
            self.assertIn("calculation_id=" + calculation_id, entries[0])
            self.assertIn("status=200", entries[0])
            self.assertIn("duration_ms=", entries[0])
        for secret in (token, "TestCode", "private-"):
            self.assertNotIn(secret, "\n".join(logs.output))

    def test_unexpected_error_is_sanitized(self):
        client = self.client()
        with patch("billing.web.run", side_effect=RuntimeError("private-error")), \
                self.assertLogs(logger, level="INFO") as logs:
            response = client.post("/api/calculate", json=PARAMS)
        self.assertEqual(response.status_code, 500)
        self.assertIn("reason=internal", "\n".join(logs.output))
        for secret in ("TestCode", "private-"):
            self.assertNotIn(secret, response.text + "\n".join(logs.output))
