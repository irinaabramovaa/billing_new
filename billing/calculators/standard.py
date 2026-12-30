"""Договорная плата за период и последовательное применение тарифных ступеней."""
from decimal import localcontext

from ..pricing import BillingError, ZERO, check_rate, check_zones, money
from ..proration import fixed_days
from .base import Calculator, Context, Parameters, Result


def fixed_price(service, volume, rate, *, days=None):
    check_rate(rate)
    amount = service["amount"]
    if not amount.is_finite() or amount < 0 or volume is not None:
        raise BillingError("Проверьте фиксированный тариф и тип услуги.")
    if days is None:
        # Совместимость с прямым pricing.price без календарных границ.
        net = money(amount * rate)
    else:
        active_days, month_days = days
        if (type(active_days) is not int or type(month_days) is not int or
                not 28 <= month_days <= 31 or not 0 <= active_days <= month_days):
            raise BillingError("Некорректное число дней для пропорциональной платы.")
        # Произведение исходных Decimal считаем с запасом точности; деление
        # на 28–31 может быть периодическим, но не округляем долю до копеек
        # и не округляем отдельно месячную сумму в рублях. Единственное
        # денежное округление — ROUND_HALF_UP в money()
        # после умножения на дни и деления на длительность месяца.
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, 50, len(amount.as_tuple().digits) + len(rate.as_tuple().digits) + 16)
            net = money(amount * rate * active_days / month_days)
    return 1, [dict(label="Фиксированная плата", qty=1, price=amount, amount=net)], net


def tiered_price(service, volume, rate):
    check_rate(rate)
    parts = []
    size, zones = service["unit_size"], service["zones"]
    if not size or size < 1 or volume is None or volume < 0:
        raise BillingError("Проверьте размер единицы тарификации и объём.")
    check_zones(zones)
    units = (volume + size - 1) // size
    minimum = service["minimum_amount"] or ZERO
    if not minimum.is_finite() or minimum < 0:
        raise BillingError("Отрицательный или некорректный минимальный платёж.")
    for zone in zones:
        lo, hi = zone["from_units"], zone["to_units"]
        if lo > units:
            break
        qty = min(units, hi if hi is not None else units) - lo + 1
        label = f"{lo}–{hi}" if hi is not None else f"от {lo}"
        cost = zone["unit_price"]
        parts.append(dict(label=label, qty=qty, price=cost, amount=money(qty * cost * rate)))
    if sum(p["qty"] for p in parts) != units:
        raise BillingError(f"Тариф не покрывает объём в {units} ед.")
    raw = sum((p["amount"] for p in parts), ZERO)
    extra = money(minimum * rate) - raw
    if extra > 0:
        parts.append(dict(label="Доплата до минимума", qty=None, price=None, amount=extra))
    return units, parts, money(max(raw, minimum * rate))


def fixed(ctx: Context, params: Parameters) -> Result:
    days = fixed_days(ctx.service["first"], ctx.service["last"], ctx.start, ctx.end)
    units, parts, amount = fixed_price(ctx.service, ctx.volume, ctx.rate, days=days)
    return Result(units=units, parts=parts, amount=amount,
                  explanation=f"Фиксированная месячная плата × курс × долю дней. "
                              f"Дни действия: {days[0]}/{days[1]} (включительно), "
                              "независимо от объёма трафика.")


def tiered(ctx: Context, params: Parameters) -> Result:
    units, parts, amount = tiered_price(ctx.service, ctx.volume, ctx.rate)
    source = "симв." if ctx.kind == "symbols" else "сообщ."
    size = ctx.service["unit_size"]
    counts = f"{ctx.volume:,} {source} / {size:,} с округлением вверх = {units:,}".replace(",", " ")
    explanation = f"{counts} {ctx.unit}"
    return Result(units=units, parts=parts, amount=amount, explanation=explanation)


FIXED = Calculator("fixed", "Фиксированная плата", "1.1",
                   frozenset({"fixed", "address", "connection"}), fixed)
TIERED = Calculator("tiered", "По тарифным ступеням", "1.0",
                    frozenset({"messages", "symbols"}), tiered)
