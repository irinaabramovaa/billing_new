"""Договорная плата за период и последовательное применение тарифных ступеней."""
from ..pricing import BillingError, ZERO, check_rate, check_zones, money
from .base import Calculator, Context, Parameters, Result


def fixed_price(service, volume, rate):
    check_rate(rate)
    amount = service["amount"]
    if not amount.is_finite() or amount < 0 or volume is not None:
        raise BillingError("Проверьте фиксированный тариф и тип услуги.")
    net = money(amount * rate)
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
    units, parts, amount = fixed_price(ctx.service, ctx.volume, ctx.rate)
    return Result(units=units, parts=parts, amount=amount,
                  explanation="Один платёж за расчётный период, независимо от объёма трафика.")


def tiered(ctx: Context, params: Parameters) -> Result:
    units, parts, amount = tiered_price(ctx.service, ctx.volume, ctx.rate)
    source = "симв." if ctx.kind == "symbols" else "сообщ."
    size = ctx.service["unit_size"]
    counts = f"{ctx.volume:,} {source} / {size:,} с округлением вверх = {units:,}".replace(",", " ")
    explanation = f"{counts} {ctx.unit}"
    return Result(units=units, parts=parts, amount=amount, explanation=explanation)


FIXED = Calculator("fixed", "Фиксированная плата", "1.0",
                   frozenset({"fixed", "address", "connection"}), fixed)
TIERED = Calculator("tiered", "По тарифным ступеням", "1.0",
                    frozenset({"messages", "symbols"}), tiered)
