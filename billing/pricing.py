"""Денежный расчёт. Все цены и курсы хранятся в Decimal."""
from decimal import Decimal, ROUND_HALF_UP

ZERO = Decimal("0")
ONE = Decimal("1")


class BillingError(ValueError):
    """Проверяемая ошибка входных данных или условий договора."""


class ProfileError(BillingError):
    """Профиль клиента отсутствует или не подходит для расчёта."""


def money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def check_zones(zones):
    start = 1
    if not zones:
        raise BillingError("У тарифа нет ступеней.")
    for z in zones:
        lo, hi, price = z["from_units"], z["to_units"], z["unit_price"]
        if start is None or lo != start or hi is not None and hi < lo:
            raise BillingError(f"Разрыв или пересечение тарифных зон у границы {lo}.")
        if not price.is_finite() or price < 0:
            raise BillingError("Недопустимая ставка.")
        start = None if hi is None else hi + 1


def check_rate(rate):
    if not rate or not rate.is_finite() or rate <= 0:
        raise BillingError("Для услуги в USD укажите положительный курс.")


def price(service, volume, rate):
    """Совместимость с прямыми вызовами стандартного расчёта."""
    from .calculators.standard import fixed_price, tiered_price

    calculate = fixed_price if service["fixed_id"] is not None else tiered_price
    return calculate(service, volume, rate)
