"""Снимок расчёта для экспорта. Браузер не передаёт цены, суммы или трафик."""
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from .pricing import BillingError


class ActCache:
    """Готовые акты одного расчёта. Вытесняем давно не использованные файлы."""

    def __init__(self, max_bytes=8 * 1024 * 1024):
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
        with client_lock:
            try:
                template = read_template()
            except BillingError:
                with self._lock:
                    self._discard(key)
                raise
            version = sha256(template).digest()
            with self._lock:
                entry = self._files.get(key)
                if entry is not None and entry[0] == version:
                    self._files.move_to_end(key)
                    return entry[1]
                self._discard(key)

            # Формируем из тех же байтов, по которым определена версия шаблона.
            content = build(template)
            if len(content) <= self.max_bytes:
                with self._lock:
                    while self._size + len(content) > self.max_bytes:
                        self._discard(next(iter(self._files)))
                    self._files[key] = (version, content)
                    self._size += len(content)
            return content


@dataclass
class Snapshot:
    expires: float
    result: dict
    acts: ActCache = field(default_factory=ActCache)
    calculation_id: str | None = None


class Snapshots:
    def __init__(self, limit=4, ttl=1800):
        self.items = OrderedDict()
        self.lock = Lock()
        self.limit = limit
        self.ttl = ttl

    def _expire(self):
        now = monotonic()
        while self.items and next(iter(self.items.values())).expires <= now:
            self.items.popitem(last=False)

    def put(self, result, *, calculation_id=None, token=None):
        token = token or token_urlsafe(24)
        with self.lock:
            self._expire()
            self.items[token] = Snapshot(monotonic() + self.ttl, result, calculation_id=calculation_id)
            while len(self.items) > self.limit:
                self.items.popitem(last=False)
        return token

    def get(self, token):
        return self.get_snapshot(token).result

    def get_snapshot(self, token):
        with self.lock:
            self._expire()
            if token not in self.items:
                raise BillingError("Расчёт больше не доступен для выгрузки. Нажмите «Рассчитать» ещё раз.")
            return self.items[token]


def _daily_traffic(traffic):
    """Сводим адреса отправителя и получателя, сохраняя причину исключения."""
    daily = {}
    for row in traffic:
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


def preview(result, token):
    """Для экрана оставляем дневные итоги. Подробные адреса нужны только в Excel."""
    bills = []
    for bill in result["bills"]:
        daily = _daily_traffic(bill["traffic"])
        excluded = sum(row["source_groups"] for row in daily if not row["included"])
        public = {key: value for key, value in bill.items() if key != "extra"}
        bills.append(dict(public, traffic=daily, excluded=excluded))
    return dict(result, bills=bills, snapshot=token)
