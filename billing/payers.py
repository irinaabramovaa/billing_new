"""Deterministic payer resolution and reconciliation (no free-text search)."""
from dataclasses import dataclass
from datetime import date
import re

from .pricing import BillingError

OTHER = "Другой трафик"
CANONICAL = re.compile(r"\(([A-Za-z0-9_-]{1,10})\)$")
METRICS = ("rows", "paid", "written", "symbols", "eligible_rows",
           "eligible_paid", "eligible_written", "eligible_symbols",
           "null_paid", "null_written", "null_symbols")
STATUS_LABEL = {"missing_payer": "пустой/NULL плательщик", "unknown_code": "неизвестный код",
                "ambiguous": "конфликтующие соответствия", "unmatched": "нет точного соответствия"}
ERRORS = tuple(STATUS_LABEL)
STATUSES = ("selected", "nonselected", "inactive", "other_traffic", *ERRORS)


def zero():
    return dict.fromkeys(METRICS, 0)


def metric_values(row):
    return {key: int(row[key]) for key in METRICS}


def add(target, values):
    for key in METRICS:
        target[key] += values[key]


def payer_aliases(profiles):
    """Explicit full-label aliases only; no implicit Client.name alias."""
    aliases = {}
    for code, profile in profiles.items():
        for alias in getattr(profile, "payer_aliases", ()):
            alias = alias.strip()
            if not alias or alias == OTHER or alias in aliases:
                raise BillingError(f"{code} — пустой, зарезервированный или повторный payer_aliases.")
            aliases[alias] = code
    return aliases


def candidates(label, known, aliases):
    """A terminal canonical (CODE) is explicit, never a guessed substring."""
    match = CANONICAL.search(label)
    return {code for code in (label if label in known else None,
                              match.group(1) if match else None,
                              aliases.get(label)) if code is not None}


def check_aliases(known, aliases):
    for label, code in aliases.items():
        if (not label or label != label.strip() or label == OTHER or code not in known
                or candidates(label, known, aliases) != {code}):
            raise BillingError(f"{code} — недопустимый payer_aliases: неизвестный код плательщика, "
                               "зарезервированная метка или конфликт с кодом/каноническим суффиксом.")


def classify(raw, known, aliases, selected):
    label = raw.strip() if raw is not None else ""
    if not label:
        return "missing_payer", None
    if label == OTHER:
        return "other_traffic", None
    codes = candidates(label, known, aliases)
    if len(codes) > 1:
        return "ambiguous", None
    if not codes:
        return "unmatched", None
    code = next(iter(codes))
    if code not in known:
        return "unknown_code", None
    if not known[code]:
        return "inactive", code
    return ("selected" if code in selected else "nonselected"), code


@dataclass(frozen=True)
class PayerScope:
    start: date
    end: date
    selected: frozenset[str]
    labels: dict[str, tuple[str, ...]]  # internal only; never included in public diagnostics
    expected: dict[str, dict[str, int]]
    diagnostics: dict


def _check_distribution(source, statuses):
    """Сверяем итоги и выводим только агрегаты, без исходных меток."""
    reconciled = zero()
    for values in statuses.values():
        add(reconciled, values)
    if source is None or reconciled != source:
        raise BillingError("Проверка плательщиков: итог распределения не совпадает с источником.")

    bad = []
    for status in ERRORS:
        values = statuses[status]
        if values["rows"]:
            bad.append(
                f"{STATUS_LABEL[status]}: строк {values['rows']}, отправлено {values['paid']}, "
                f"списано {values['written']}, символов {values['symbols']}, "
                f"NULL счётчики {values['null_paid']}/{values['null_written']}/{values['null_symbols']}"
            )
    if bad:
        raise BillingError("Проверка плательщиков остановила расчёт: " + "; ".join(bad) +
                           ". Исправьте payer_resolved или задайте проверенный точный payer_aliases.")


def resolve_payers(rows, known, selected, aliases, start, end):
    """Consume raw label aggregates + independent grand total from SQL.

    Return a per-selected-client exact-label whitelist and public aggregate ledger.
    Called in the same REPEATABLE READ transaction as the detailed traffic query.
    """
    check_aliases(known, aliases)
    selected = frozenset(selected)
    statuses = {status: zero() for status in STATUSES}
    expected = {code: zero() for code in selected}
    labels = {code: [] for code in selected}
    source = None
    for row in rows:
        values = metric_values(row)
        if row["grand_total"]:
            if source is not None:
                raise BillingError("Проверка плательщиков: повторный итог источника.")
            source = values
            continue
        status, code = classify(row["payer_label"], known, aliases, selected)
        add(statuses[status], values)
        if status == "selected":
            add(expected[code], values)
            labels[code].append(row["payer_label"])

    _check_distribution(source, statuses)
    return PayerScope(start, end, selected,
                      {code: tuple(values) for code, values in labels.items()}, expected,
                      dict(source=source, statuses=statuses, selected_by_code=expected,
                           reconciled=True))


def reconcile_details(code, traffic, scope):
    expected = scope.expected[code]
    actual = dict(rows=sum(row["source_rows"] for row in traffic),
                  paid=sum(row["paid"] for row in traffic),
                  written=sum(row["written"] for row in traffic),
                  symbols=sum(row["symbols"] for row in traffic))
    if any(actual[key] != expected[f"eligible_{key}"] for key in actual):
        raise BillingError(f"{code} — детализированный трафик не совпадает с итогом проверки плательщиков.")
