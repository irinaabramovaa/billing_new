"""Лимиты одного локального процесса. Слот занят до завершения синхронной работы."""
import asyncio
from collections import Counter, defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import ceil
from secrets import token_hex
from threading import Event, Lock
from time import monotonic


@dataclass(frozen=True)
class Limit:
    per_minute: int
    parallel: int
    seconds: float


LIMITS = {
    "calculate": Limit(20, 2, 120),
    "export": Limit(40, 2, 120),
    "rate": Limit(12, 1, 10),
    "catalog": Limit(60, 2, 15),
    "statistics": Limit(120, 2, 15),
}


class Busy(Exception):
    def __init__(self, reason, retry=1):
        self.reason = reason
        self.retry = retry


class Expired(Exception):
    pass


class Capacity:
    def __init__(self, limits=None, total=4):
        self.limits = dict(LIMITS if limits is None else limits)
        self.total = total
        self._lock = Lock()
        self._recent = defaultdict(deque)
        self._active = Counter()

    def admit(self, name):
        with self._lock:
            now = monotonic()
            recent = self._recent[name]
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= self.limits[name].per_minute:
                raise Busy("frequency", max(1, ceil(recent[0] + 60 - now)))
            recent.append(now)

    def acquire(self, name):
        with self._lock:
            if self._active.total() >= self.total or self._active[name] >= self.limits[name].parallel:
                raise Busy("capacity")
            self._active[name] += 1

    def release(self, name):
        with self._lock:
            self._active[name] -= 1


_current = ContextVar("billing_operation", default=None)


def current_operation():
    return _current.get()


def checkpoint():
    """Между тяжёлыми стадиями прекращаем работу, если запрос уже отменён."""
    op = _current.get()
    if op is not None:
        op.check()


def remaining_ms(default=120_000):
    op = _current.get()
    if op is None:
        return default
    op.check()
    return max(1, min(default, int(op.remaining * 1000)))


_UNSET = object()


class _ResultLease:
    """Передаёт ресурс из worker только получившему его запросу.

    Отмена может произойти до или сразу после возврата worker. В обоих случаях
    ресурс закрывает одна сторона; очистка не зависит от работы event loop.
    """

    def __init__(self, discard):
        self._discard = discard
        self._value = _UNSET
        self._abandoned = False
        self._lock = Lock()

    def publish(self, value):
        with self._lock:
            if not self._abandoned:
                self._value = value
                return
        self._discard(value)

    def claim(self):
        with self._lock:
            self._value = _UNSET

    def abandon(self):
        with self._lock:
            self._abandoned = True
            value, self._value = self._value, _UNSET
        if value is not _UNSET:
            self._discard(value)


@dataclass
class Operation:
    name: str
    capacity: Capacity
    request_id: str = field(default_factory=lambda: token_hex(12))
    started: float = field(default_factory=monotonic)
    cancelled: Event = field(default_factory=Event)
    calculation_id: str = "-"
    reason: str = "ok"
    clients: int = 0
    unavailable: int = 0
    _resources: list = field(default_factory=list, repr=False)

    @property
    def remaining(self):
        return self.capacity.limits[self.name].seconds - (monotonic() - self.started)

    def check(self):
        if self.cancelled.is_set() or self.remaining <= 0:
            raise Expired

    def close_resources(self):
        """Страховка промежутка между возвратом handler и вызовом Response."""
        resources, self._resources = self._resources, []
        for discard, value in resources:
            try:
                discard(value)
            except Exception:
                # Не скрываем исходный статус или исключение операции.
                if self.reason == "ok":
                    self.reason = "cleanup_error"

    def _worker(self, fn, args, lease):
        token = _current.set(self)
        try:
            self.check()
            value = fn(*args)
            if lease is not None:
                lease.publish(value)
            self.check()
            return value
        finally:
            _current.reset(token)
            self.capacity.release(self.name)

    async def run(self, request, fn, *args, discard=None):
        self.check()
        self.capacity.acquire(self.name)
        lease = _ResultLease(discard) if discard is not None else None
        try:
            work = asyncio.get_running_loop().run_in_executor(None, self._worker, fn, args, lease)
        except BaseException:
            self.capacity.release(self.name)
            raise

        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        watch = None
        received = False
        try:
            watch = asyncio.create_task(disconnected())
            done, _ = await asyncio.wait((work, watch), timeout=max(0, self.remaining),
                                         return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                self.reason = "disconnect"
                raise Expired
            if work not in done:
                raise Expired
            self.check()
            result = work.result()
            if lease is not None:
                self._resources.append((discard, result))
                lease.claim()
            received = True
            return result
        finally:
            if watch is not None:
                watch.cancel()
            if not work.done():
                self.cancelled.set()
            if lease is not None and not received:
                self.cancelled.set()
                lease.abandon()
            # Забираем исключение и при одновременном завершении запроса и отключении.
            work.add_done_callback(lambda future: None if future.cancelled() else future.exception())
