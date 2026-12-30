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

    @property
    def remaining(self):
        return self.capacity.limits[self.name].seconds - (monotonic() - self.started)

    def check(self):
        if self.cancelled.is_set() or self.remaining <= 0:
            raise Expired

    def _worker(self, fn, args):
        token = _current.set(self)
        try:
            self.check()
            value = fn(*args)
            self.check()
            return value
        finally:
            _current.reset(token)
            self.capacity.release(self.name)

    async def run(self, request, fn, *args):
        self.check()
        self.capacity.acquire(self.name)
        try:
            work = asyncio.get_running_loop().run_in_executor(None, self._worker, fn, args)
        except BaseException:
            self.capacity.release(self.name)
            raise

        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        watch = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((work, watch), timeout=max(0, self.remaining),
                                         return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                self.reason = "disconnect"
                raise Expired
            if work not in done:
                raise Expired
            self.check()
            return work.result()
        finally:
            watch.cancel()
            if not work.done():
                self.cancelled.set()
            # Забираем исключение и при одновременном завершении запроса и отключении.
            work.add_done_callback(lambda future: None if future.cancelled() else future.exception())
