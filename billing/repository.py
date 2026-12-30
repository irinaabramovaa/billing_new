from contextlib import closing, contextmanager
from pathlib import Path
from math import ceil
import re
from threading import Event, Lock, Thread

import psycopg2
from psycopg2.extras import RealDictCursor

from .pricing import BillingError
from .operations import Expired, checkpoint, current_operation, remaining_ms
from .payers import payer_aliases, resolve_payers, reconcile_details

ROOT = Path(__file__).resolve().parents[1]
# Лимит групп и строк дополнительных листов на один расчёт, не исходных сообщений.
MAX_DETAIL_ROWS = 50_000
DETAIL_LIMIT_ERROR = "Слишком много строк детализации. Сократите период или число клиентов."
MAX_PAYER_LABELS = 50_000
PAYER_LIMIT_ERROR = "Слишком много различных меток плательщиков. Сократите период или проверьте источник."
TRAFFIC = (ROOT / "sql/traffic.sql").read_text(encoding="utf-8")
SERVICES = (ROOT / "sql/services.sql").read_text(encoding="utf-8")
TRAFFIC_BATCH = (ROOT / "sql/traffic_batch.sql").read_text(encoding="utf-8")
SERVICES_BATCH = (ROOT / "sql/services_batch.sql").read_text(encoding="utf-8")
PAYER_DIAGNOSTICS = (ROOT / "sql/payer_diagnostics.sql").read_text(encoding="utf-8")


class _Cancellation:
    """Cancel only a busy connection, in a separate thread, before it closes."""

    def __init__(self, conn, op):
        self.conn, self.op = conn, op
        self.lock = Lock()
        self.done = Event()
        self.active = False
        self.thread = Thread(target=self.watch, daemon=True)

    def watch(self):
        while not self.done.wait(.05):
            if self.op.cancelled.is_set() or self.op.remaining <= 0:
                with self.lock:
                    if self.active:
                        try:
                            self.conn.cancel()
                        except psycopg2.Error:
                            # Fall back to the statement timeout. No DSN or SQL in logs.
                            pass

    @contextmanager
    def command(self):
        with self.lock:
            checkpoint()
            self.active = True
        try:
            yield
        finally:
            # Do not let a cancellation race with cleanup or connection close.
            with self.lock:
                self.active = False

    def close(self):
        self.done.set()
        self.thread.join()


class _Connection(psycopg2.extensions.connection):
    cancellation = None


class _Cursor(RealDictCursor):
    def _command(self, method, *args):
        checkpoint()
        guard = self.connection.cancellation
        if guard is None:
            return method(*args)
        try:
            with guard.command():
                # Ordinary cursor, so this control SQL does not recurse into
                # this guard or try SET on the named result cursor.
                with self.connection.cursor() as control:
                    control.execute("SET LOCAL statement_timeout = %s", (remaining_ms(),))
                checkpoint()
                result = method(*args)
                checkpoint()
                return result
        except psycopg2.Error as exc:
            if exc.pgcode == "57014":
                raise Expired from None
            checkpoint()
            raise

    def execute(self, query, vars=None):
        return self._command(super().execute, query, vars)

    def executemany(self, query, vars_list):
        return self._command(super().executemany, query, vars_list)

    def fetchmany(self, size=None):
        if self.name is not None:
            return self._command(super().fetchmany, size if size is not None else self.arraysize)
        return super().fetchmany(size if size is not None else self.arraysize)

    def fetchone(self):
        if self.name is not None:
            return self._command(super().fetchone)
        return super().fetchone()

    def fetchall(self):
        if self.name is not None:
            return self._command(super().fetchall)
        return super().fetchall()

    def __iter__(self):
        if self.name is None:
            yield from super().__iter__()
            return
        # A named-cursor iterator normally fetches in libpq without going
        # through fetchmany; route each chunk through the deadline guard.
        while chunk := self.fetchmany(self.itersize):
            yield from chunk

    def scroll(self, value, mode='relative'):
        if self.name is not None:
            return self._command(super().scroll, value, mode)
        return super().scroll(value, mode)


