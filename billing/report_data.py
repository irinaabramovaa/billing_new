"""Общие строки выгрузки и распределение НДС до копейки."""
from decimal import Decimal
import re

from .pricing import BillingError, ZERO, money


def display_lines(bill, params):
    services = {s["code"]: s for s in bill["services"]}
    net = vat = ZERO
    rows = []
    for line in bill["lines"]:
        net += line["amount"]
        cumulative_vat = money(net * params["vat_percent"] / Decimal(100))
        tax = cumulative_vat - vat
        vat = cumulative_vat
        rows.append(dict(line, service=services[line["code"]], vat=tax,
                         gross=line["amount"] + tax))
    if (net, vat, net + vat) != (bill["net"], bill["vat"], bill["total"]):
        raise BillingError("Итоги отчёта расходятся с расчётом. Выгрузка остановлена.")
    return rows


def file_stem(bill, params):
    code = re.sub(r"[^A-Za-z0-9_-]", "_", bill["client"]["code"])
    return f"{code}_{params['end']:%Y-%m-%d}"


def by_client(result, code):
    for bill in result["bills"]:
        if bill["client"]["code"] == code:
            return bill
    raise BillingError("Клиент не входит в текущий расчёт.")


# A:K — колонки старой сводной. В L:M у выгрузки HZ отсутствовали заголовки.
STAT_HEADERS = ("Дата UTC", "Отправитель", "Адрес отправителя", "Доверенный внешний адрес",
                "Получатель", "Адрес получателя", "Тип", "Код срочности", "Отправлено",
                "Списано", "Количество символов", "Багажные", "Плательщик")


def statistics(bill):
    for r in bill["traffic"]:
        if not r["included"]:
            continue
        yield (r["day"], r.get("sender"), r.get("origin"), r["gateway"], r.get("recipient"),
               r.get("destination"), r["smi"], r.get("priority"), r["paid"], r["written"],
               r["symbols"], int(r["smi"] in {"BSM", "BTM"}), bill["client"]["code"])


def mvl_messages(bill, code):
    return sum(r["paid"] for r in bill["traffic"] if r["included"] and r["service"] == code)


def _service_rows(service, title, *, sent=None):
    """Строки приложения: фактический объём и число оплачиваемых единиц различаются."""
    s = service
    if s["act_display"] == "tiers" and s["volume"] is not None and s["parts"]:
        remaining = s["volume"]
        rows = []
        for part in s["parts"]:
            units = part["qty"]
            count = part.get("source_count")
            if count is None and units is not None:
                count = min(remaining, units * s["size"])
            remaining -= count or 0
            packages = s.get("calculation", {}).get("id", "tiered") == "tiered"
            description = f'пакеты {part["label"]}' if packages and units is not None else part["label"]
            rows.append(dict(title=f"{title}, {description}", count=count, units=units,
                             rate=part["price"] * s["rate"] if part["price"] is not None else None,
                             net=part["amount"], sent=None, code=s["code"]))
        if remaining:
            raise BillingError(f"{s['code']} — не распределён объём по ступеням.")
        return rows
    prices = {p["price"] * s["rate"] for p in s["parts"] if p["price"] is not None}
    # При разных тарифах (или доплате до минимума) единой ставки нет.
    rate = next(iter(prices)) if len(prices) == 1 and all(p["price"] is not None for p in s["parts"]) else None
    units = s["units"]
    if s["volume"] is None:
        rate = s["amount"]
        if s["kind"] == "fixed" and s["act_section"] == "vvl":
            units = rate = None  # ежемесячный платёж — не пакет сообщений
    return [dict(title=title, count=s["volume"], units=units, rate=rate,
                 net=s["amount"], sent=sent, code=s["code"])]


def act_data(bill, params):
    """Группировка для акта не влияет на тарификацию или детализацию Excel."""
    groups = {k: [] for k in ("vvl", "symbols", "address", "connection", "support")}
    count = sent = 0
    for s in bill["services"]:
        kind = s["kind"]
        if kind == "fixed":
            if not s["act_section"]:
                raise BillingError(f"{s['code']} — задайте act_section для фиксированной услуги.")
            kind = s["act_section"]
        if kind in ("symbols", "address", "connection", "support"):
            messages = None
            if kind == "symbols":
                count += s["volume"]
                messages = mvl_messages(bill, s["code"])
                sent += messages
            groups[kind].extend(_service_rows(s, s["act_title"] or s["title"], sent=messages))
        else:
            title = s["act_title"] or (s["title"] if s["smi"] or kind == "vvl"
                                        else "Передача сообщений формата IATA TypeB ВВЛ")
            groups["vvl"].extend(_service_rows(s, title))
    net = vat = ZERO
    by_service = {}
    def gross(amount):
        nonlocal net, vat
        net += amount
        cumulative = money(net * params["vat_percent"] / Decimal(100))
        value = amount + cumulative - vat
        vat = cumulative
        return value

    totals = {}
    for key, rows in groups.items():
        for i, row in enumerate(rows,1):
            row.update(index=i, gross=gross(row["net"]))
            by_service.setdefault(row["code"], []).append(row)
        totals[key] = dict(net=sum((r["net"] for r in rows), ZERO),
                           gross=sum((r["gross"] for r in rows), ZERO))
    if net != bill["net"] or net + vat != bill["total"]:
        raise BillingError("Сумма приложения не совпадает с итогом расчёта.")
    return dict(vvl=groups["vvl"], totals=totals, groups=groups, services=by_service,
                symbols=count, sent=sent, vvl_gross=totals["vvl"]["gross"],
                mvl_gross=sum((totals[k]["gross"] for k in ("symbols","address","connection")), ZERO))
