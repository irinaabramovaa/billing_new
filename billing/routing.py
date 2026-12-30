"""Назначение трафика по профилю и сверка объёмов до начислений."""
from dataclasses import dataclass

from .pricing import BillingError

_MEASUREMENTS = {"messages": "MESSAGE", "symbols": "CHARACTER"}


@dataclass(frozen=True)
class _Routes:
    by_smi: dict[str, str]
    compact_smi: frozenset[str]
    by_gateway: dict[str, str]
    default: str | None

    def destination(self, row):
        if row["has_symbols"]:
            code = self.by_gateway.get(row["gateway"])
            if not code:
                raise BillingError(f"Не настроена услуга МВЛ для адреса {row['gateway'] or 'без адреса'} (unassigned).")
            return code, "symbols"

        # SQL trim убирает обычные пробелы по краям. Остальные пробельные
        # символы и неоднозначное разбиение кода нельзя молча отнести к ВВЛ.
        smi = row["smi"]
        specific = self.by_smi.get(smi)
        ambiguous_split = specific is None and smi.replace(" ", "") in self.compact_smi
        if smi != smi.strip() or any(v.isspace() and v != " " for v in smi) or ambiguous_split:
            raise BillingError(
                f"{row['day']} — код SMI содержит недопустимые или неоднозначные пробельные символы. "
                "Проверьте код в исходной статистике."
            )
        code = specific or self.default
        if not code:
            raise BillingError(f"Не назначена услуга для типа {smi} (unassigned).")
        return code, "written"


def _profile_routes(profile):
    """Учитываем и неактивные правила, чтобы их трафик не попал в общий ВВЛ."""
    specific, symbols, defaults = {}, {}, []
    for code, rule in profile.rules.items():
        if rule.kind == "messages":
            if not rule.smi:
                defaults.append(code)
            for smi in rule.smi:
                if smi in specific:
                    raise BillingError(f"{smi} входит в несколько услуг.")
                specific[smi] = code
        elif rule.kind == "symbols":
            if rule.gateway in symbols:
                raise BillingError(f"Две услуги символов для адреса {rule.gateway}.")
            symbols[rule.gateway] = code
    if len(defaults) > 1:
        raise BillingError("Несколько услуг претендуют на оставшиеся сообщения.")
    return _Routes(specific, frozenset(smi.replace(" ", "") for smi in specific),
                   symbols, defaults[0] if defaults else None)


def _check_tariff(code, service, rule):
    is_fixed = rule.kind in {"fixed", "connection", "address"}
    if is_fixed != (service["fixed_id"] is not None):
        raise BillingError(f"{code} — вид услуги не соответствует тарифу.")
    if is_fixed:
        return

    expected = _MEASUREMENTS[rule.kind]
    measurement = service.get("measurement_type")
    if measurement != expected:
        raise BillingError(f"{code} — единица измерения тарифа {measurement!r}, ожидается {expected}.")
    size = service.get("unit_size")
    if type(size) is not int or size <= 0:
        raise BillingError(f"{code} — размер тарифной единицы должен быть положительным целым числом.")
    if rule.kind == "symbols" and size != 1_000_000:
        raise BillingError(f"{code} — для МВЛ нужен тариф за 1 млн символов.")


def _initial_volumes(services, profile, routes):
    """Проверяем действующие тарифы и комплект услуг каждого адреса МВЛ."""
    groups = {}
    fixed = set()
    volumes = {}
    for code, service in services.items():
        rule = profile.rules.get(code)
        if not rule:
            raise BillingError(f"{code} — нет настройки действующей услуги.")
        _check_tariff(code, service, rule)
        volumes[code] = None if service["fixed_id"] is not None else 0
        if rule.kind in {"address", "symbols"}:
            previous = groups.setdefault(rule.gateway, rule.group)
            if previous != rule.group:
                raise BillingError(f"У адреса {rule.gateway} две группы подключения.")
        if rule.kind in {"address", "connection"}:
            key = (rule.kind, rule.gateway if rule.kind == "address" else rule.group)
            if key in fixed:
                raise BillingError(f"Повторная плата за адрес или подключение {key[1]}.")
            fixed.add(key)
    for gateway, group in groups.items():
        if ("connection", group) not in fixed:
            raise BillingError(f"Нет общего подключения {group} для адреса {gateway}.")
        if routes.by_gateway.get(gateway) not in services or ("address", gateway) not in fixed:
            raise BillingError(f"Для {gateway} нужны тарифы на аренду и символы.")
    return volumes


def _route_reason(day, service):
    if day < service["first"]:
        return "before_service_start"
    if day > service["last"]:
        return "after_service_end"
    return "included"


def route(services, profile, traffic):
    """Дополняет каждую группу трафика маршрутом и возвращает объёмы начислений."""
    routes = _profile_routes(profile)
    volumes = _initial_volumes(services, profile, routes)
    for row in traffic:
        if row["has_negative"]:
            raise BillingError(f"{row['day']} — есть отрицательный объём. Проверьте корректировки.")
        code, basis = routes.destination(row)
        if code not in services:
            raise BillingError(
                f"{code} — предусмотрена профилем, но нет действующей услуги или тарифа за период: "
                f"{row['day']}, SMI {row['smi']} (unassigned). Перенос в другую услугу запрещён."
            )
        reason = _route_reason(row["day"], services[code])
        included = reason == "included"
        row.update(service=code, route_reason=reason, route_status="included" if included else "excluded",
                   included=included, billing_basis=basis)
        if included:
            volumes[code] += row[basis]
    return volumes


def reconcile_routing(traffic, volumes):
    """Сверка групп, исходных метрик и фактического объёма каждой услуги."""
    def counters():
        return dict(groups=0, paid=0, written=0, symbols=0)

    report = {key: counters() for key in ("source", "included", "excluded", "unassigned")}
    reasons = {key: counters() for key in ("before_service_start", "after_service_end")}
    by_service = {code: 0 for code, volume in volumes.items() if volume is not None}
    for row in traffic:
        status = row["route_status"]
        metrics = {"groups": 1, **{key: row[key] for key in ("paid", "written", "symbols")}}
        for key, value in metrics.items():
            report["source"][key] += value
            report[status][key] += value
            if status == "excluded":
                reasons[row["route_reason"]][key] += value
        if status == "included":
            by_service[row["service"]] += row[row["billing_basis"]]

    totals_match = all(
        value == report["included"][key] + report["excluded"][key]
        for key, value in report["source"].items()
    )
    volumes_match = all(value == volumes[code] for code, value in by_service.items())
    if report["unassigned"]["groups"] or not totals_match or not volumes_match:
        raise BillingError("Не пройдена сверка маршрутизации трафика.")
    return dict(report, excluded_reasons=reasons)