@contextmanager
def transaction(dsn, write=False):
    checkpoint()
    timeout = min(7, ceil(remaining_ms() / 1000))
    try:
        conn = psycopg2.connect(dsn, connect_timeout=timeout, application_name="billing_preview",
                                connection_factory=_Connection)
    except psycopg2.Error:
        checkpoint()
        raise
    with closing(conn):
        checkpoint()
        conn.set_session(isolation_level="SERIALIZABLE" if write else "REPEATABLE READ",
                         readonly=not write)
        with conn, conn.cursor(cursor_factory=_Cursor) as cur:
            op = current_operation()
            guard = _Cancellation(conn, op) if op is not None else None
            if guard is not None:
                conn.cancellation = guard
                guard.thread.start()
            try:
                cur.execute("SET LOCAL statement_timeout = %s", (remaining_ms(),))
                yield cur
                checkpoint()
            finally:
                if guard is not None:
                    guard.close()
                    conn.cancellation = None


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


def _add_service(services, s, start, end):
    code = s["code"]
    if code in services or (s["fixed_id"] is None) == (s["tiered_id"] is None):
        raise BillingError(f"{code} — нужен ровно один тариф на период. Проверьте даты.")
    first, last = max(start, s["valid_from"] or start), min(end, s["valid_to"] or end)
    if first > last or s["tariff_start"] > first or (s["tariff_end"] or last) < last:
        raise BillingError(f"{code} — тариф не покрывает все дни действия услуги.")
    s["first"], s["last"] = first, last
    s["zones"] = []
    services[code] = s


def _load_zones(cur, tiers):
    if tiers:
        cur.execute('''SELECT tiered_tariff_id, from_units, to_units, unit_price
                       FROM billing."TariffZone" WHERE tiered_tariff_id = ANY(%s)
                       ORDER BY tiered_tariff_id, from_units''', (list(tiers),))
        for zone in cur:
            tiers[zone["tiered_tariff_id"]]["zones"].append(dict(zone))


def load_services(cur, client, start, end):
    cur.execute(SERVICES, dict(client_id=client["id"], start=start, end=end))
    services = {}
    for row in cur.fetchall():
        _add_service(services, dict(row), start, end)
    if not services:
        raise BillingError("В выбранном периоде у клиента нет действующих услуг.")
    _load_zones(cur, {s["tiered_id"]: s for s in services.values() if s["tiered_id"] is not None})
    return services


def load_services_batch(cur, clients, start, end):
    """Одна выборка услуг/тарифов и, при наличии ступенчатых, одна выборка зон.

    clients — словарь выбранных клиентов в порядке расчёта. Структура каждого
    результата соответствует load_services; client_id служит только ключом группировки.
    """
    result = {code: {} for code in clients}
    if not result:
        return result
    by_id = {}
    for code, client in clients.items():
        if client["code"] != code or client["id"] in by_id:
            raise BillingError(f"{code} — неоднозначный ключ клиента при загрузке услуг.")
        by_id[client["id"]] = code
    cur.execute(SERVICES_BATCH, dict(client_ids=list(by_id), start=start, end=end))
    # Сначала разделяем строки по клиентам; проверки выполняем в порядке запроса.
    rows = {code: [] for code in clients}
    for i, row in enumerate(cur):
        if i % 1024 == 0:
            checkpoint()
        service = dict(row)
        owner = by_id.get(service.pop("client_id"))
        if owner is None:
            raise BillingError("Загрузка услуг вернула невыбранного клиента.")
        rows[owner].append(service)

    tiers = {}
    for code, services in result.items():
        checkpoint()
        try:
            for service in rows.pop(code):
                _add_service(services, service, start, end)
            if not services:
                raise BillingError("В выбранном периоде у клиента нет действующих услуг.")
            for service in services.values():
                tier_id = service["tiered_id"]
                if tier_id is not None:
                    if tier_id in tiers:
                        raise BillingError("Ступенчатый тариф соответствует нескольким услугам.")
                    tiers[tier_id] = service
        except BillingError as exc:
            raise BillingError(f"{code} — {exc}") from exc
    _load_zones(cur, tiers)
    return result


