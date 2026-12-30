from contextlib import closing, contextmanager
from pathlib import Path
import re

import psycopg2
from psycopg2.extras import RealDictCursor

from .pricing import BillingError
from .operations import checkpoint, remaining_ms
from .payers import payer_aliases, resolve_payers, reconcile_details

ROOT = Path(__file__).resolve().parents[1]
TRAFFIC = (ROOT / "sql/traffic.sql").read_text(encoding="utf-8")
SERVICES = (ROOT / "sql/services.sql").read_text(encoding="utf-8")
PAYER_DIAGNOSTICS = (ROOT / "sql/payer_diagnostics.sql").read_text(encoding="utf-8")


class _Cursor(RealDictCursor):
    def execute(self, query, vars=None):
        checkpoint()
        return super().execute(query, vars)


@contextmanager
def transaction(dsn, write=False):
    with closing(psycopg2.connect(dsn, connect_timeout=7, application_name="billing_preview")) as conn:
        conn.set_session(isolation_level="SERIALIZABLE" if write else "REPEATABLE READ",
                         readonly=not write)
        with conn, conn.cursor(cursor_factory=_Cursor) as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (remaining_ms(),))
            yield cur


def clients(cur):
    cur.execute('SELECT id, code, name FROM billing."Client" WHERE active ORDER BY code')
    return {row["code"]: dict(row) for row in cur}


def client_directory(cur):
    """Справочник для просмотра, включая отключённых клиентов и услуги без тарифа."""
    cur.execute('''SELECT c.code AS client_code, c.name AS client_name, c.active AS client_active,
                          s.code, s.name, s.active, s.valid_from, s.valid_to
                   FROM billing."Client" c
                   LEFT JOIN billing."ClientService" s ON s.client_id = c.id
                   ORDER BY c.active DESC, c.code, s.id''')
    directory = {}
    for row in cur:
        code = row["client_code"]
        if code not in directory:
            directory[code] = dict(code=code, name=row["client_name"],
                                   active=row["client_active"], services=[])
        if row["code"] is not None:
            directory[code]["services"].append({
                key: row[key] for key in ("code", "name", "active", "valid_from", "valid_to")
            })
    return list(directory.values())


def load_services(cur, client, start, end):
    cur.execute(SERVICES, dict(client_id=client["id"], start=start, end=end))
    services = {}
    for row in cur.fetchall():
        s = dict(row)
        code = s["code"]
        if code in services or (s["fixed_id"] is None) == (s["tiered_id"] is None):
            raise BillingError(f"{code} — нужен ровно один тариф на период. Проверьте даты.")
        first, last = max(start, s["valid_from"] or start), min(end, s["valid_to"] or end)
        if first > last or s["tariff_start"] > first or (s["tariff_end"] or last) < last:
            raise BillingError(f"{code} — тариф не покрывает все дни действия услуги.")
        s["first"], s["last"] = first, last
        s["zones"] = []
        services[code] = s
    if not services:
        raise BillingError("В выбранном периоде у клиента нет действующих услуг.")
    tiers = {s["tiered_id"]: s for s in services.values() if s["tiered_id"] is not None}
    if tiers:
        cur.execute('''SELECT tiered_tariff_id, from_units, to_units, unit_price
                       FROM billing."TariffZone" WHERE tiered_tariff_id = ANY(%s)
                       ORDER BY tiered_tariff_id, from_units''', (list(tiers),))
        for zone in cur:
            tiers[zone["tiered_tariff_id"]]["zones"].append(dict(zone))
    return services


def validate_payers(cur, start, end, *, selected=(), aliases=None):
    """One period-wide preflight. All known payer codes, including inactive ones."""
    cur.execute('SELECT code, active FROM billing."Client" ORDER BY code')
    known = {row["code"]: row["active"] for row in cur}
    cur.execute(PAYER_DIAGNOSTICS, dict(start=start, end=end))
    return resolve_payers(cur, known, selected, aliases or {}, start, end)


def load_traffic(cur, code, start, end, *, scope=None):
    if scope is None:
        scope = validate_payers(cur, start, end, selected=(code,))
    if (scope.start, scope.end) != (start, end) or code not in scope.selected:
        raise BillingError("Проверка плательщиков не относится к клиенту или периоду расчёта.")
    labels = scope.labels[code]
    if labels:
        cur.execute(TRAFFIC, dict(payer_labels=list(labels), start=start, end=end))
        traffic = [dict(row) for row in cur]
    else:
        traffic = []
    reconcile_details(code, traffic, scope)
    return traffic


def load_extra(cur, code, start, end, *, demo):
    """Отдельная выборка только для детализации. Не входит в тарификацию."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", code):
        raise BillingError("Недопустимый код для клиентского SQL.")
    folder = ROOT / "templates" / ("demo" if demo else "clients") / code
    sql = folder / "double_signature.sql"
    if not sql.is_file():
        raise BillingError("Отсутствует отдельный запрос double_signature.sql.")
    query = sql.read_text(encoding="utf-8-sig")
    if not all(token in query for token in ("%(code)s","%(start)s","%(end)s")):
        raise BillingError("Для двойной подписи задайте код клиента и обе границы периода.")
    cur.execute(query, dict(code=code,start=start,end=end))
    headers = [field.name for field in cur.description]
    if len(set(headers)) != len(headers):
        raise BillingError("Повторяются заголовки в запросе двойной подписи.")
    return dict(headers=headers, rows=[tuple(r[h] for h in headers) for r in cur])


def save(cur, request, bills):
    ids = [s["service_id"] for b in bills for s in b["services"]]
    cur.execute('''SELECT r.id FROM billing."BillingRun" r
                   JOIN billing."BillingResult" b ON b.billing_run_id = r.id
                   WHERE r.period_start <= %s AND r.period_end >= %s
                     AND b.client_service_id = ANY(%s) AND r.status = 'DRAFT'
                   LIMIT 1''', (request.end, request.start, ids))
    previous = cur.fetchone()
    if previous:
        raise BillingError(f"За этот период уже сохранён черновик № {previous['id']}.")
    cur.execute('''INSERT INTO billing."BillingRun"
                   (period_start,period_end,usd_rate,vat_percent,created_at,status)
                   VALUES (%s,%s,%s,%s,localtimestamp,'DRAFT') RETURNING id''',
                (request.start, request.end, request.usd_rate, request.vat_percent))
    run_id = cur.fetchone()["id"]
    cur.executemany('''INSERT INTO billing."BillingResult"
                       (billing_run_id, client_service_id, source_count, amount)
                       VALUES (%s,%s,%s,%s)''',
                    [(run_id, s["service_id"], s["volume"], s["amount"])
                     for b in bills for s in b["services"]])
    return run_id
