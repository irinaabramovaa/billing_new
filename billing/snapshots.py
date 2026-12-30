"""Снимок расчёта для экспорта. Браузер не передаёт цены, суммы или трафик."""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from secrets import token_urlsafe
from sys import getsizeof
from threading import Lock
from time import monotonic
from types import MappingProxyType
from typing import Mapping
from uuid import UUID
from zoneinfo import ZoneInfo

from .operations import checkpoint
from .pricing import BillingError


MAX_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
ACT_CACHE_BYTES = 8 * 1024 * 1024
_TOO_LARGE = "Расчёт превышает лимит памяти снимка. Сократите период или число клиентов."
_NO_SPACE = "Недостаточно памяти для снимка расчёта. Дождитесь окончания выгрузок или сократите выборку."
_NOT_AVAILABLE = "Расчёт больше не доступен для выгрузки. Нажмите «Рассчитать» ещё раз."
_UNSUPPORTED = "Результат расчёта содержит неподдерживаемые данные; сохранение снимка остановлено."


class _Freezer:
    """Одна копия контейнеров и консервативная оценка их удерживаемых байтов.

    Одинаковые объекты считаются один раз внутри снимка. Размер dict включает
    таблицу ссылок и read-only proxy; списки превращаются в tuple. Для больших
    контейнеров проверяем размер до копирования и далее при обходе элементов.
    Это бюджет результата, не RSS процесса и не память временных стадий расчёта.
    """

    _LEAF = {type(None), bool, int, float, str, bytes, Decimal, date, datetime,
             time, timedelta, UUID, timezone, ZoneInfo}

    def __init__(self, limit):
        self.limit = limit
        self.size = 0
        self.memo = {}
        self.pending = set()
        self.visits = 0

    def _add(self, size):
        self.size += size
        if self.size > self.limit:
            raise BillingError(_TOO_LARGE)

    def freeze(self, value):
        self.visits += 1
        if self.visits % 1024 == 0:
            checkpoint()
        key = id(value)
        if key in self.memo:
            return self.memo[key]
        if key in self.pending:
            raise BillingError(_UNSUPPORTED)
        cls = type(value)
        self.pending.add(key)
        try:
            if cls in self._LEAF:
                self._add(getsizeof(value))
                if cls in (datetime, time) and value.tzinfo is not None:
                    # psycopg2 возвращает штатный неизменяемый timezone. Не
                    # сохраняем ссылку на произвольный пользовательский tzinfo.
                    if type(value.tzinfo) not in (timezone, ZoneInfo):
                        raise BillingError(_UNSUPPORTED)
                    self.freeze(value.tzinfo)
                frozen = value
            elif cls in (dict, MappingProxyType):
                # У proxy getsizeof не включает словарь; считаем хотя бы
                # указатели до копирования и затем реальный backing dict.
                estimate = getsizeof(value) if cls is dict else len(value) * 16
                self._add(estimate + getsizeof(MappingProxyType({})))
                data = {self.freeze(k): self.freeze(v) for k, v in value.items()}
                self._add(max(0, getsizeof(data) - estimate))
                frozen = MappingProxyType(data)
            elif cls in (list, tuple):
                estimate = getsizeof(value)
                self._add(estimate)
                frozen = tuple(self.freeze(item) for item in value)
                self._add(max(0, getsizeof(frozen) - estimate))
            elif cls in (set, frozenset):
                estimate = getsizeof(value)
                self._add(estimate)
                frozen = frozenset(self.freeze(item) for item in value)
                self._add(max(0, getsizeof(frozen) - estimate))
            elif cls in (bytearray, memoryview):
                # Буфер может быть изменён после снимка или удерживать память
                # исходного объекта; сохраняем только неизменяемые байты.
                self._add(getsizeof(b"") + (value.nbytes if cls is memoryview else len(value)))
                frozen = bytes(value)
            else:
                raise BillingError(_UNSUPPORTED)
            self.memo[key] = frozen
            return frozen
        finally:
            self.pending.remove(key)


