"""Политика транспорта ЦБ через настоящий OpenerDirector, без сетевого I/O."""
from datetime import date
from email.message import Message
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.request import build_opener, FTPHandler, HTTPHandler, HTTPSHandler, ProxyHandler
from urllib.response import addinfourl

from billing.cbr import usd_on, urlopen
from billing.pricing import BillingError


DAY = date(2026, 6, 30)
URL = "https://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026"
XML = (b'<ValCurs Date="29.06.2026"><Valute><CharCode>USD</CharCode>'
       b'<Nominal>10</Nominal><Value>991,2500000</Value></Valute></ValCurs>')


class _Body(BytesIO):
    def __init__(self):
        super().__init__(XML)
        self.read_count = 0

    def read(self, *args, **kwargs):
        self.read_count += 1
        return super().read(*args, **kwargs)


class _MemoryTransport(HTTPHandler, HTTPSHandler, FTPHandler):
    """Только заменяем физический transport, остальная цепочка urllib штатная."""

    def __init__(self, *, status=200, location=None, final_url=None):
        self.status = status
        self.location = location
        self.final_url = final_url
        self.requests = []
        self.bodies = []

    def _open(self, req):
        self.requests.append(req.full_url)
        headers = Message()
        first = len(self.requests) == 1
        status = self.status if first else 200
        if first and self.location is not None:
            headers["Location"] = self.location
        body = _Body()
        self.bodies.append(body)
        response = addinfourl(body, headers, self.final_url or req.full_url, status)
        response.msg = "Synthetic response"
        return response

    http_open = https_open = ftp_open = _open


class CbrRedirectPolicy(TestCase):
    def get_quote(self, transport):
        # Реальный build_opener регистрирует наш HTTP/HTTPS/FTP handler вместо
        # штатного socket transport. Прокси также отключены только в тесте.
        def make_opener(*handlers):
            return build_opener(*handlers, ProxyHandler({}), transport)

        with patch("billing.cbr.build_opener", side_effect=make_opener), \
             patch("billing.cbr.cbr_today", return_value=date(2026, 12, 30)):
            return usd_on(DAY)

    def assert_rejected(self, transport):
        with self.assertRaisesRegex(BillingError, "Не удалось получить официальный курс USD") as error:
            self.get_quote(transport)
        self.assertTrue(error.exception.__suppress_context__)
        self.assertEqual(transport.requests, [URL])
        self.assertEqual(len(transport.bodies), 1)
        self.assertTrue(transport.bodies[0].closed)
        # Запрещённый ответ не должен даже разбираться как официальный XML.
        self.assertEqual(transport.bodies[0].read_count, 0)
        self.assertNotIn("synthetic.invalid", str(error.exception))

    def test_exact_https_request_preserves_rate_and_dates(self):
        transport = _MemoryTransport()
        self.assertEqual(self.get_quote(transport), {
            "rate": "99.125", "requested": DAY, "published": date(2026, 6, 29)
        })
        self.assertEqual(transport.requests, [URL])
        self.assertEqual(transport.bodies[0].read_count, 1)
        self.assertTrue(transport.bodies[0].closed)

    def test_redirect_statuses_rejected_before_next_request(self):
        for status in (301, 302, 303, 307, 308):
            for location in (
                "http://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026",
                "https://synthetic.invalid/never-request",
                "/scripts/XML_daily.asp?date_req=29/06/2026",
                URL,
            ):
                with self.subTest(status=status, location=location):
                    self.assert_rejected(_MemoryTransport(status=status, location=location))

    def test_final_url_checked_even_if_transport_returns_success(self):
        for url in (
            "http://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026",
            "https://synthetic.invalid/never-request",
            "https://www.cbr.ru/other/path?date_req=30/06/2026",
            "https://www.cbr.ru/scripts/XML_daily.asp?date_req=29/06/2026",
            "https://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026&different=1",
        ):
            with self.subTest(url=url):
                self.assert_rejected(_MemoryTransport(final_url=url))

    def test_transport_refuses_nonofficial_initial_url(self):
        for url in (
            "http://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026",
            "https://synthetic.invalid/never-request",
            "https://www.cbr.ru@synthetic.invalid/scripts/XML_daily.asp?date_req=30/06/2026",
            "https://www.cbr.ru/scripts/XML_daily.asp?date_req=30/06/2026&different=1",
        ):
            with self.subTest(url=url), patch("billing.cbr.build_opener") as make_opener:
                with self.assertRaises(ValueError):
                    with urlopen(url, timeout=8):
                        self.fail("Недопустимый адрес прошёл проверку")
                make_opener.assert_not_called()

    def test_http_error_closes_response_without_read(self):
        self.assert_rejected(_MemoryTransport(status=503))
