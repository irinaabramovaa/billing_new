"""Границы представимости XLSX, не зависящие от денежной методики."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re

from .pricing import BillingError

# Excel сохраняет не более 15 значащих десятичных цифр.
MAX_INTEGER = 999_999_999_999_999
MAX_TEXT = 32767
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def number(value):
    """Отказываем вместо тихой потери разрядов при записи/чтении Excel."""
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) <= MAX_INTEGER:
            return
        raise BillingError("Число превышает безопасную точность Excel (15 цифр).")
    if not isinstance(value, (float, Decimal)):
        raise BillingError("В Excel ожидалось числовое значение.")
    exact = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not exact.is_finite() or exact.copy_abs() > MAX_INTEGER:
        raise BillingError("Число превышает безопасную точность Excel (15 цифр).")
    # Не используем normalize()/round() в текущем Decimal-контексте:
    # это могло бы незаметно отбросить значащие разряды до проверки.
    if exact and exact.copy_abs() < Decimal("2.2250738585072014E-308"):
        raise BillingError("Число выходит за поддерживаемый диапазон Excel.")
    if Decimal(format(float(exact), ".15g")) != exact:
        raise BillingError("Число превышает безопасную точность Excel (15 цифр).")


def text(value, *, limit=MAX_TEXT):
    """Проверяем до Cell.value: openpyxl обрезает длинные строки."""
    try:
        # Длина в UTF-16 учитывает символы вне BMP.
        units = len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise BillingError("Текст содержит недопустимые символы Excel.") from exc
    if units > limit or value.count("\n") > 253:
        raise BillingError("Текст превышает допустимую длину Excel.")
    if _ILLEGAL.search(value):
        raise BillingError("Текст содержит недопустимые символы Excel.")


def value(item):
    if isinstance(item, str):
        text(item)
    elif isinstance(item, (int, float, Decimal)):
        number(item)
    elif item is None or isinstance(item, (date, datetime, time, timedelta)):
        return
    else:
        # В частности, openpyxl сам декодирует bytes как строку: это
        # обходит проверку длины и может превратить b"=..." в формулу.
        raise BillingError("Неподдерживаемый тип данных для Excel.")