class ActCache:
    """Готовые акты одного расчёта. Вытесняем давно не использованные файлы."""

    def __init__(self, max_bytes=ACT_CACHE_BYTES):
        self.max_bytes = max_bytes
        self._size = 0
        self._files = OrderedDict()
        self._locks = {}
        self._lock = Lock()

    def _discard(self, key):
        entry = self._files.pop(key, None)
        if entry is not None:
            self._size -= len(entry[1])

    def get_or_build(self, key, read_template, build):
        # Одиночная выгрузка и ZIP могут запросить один и тот же акт одновременно.
        with self._lock:
            if key not in self._locks:
                self._locks[key] = Lock()
            client_lock = self._locks[key]
        # При параллельной выгрузке другой запрос может долго строить акт.
        # Проверяем отмену во время ожидания и до чтения/генерации/публикации.
        while not client_lock.acquire(timeout=0.1):
            checkpoint()
        try:
            checkpoint()
            try:
                template = read_template()
            except BillingError:
                with self._lock:
                    self._discard(key)
                raise
            checkpoint()
            version = sha256(template).digest()
            with self._lock:
                entry = self._files.get(key)
                if entry is not None and entry[0] == version:
                    self._files.move_to_end(key)
                    return entry[1]
                self._discard(key)

            # Формируем из тех же байтов, по которым определена версия шаблона.
            content = build(template)
            checkpoint()
            if len(content) <= self.max_bytes:
                with self._lock:
                    checkpoint()
                    while self._size + len(content) > self.max_bytes:
                        self._discard(next(iter(self._files)))
                    self._files[key] = (version, content)
                    self._size += len(content)
            return content
        finally:
            client_lock.release()


@dataclass(frozen=True)
class Snapshot:
    expires: float
    result: Mapping
    acts: ActCache = field(default_factory=ActCache)
    calculation_id: str | None = None


@dataclass(frozen=True)
class PreparedSnapshot:
    token: str
    result: Mapping
    bytes: int
    calculation_id: str | None
    _owner: object = field(repr=False, compare=False)


@dataclass
class _Entry:
    snapshot: Snapshot
    bytes: int
    pins: int = 0


class Snapshots:
    """Ограниченный store полных результатов с lease на синхронную выгрузку.

    max_bytes — бюджет оценок только полных результатов. Кэш готовых актов
    отдельно ограничен ACT_CACHE_BYTES на снимок (не более limit снимков с
    учётом истёкших, но ещё используемых). Публикация атомарная; подготовленный
    результат не виден по токену и не резервирует store до publish.
    """

    def __init__(self, limit=4, ttl=1800, max_bytes=MAX_BYTES, max_snapshot_bytes=MAX_SNAPSHOT_BYTES):
        if limit <= 0 or ttl <= 0 or max_bytes <= 0 or max_snapshot_bytes <= 0:
            raise ValueError("Лимиты снимков должны быть положительными.")
        self.items = OrderedDict()
        self._retired = {}
        self._size = 0
        self._owner = object()
        self.lock = Lock()
        self.limit = limit
        self.ttl = ttl
        self.max_bytes = max_bytes
        self.max_snapshot_bytes = max_snapshot_bytes

    def _discard(self, token):
        entry = self.items.pop(token)
        if entry.pins:
            # Токен больше не доступен, но работающий экспорт ещё удерживает
            # результат и кэш: освобождаем бюджет только после выхода lease.
            self._retired[token] = entry
        else:
            self._size -= entry.bytes

    def _expire(self):
        now = monotonic()
        while self.items and next(iter(self.items.values())).snapshot.expires <= now:
            self._discard(next(iter(self.items)))

    @property
    def used_bytes(self):
        with self.lock:
            self._expire()
            return self._size

    def prepare(self, result, *, calculation_id=None, token=None):
        """Выполняется в worker до построения публичной сводки; токен не опубликован."""
        checkpoint()
        freezer = _Freezer(min(self.max_bytes, self.max_snapshot_bytes))
        try:
            frozen = freezer.freeze(_with_daily_traffic(result))
        except RecursionError:
            raise BillingError(_UNSUPPORTED) from None
        if not isinstance(frozen, Mapping):
            raise BillingError(_UNSUPPORTED)
        checkpoint()
        return PreparedSnapshot(token or token_urlsafe(24), frozen, freezer.size,
                                calculation_id, self._owner)

    def publish(self, prepared, *, check=None):
        """Публикация после завершения worker и проверки отмены в обработчике."""
        if not isinstance(prepared, PreparedSnapshot) or prepared._owner is not self._owner:
            raise BillingError("Снимок не подготовлен для текущего хранилища.")
        if prepared.bytes > min(self.max_bytes, self.max_snapshot_bytes):
            raise BillingError(_TOO_LARGE)
        token = prepared.token
        with self.lock:
            self._expire()
            if token in self.items or token in self._retired:
                raise BillingError("Идентификатор расчёта уже занят. Повторите расчёт.")
            count = len(self.items) + len(self._retired)
            size = self._size
            evict = []
            # Сначала планируем вытеснение. Не удаляем другие пригодные
            # снимки, если всё равно придётся отказать из-за активных lease.
            for old, entry in self.items.items():
                if count < self.limit and size + prepared.bytes <= self.max_bytes:
                    break
                if not entry.pins:
                    evict.append(old)
                    count -= 1
                    size -= entry.bytes
            if count >= self.limit or size + prepared.bytes > self.max_bytes:
                raise BillingError(_NO_SPACE)
            if check is not None:
                check()
            checkpoint()
            entry = _Entry(Snapshot(monotonic() + self.ttl, prepared.result,
                                    calculation_id=prepared.calculation_id), prepared.bytes)
            for old in evict:
                self._discard(old)
            self.items[token] = entry
            self._size += entry.bytes
        return token

    def put(self, result, *, calculation_id=None, token=None):
        return self.publish(self.prepare(result, calculation_id=calculation_id, token=token))

    def get(self, token):
        return self.get_snapshot(token).result

    def get_snapshot(self, token):
        """Краткое чтение; для работы в worker обязательно borrow()."""
        with self.lock:
            self._expire()
            if token not in self.items:
                raise BillingError(_NOT_AVAILABLE)
            return self.items[token].snapshot

    @contextmanager
    def borrow(self, token):
        """Lease живёт до фактического завершения синхронного экспорта (не await)."""
        with self.lock:
            self._expire()
            if token not in self.items:
                raise BillingError(_NOT_AVAILABLE)
            entry = self.items[token]
            entry.pins += 1
        try:
            yield entry.snapshot
        finally:
            with self.lock:
                self._expire()
                entry.pins -= 1
                if entry.pins == 0 and token in self._retired:
                    self._size -= entry.bytes
                    del self._retired[token]


