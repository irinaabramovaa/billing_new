"""Расчёт начислений и итогов за выбранный период."""
from datetime import date
from decimal import Decimal, DecimalException
from types import MappingProxyType

from pydantic import ValidationError

from . import repository as db
from .cbr import cbr_today, usd_on
from .calculators.base import Context, MAX_MONEY, Result
from .calculators.registry import resolve
from .operations import Expired, checkpoint
from .models import Request
from .pricing import BillingError, ProfileError, ONE, ZERO, check_rate, money
from .routing import reconcile_routing, route


def _charge(code, service, rule, volume, req, module, params, rows):
    rate = req.usd_rate if rule.currency == "USD" else ONE
    unit = rule.unit if volume is not None else "усл."
    check_rate(rate)
    tariff = dict(service, zones=tuple(MappingProxyType(z) for z in service["zones"]))
    ctx = Context(code=code, kind=rule.kind, service=MappingProxyType(tariff),
                  volume=volume, unit=unit, rate=rate, currency=rule.currency,
                  start=req.start, end=req.end, traffic=tuple(rows))
    try:
        result = Result.model_validate(module.calculate(ctx, params))
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if any(error["type"] == "less_than_equal" and error["loc"][-1:] == ("amount",)
               for error in errors):
            raise BillingError(f"Методика {module.id} вернула начисление выше допустимой денежной суммы.") from None
        raise BillingError(f"Методика {module.id} вернула некорректную детализацию начислений.") from None
    except DecimalException:
        raise BillingError(f"Методика {module.id} не смогла рассчитать денежную сумму.") from None
    parts = [part.as_line() for part in result.parts]
    if any(part.source_count is not None for part in result.parts):
        if volume is None or sum(part.source_count or 0 for part in result.parts) != volume:
            raise BillingError("Исходный объём не совпадает с детализацией методики.")
        if any(part.qty is not None and part.source_count is None for part in result.parts):
            raise BillingError("Не для всех ступеней указан исходный объём.")

    title = rule.title or service["name"]
    if rule.gateway:
        title += f" · {rule.gateway}"
    tariff_id = service["tiered_id"] if service["tiered_id"] is not None else service["fixed_id"]
    return dict(
        service_id=service["id"], code=code, title=title, kind=rule.kind,
        first=service["first"], last=service["last"], volume=volume, tariff_id=tariff_id,
        size=service["unit_size"], units=result.units, unit=unit,
        parts=parts, amount=result.amount, rate=rate, currency=rule.currency,
        calculation=dict(id=module.id, title=module.title, version=module.version,
                         explanation=result.explanation),
        minimum=service["minimum_amount"], gateway=rule.gateway, group=rule.group,
        zones=service["zones"], smi=rule.smi, display=rule.display,
        act_display=rule.act_display or rule.display, act_title=rule.act_title, act_section=rule.act_section,
    )


def _charges(services, profile, volumes, traffic, req):
    methods = {code: resolve(profile, profile.rules[code]) for code in services}
    # Подробные строки получают только запросившие их модули, строго по своей услуге.
    rows = {code: [] for code, (module, _) in methods.items() if module.needs_traffic}
    if rows:
        for row in traffic:
            if row["included"] and row["service"] in rows:
                rows[row["service"]].append(MappingProxyType(row))
    for code, service in services.items():
        module, params = methods[code]
        try:
            yield _charge(code, service, profile.rules[code], volumes[code], req,
                          module, params, rows.get(code, ()))
        except BillingError as exc:
            raise BillingError(f"{code} — {exc}") from exc


def _display_lines(charge):
    code, title, unit = charge["code"], charge["title"], charge["unit"]
    if charge["display"] == "tiers" and charge["volume"] is not None and charge["parts"]:
        for part in charge["parts"]:
            yield dict(code=code, title=f"{title} · {part['label']}", qty=part["qty"],
                       unit=unit if part["qty"] is not None else "", amount=part["amount"])
    else:
        yield dict(code=code, title=title, qty=charge["units"], unit=unit, amount=charge["amount"])


def _check_total(amount, *, bounded=True):
    """Итоги клиента представимы в numeric(15,2), общий итог не строка БД."""
    if not amount.is_finite() or amount < ZERO or (bounded and amount > MAX_MONEY) or amount != money(amount):
        raise BillingError("Итог начислений выходит за допустимые денежные пределы.")
    return amount


def calculate(client, services, profile, traffic, req):
    volumes = route(services, profile, traffic)
    reconciliation = reconcile_routing(traffic, volumes)
    charges = list(_charges(services, profile, volumes, traffic, req))
    lines = [line for charge in charges for line in _display_lines(charge)]
    net = _check_total(sum((charge["amount"] for charge in charges), ZERO))
    if net != sum(line["amount"] for line in lines):
        raise BillingError("Расхождение итогов акта и начислений.")
    vat = _check_total(money(net * req.vat_percent / Decimal(100)))
    total = _check_total(net + vat)
    return dict(client=client, contract=profile.contract, act_format=profile.act_format,
                lines=lines, services=charges, traffic=traffic,
                excluded=reconciliation["excluded"]["groups"], routing_reconciliation=reconciliation,
                net=net, vat=vat, total=total)


