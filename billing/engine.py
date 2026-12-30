"""Расчёт начислений и итогов за выбранный период."""
from decimal import Decimal
from types import MappingProxyType

from pydantic import ValidationError

from . import repository as db
from .calculators.base import Context, Result
from .calculators.registry import resolve
from .operations import checkpoint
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
        raise BillingError(f"Методика {module.id} вернула некорректную детализацию начислений.") from exc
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


def calculate(client, services, profile, traffic, req):
    volumes = route(services, profile, traffic)
    reconciliation = reconcile_routing(traffic, volumes)
    charges = list(_charges(services, profile, volumes, traffic, req))
    lines = [line for charge in charges for line in _display_lines(charge)]
    net = sum((charge["amount"] for charge in charges), ZERO)
    if net != sum(line["amount"] for line in lines):
        raise BillingError("Расхождение итогов акта и начислений.")
    vat = money(net * req.vat_percent / Decimal(100))
    return dict(client=client, contract=profile.contract, act_format=profile.act_format,
                lines=lines, services=charges, traffic=traffic,
                excluded=reconciliation["excluded"]["groups"], routing_reconciliation=reconciliation,
                net=net, vat=vat, total=net + vat)


def run(dsn, profiles, req, *, persist=False, demo=False):
    bills = []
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
        run_id = db.save(cur, req, bills) if persist else None
    return dict(run_id=run_id, request=req.model_dump(), bills=bills, payer_diagnostics=scope.diagnostics,
                **{k: sum(b[k] for b in bills) for k in ("net", "vat", "total")})