def _daily_traffic(traffic):
    """Сводим адреса отправителя и получателя, сохраняя причину исключения."""
    daily = {}
    for i, row in enumerate(traffic):
        if i % 1024 == 0:
            checkpoint()
        included = row["included"]
        status = row.get("route_status", "included" if included else "excluded")
        reason = row.get("route_reason", "included" if included else "unknown")
        key = (row["day"], row["smi"], row["gateway"], row["has_symbols"],
               row["service"], included, status, reason)
        if key not in daily:
            daily[key] = dict(
                day=row["day"], smi=row["smi"], gateway=row["gateway"], service=row["service"],
                included=included, route_status=status, route_reason=reason,
                source_groups=0, paid=0, written=0, symbols=0,
            )
        values = daily[key]
        values["source_groups"] += 1
        for metric in ("paid", "written", "symbols"):
            values[metric] += row[metric]
    return list(daily.values())


def _daily_views(bill):
    daily = _daily_traffic(bill["traffic"])
    symbol_sent = {service["code"]: 0 for service in bill.get("services", ())
                   if service.get("kind") == "symbols"}
    for i, row in enumerate(daily):
        if i % 1024 == 0:
            checkpoint()
        if row["included"] and row["service"] in symbol_sent:
            symbol_sent[row["service"]] += row["paid"]
    return daily, symbol_sent


def _with_daily_traffic(result):
    """Материализуем дневные группы до freeze; учитываем их в том же бюджете."""
    if not isinstance(result, Mapping) or "bills" not in result:
        return result
    bills = []
    for bill in result["bills"]:
        if "traffic" in bill:
            daily, symbol_sent = _daily_views(bill)
            bill = dict(bill, daily_traffic=daily, symbol_sent=symbol_sent)
        bills.append(bill)
    return dict(result, bills=bills)


_PUBLIC_BILL = ("client", "contract", "act_format", "lines", "services", "excluded",
                "routing_reconciliation", "net", "vat", "total", "act_available", "act_error")
_PUBLIC_RESULT = ("run_id", "request", "payer_diagnostics", "net", "vat", "total", "usd_rate_info")


def preview(result, token):
    """На экране только сводка; дневные группы получаются отдельными страницами."""
    bills = []
    for bill in result["bills"]:
        if "daily_traffic" in bill:
            daily, symbol_sent = bill["daily_traffic"], bill["symbol_sent"]
        else:
            # Поддержка прямого вызова для результатов движка, не снимков API.
            daily, symbol_sent = _daily_views(bill)
        public = {key: bill[key] for key in _PUBLIC_BILL if key in bill}
        if "excluded" not in public:
            public["excluded"] = sum(row["source_groups"] for row in daily if not row["included"])
        bills.append(dict(public, traffic_count=len(daily),
                          symbol_sent={code: str(value) for code, value in symbol_sent.items()}))
    return dict({key: result[key] for key in _PUBLIC_RESULT if key in result}, bills=bills, snapshot=token)


def statistics_page(bill, page, page_size):
    """Срез заранее построенных групп без сканирования полного результата."""
    rows = bill["daily_traffic"]
    total = len(rows)
    if page > max(1, (total + page_size - 1) // page_size):
        raise BillingError("Страница статистики за пределами расчёта.")
    offset = (page - 1) * page_size
    return dict(client=bill["client"]["code"], page=page, page_size=page_size,
                total=total, rows=[dict(row, **{key: str(row[key]) for key in ("paid", "written", "symbols")})
                                   for row in rows[offset:offset+page_size]])
