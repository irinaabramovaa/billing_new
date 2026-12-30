from datetime import date, datetime
from decimal import Decimal, DecimalException
from http.client import HTTPException
from urllib.request import urlopen
from xml.etree import ElementTree as ET

from .pricing import BillingError


def usd_on(day: date):
    if day > date.today():
        raise BillingError("Дата курса ещё не наступила. Для прогноза введите курс вручную.")
    url = f"https://www.cbr.ru/scripts/XML_daily.asp?date_req={day:%d/%m/%Y}"
    try:
        with urlopen(url, timeout=8) as response:
            xml = response.read(500_000)
        root = ET.fromstring(xml)
        published = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        if published > day:
            raise ValueError("Некорректная дата котировки")
        for item in root.findall("Valute"):
            if item.findtext("CharCode") == "USD":
                value = Decimal(item.findtext("Value", "").replace(",", "."))
                nominal = Decimal(item.findtext("Nominal", ""))
                if not value.is_finite() or not nominal.is_finite() or nominal <= 0 or value <= 0:
                    raise ValueError("Некорректная котировка")
                rate = (value / nominal).quantize(Decimal("0.000001"))
                return {"rate": format(rate, "f").rstrip("0").rstrip("."),
                        "requested": day, "published": published}
    except (OSError, HTTPException, ET.ParseError, LookupError, ValueError, DecimalException) as exc:
        raise BillingError("Не удалось получить курс ЦБ. Проверьте сеть или введите курс вручную.") from exc
    raise BillingError("В ответе ЦБ нет курса USD. Введите курс вручную.")
