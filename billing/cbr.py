from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from fractions import Fraction
from http.client import HTTPException
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener
from xml.etree import ElementTree as ET

from .operations import checkpoint, remaining_ms
from .pricing import BillingError


MAX_RESPONSE_BYTES = 500_000
_OFFICIAL_ENDPOINT = "https://www.cbr.ru/scripts/XML_daily.asp"
_OFFICIAL_URL = re.compile(re.escape(_OFFICIAL_ENDPOINT) + r"\?date_req=[0-9]{2}/[0-9]{2}/[0-9]{1,4}")


class _NoRedirect(HTTPRedirectHandler):
    """Не переходим по Location, даже если следующий адрес похож на ЦБ."""

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        raise ValueError("Перенаправление при получении курса USD запрещено")

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


@contextmanager
def urlopen(url, *, timeout):
    """Локальный transport ЦБ: стандартная HTTPS/TLS, без redirect и fallback.

    URL формируется самим usd_on. Не устанавливаем глобальный opener, чтобы
    политика ЦБ не влияла на другие операции или параллельные запросы.
    """
    if not _OFFICIAL_URL.fullmatch(url):
        raise ValueError("Неожиданный адрес запроса ЦБ")
    try:
        response = build_opener(_NoRedirect()).open(url, timeout=timeout)
    except HTTPError as exc:
        # HTTPError тоже может владеть ещё открытым сетевым ответом.
        exc.close()
        raise
    with response:
        if response.geturl() != url:
            # Проверяем также фактический URL: тот же HTTPS host/path и дата.
            raise ValueError("Неожиданный адрес ответа ЦБ")
        yield response


def cbr_today():
    # Дата действия котировки Банка России определяется по Москве, а не
    # по локальной зоне сервера/пользователя.
    return datetime.now(timezone(timedelta(hours=3))).date()


def _exact_rate(item):
    values = item.findall("Value")
    nominals = item.findall("Nominal")
    if len(values) != 1 or len(nominals) != 1 or len(item.findall("CharCode")) != 1:
        raise ValueError("Неоднозначная котировка USD")
    value = (values[0].text or "").strip()
    nominal = (nominals[0].text or "").strip()
    # Официальный XML содержит десятичную сумму для положительного
    # целого номинала. Не допускаем экспоненты или неограниченные числа.
    if not re.fullmatch(r"[0-9]{1,20}(?:[,.][0-9]{1,20})?", value) or not re.fullmatch(r"[0-9]{1,15}", nominal):
        raise ValueError("Некорректный формат котировки USD")
    value = Decimal(value.replace(",", "."))
    nominal = int(nominal)
    if value <= 0 or nominal <= 0:
        raise ValueError("Некорректная котировка USD")
    # Не округляем официальный курс до поддерживаемой точности.
    # Fraction рассчитывает отношение точно, независимо от контекста Decimal.
    scaled = Fraction(value) * 1_000_000 / nominal
    if scaled.denominator != 1 or not 0 < scaled.numerator < 10**15:
        raise ValueError("Курс не представим с точностью и размером поля USD")
    whole, fractional = divmod(scaled.numerator, 1_000_000)
    return f"{whole}.{fractional:06d}".rstrip("0").rstrip(".")


def usd_on(day: date):
    if day > cbr_today():
        raise BillingError("Дата официального курса USD ещё не наступила.")
    url = f"{_OFFICIAL_ENDPOINT}?date_req={day:%d/%m/%Y}"
    try:
        checkpoint()
        with urlopen(url, timeout=min(8, remaining_ms() / 1000)) as response:
            xml = response.read(MAX_RESPONSE_BYTES + 1)
        checkpoint()
        if len(xml) > MAX_RESPONSE_BYTES:
            raise ValueError("Превышен допустимый размер ответа")
        root = ET.fromstring(xml)
        if root.tag != "ValCurs":
            raise ValueError("Неожиданный формат ответа")
        published = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        if published > day:
            raise ValueError("Некорректная дата котировки")
        usd = [item for item in root.findall("Valute") if item.findtext("CharCode") == "USD"]
        if len(usd) != 1:
            raise ValueError("Нет однозначной котировки USD")
        return {"rate": _exact_rate(usd[0]), "requested": day, "published": published}
    except (OSError, HTTPException, ET.ParseError, LookupError, ValueError, DecimalException):
        raise BillingError("Не удалось получить официальный курс USD на указанную дату. Повторите запрос.") from None