def validate_payers(cur, start, end, *, selected=(), aliases=None):
    """One period-wide preflight. All known payer codes, including inactive ones."""
    cur.execute('SELECT code, active FROM billing."Client" ORDER BY code')
    known = {row["code"]: row["active"] for row in cur}
    # One grand-total row in addition to the distinct raw-label rows. An
    # extra sentinel row is a hard rejection, before any partial reconciliation.
    cur.execute(PAYER_DIAGNOSTICS, dict(start=start, end=end, row_limit=MAX_PAYER_LABELS + 2))
    if cur.rowcount > MAX_PAYER_LABELS + 1:
        raise BillingError(PAYER_LIMIT_ERROR)
    scope = resolve_payers(cur, known, selected, aliases or {}, start, end)
    checkpoint()
    return scope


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


def load_traffic_batch(cur, codes, start, end, *, scope):
    """Единая выборка по whitelist из предварительной проверки плательщиков.

    При этом ключ группировки — именно код клиента, не нормализованная метка;
    каждая строка источника относится максимум к одному выбранному клиенту.
    """
    codes = tuple(codes)
    result = {code: [] for code in codes}
    if len(result) != len(codes) or (scope.start, scope.end) != (start, end):
        raise BillingError("Проверка плательщиков не относится к клиентам или периоду расчёта.")
    owners = {}
    for code in codes:
        if code not in scope.selected or code not in scope.labels or code not in scope.expected:
            raise BillingError(f"{code} — проверка плательщиков не относится к клиенту расчёта.")
        for label in scope.labels[code]:
            # Не передаём повторную/пустую метку в JOIN, даже при повреждении scope.
            if not isinstance(label, str) or not label.strip() or label in owners:
                raise BillingError(f"{code} — неоднозначная карта меток плательщиков.")
            owners[label] = code
    if owners:
        cur.execute(TRAFFIC_BATCH, dict(payer_labels=list(owners), payer_codes=list(owners.values()),
                                       start=start, end=end, row_limit=MAX_DETAIL_ROWS+1))
        if cur.rowcount > MAX_DETAIL_ROWS:
            raise BillingError(DETAIL_LIMIT_ERROR)
        for i, row in enumerate(cur):
            if i % 1024 == 0:
                checkpoint()
            traffic = dict(row)
            code = traffic.pop("payer_code")
            if code not in result:
                raise BillingError("Загрузка трафика вернула невыбранного плательщика.")
            result[code].append(traffic)
    for code, traffic in result.items():
        checkpoint()
        reconcile_details(code, traffic, scope)
    return result


def load_extra(cur, code, start, end, *, demo, max_rows=None):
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
    # Серверный курсор: ограничиваем даже произвольную дополнительную выборку,
    # не переписывая её SELECT/ORDER BY и не получая весь ответ в libpq.
    cap = MAX_DETAIL_ROWS if max_rows is None else min(max_rows, MAX_DETAIL_ROWS)
    rows = []
    with cur.connection.cursor(name="billing_extra", cursor_factory=_Cursor) as detail:
        detail.execute(query, dict(code=code, start=start, end=end))
        headers = None
        while True:
            checkpoint()
            chunk = detail.fetchmany(min(1024, cap - len(rows) + 1))
            if headers is None:
                headers = [field.name for field in detail.description]
                if len(set(headers)) != len(headers):
                    raise BillingError("Повторяются заголовки в запросе двойной подписи.")
            if len(rows) + len(chunk) > cap:
                raise BillingError(DETAIL_LIMIT_ERROR)
            if not chunk:
                break
            rows.extend(tuple(r[h] for h in headers) for r in chunk)
    return dict(headers=headers, rows=rows)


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