def _official_rate(req, profiles, services_by_client):
    """Автоматический расчёт: один курс на конечную дату периода."""
    needs_usd = any(
        code in profiles[client].rules and profiles[client].rules[code].currency == "USD"
        for client, services in services_by_client.items() for code in services
    )
    if not needs_usd:
        # Не записываем переданный, но не использованный курс в рабочий снимок.
        return req.model_copy(update={"usd_rate": None}), None

    if req.end > cbr_today():
        raise BillingError("Дата официального курса USD ещё не наступила.")
    checkpoint()
    try:
        quote = usd_on(req.end)
    except Expired:
        raise
    except Exception:
        raise BillingError("Не удалось получить официальный курс USD на последний день периода. Повторите запрос.") from None
    checkpoint()
    try:
        requested, published = quote["requested"], quote["published"]
        if type(requested) is not date or type(published) is not date or requested != req.end or published > requested:
            raise ValueError("Некорректная дата котировки")
        raw_rate = quote["rate"]
        if type(raw_rate) not in (str, Decimal, int):
            raise ValueError("Некорректный формат курса")
        rate = Decimal(raw_rate)
        if not rate.is_finite() or rate <= 0:
            raise ValueError("Некорректный курс USD")
        # Применяем те же ограничения точности и размера, что и у Request.
        updated = Request.model_validate(dict(req.model_dump(), usd_rate=rate))
    except (KeyError, TypeError, ValueError, DecimalException, ValidationError):
        raise BillingError("ЦБ вернул некорректный курс USD на последний день периода. Повторите запрос.") from None

    if req.usd_rate is not None and req.usd_rate != updated.usd_rate:
        raise BillingError("Переданный курс USD не совпадает с официальным курсом ЦБ на последний день периода. Повторите расчёт.")

    rate_text = format(updated.usd_rate, "f")
    if "." in rate_text:
        rate_text = rate_text.rstrip("0").rstrip(".")
    return updated, dict(source="cbr", rate=rate_text, requested=requested, published=published)


def run(dsn, profiles, req, *, persist=False, demo=False):
    bills = []
    rate_info = None
    official = not demo or req.usd_rate is None
    if any(code not in profiles for code in req.clients):
        raise ProfileError("Для выбранного клиента нет профиля расчёта.")
    with db.transaction(dsn, write=persist) as cur:
        catalog = db.clients(cur)
        if any(code not in catalog for code in req.clients):
            raise BillingError("Выбранный клиент неактивен или отсутствует в базе.")
        scope = db.validate_payers(cur, req.start, req.end, selected=req.clients,
                                   aliases=db.payer_aliases(profiles))
        selected = {code: catalog[code] for code in req.clients}
        checkpoint()
        services_by_client = db.load_services_batch(cur, selected, req.start, req.end)
        if official:
            req, rate_info = _official_rate(req, profiles, services_by_client)
        checkpoint()
        traffic_by_client = db.load_traffic_batch(cur, req.clients, req.start, req.end, scope=scope)
        remaining_rows = db.MAX_DETAIL_ROWS - sum(len(rows) for rows in traffic_by_client.values())
        if remaining_rows < 0:
            raise BillingError(db.DETAIL_LIMIT_ERROR)
        for code in req.clients:
            checkpoint()
            try:
                client, profile = selected[code], profiles[code]
                services, traffic = services_by_client[code], traffic_by_client[code]
                bill = calculate(client, services, profile, traffic, req)
                if profile.double_signature:
                    bill["extra"] = db.load_extra(cur, code, req.start, req.end, demo=demo,
                                                   max_rows=remaining_rows)
                    remaining_rows -= len(bill["extra"]["rows"])
                bills.append(bill)
            except BillingError as exc:
                raise BillingError(f"{code} — {exc}") from exc
        if persist and any(b["excluded"] for b in bills):
            raise BillingError("Нельзя сохранить расчёт с исключёнными группами трафика без согласования. Доступен предварительный просмотр.")
        # Общая сумма нескольких клиентов может превышать предел одного
        # начисления; проверяем корректность Decimal до сохранения черновика.
        totals = {key: _check_total(sum((bill[key] for bill in bills), ZERO), bounded=False)
                  for key in ("net", "vat", "total")}
        run_id = db.save(cur, req, bills) if persist else None
    result = dict(run_id=run_id, request=req.model_dump(), bills=bills, payer_diagnostics=scope.diagnostics,
                  **totals)
    if official:
        result["usd_rate_info"] = rate_info
    return result
