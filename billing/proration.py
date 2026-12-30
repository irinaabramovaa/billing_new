"""Календарные дни действия стандартного ежемесячного платежа."""
from calendar import monthrange
from datetime import date

from .pricing import BillingError


def fixed_days(first, last, start, end):
    """Включительное пересечение двух интервалов и число дней месяца расчёта.

    first/last — границы действия услуги (SQL уже ограничивает их периодом).
    start/end — один выбранный календарный месяц или его часть.
    """
    if any(type(value) is not date for value in (first, last, start, end)):
        raise BillingError("Для пропорциональной платы нужны календарные даты.")
    if first > last or start > end or (start.year, start.month) != (end.year, end.month):
        raise BillingError("Некорректный период для пропорциональной платы.")
    active_days = max(0, (min(last, end) - max(first, start)).days + 1)
    return active_days, monthrange(start.year, start.month)[1]
