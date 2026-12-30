"""Проверка запросов до разбора JSON и обезличенный журнал API."""
import asyncio
import logging
from time import monotonic

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse

from .operations import Busy, Expired, Operation

logger = logging.getLogger("uvicorn.error.billing")
BODY_LIMIT = 16 * 1024
READ_SECONDS = 5
ROUTES = {"/api/calculate": "calculate", "/api/export": "export", "/api/rate": "rate",
          "/api/statistics": "statistics", "/api/clients": "catalog", "/api/directory": "catalog"}


class Rejected(Exception):
    def __init__(self, status, reason, message):
        self.status, self.reason, self.message = status, reason, message


async def bounded_body(headers, receive, limit):
    lengths = headers.getlist("content-length")
    expected = None
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 18:
            raise Rejected(400, "length", "Некорректная длина запроса.")
        expected = int(lengths[0])
        if expected > limit:
            raise Rejected(413, "size", "Превышен допустимый размер запроса.")
    body = bytearray()
    while True:
        event = await receive()
        if event["type"] == "http.disconnect":
            raise Rejected(499, "disconnect", "Соединение прервано.")
        chunk = event.get("body", b"")
        if len(body) + len(chunk) > limit:
            raise Rejected(413, "size", "Превышен допустимый размер запроса.")
        body.extend(chunk)
        if not event.get("more_body"):
            break
    if expected is not None and expected != len(body):
        raise Rejected(400, "length", "Длина запроса не совпадает с заявленной.")

    async def replay():
        nonlocal body
        if body is None:
            return await receive()
        data, body = bytes(body), None
        return {"type": "http.request", "body": data, "more_body": False}

    return replay


class ApiGuard:
    def __init__(self, app, capacity):
        self.app, self.capacity = app, capacity

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        name = ROUTES.get(scope["path"])
        op = Operation(name, self.capacity) if name else None
        status = None

        async def respond(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; object-src 'none'"
                headers["X-Content-Type-Options"] = "nosniff"
                if op:
                    headers["X-Request-ID"] = op.request_id
                    if op.calculation_id != "-":
                        headers["X-Calculation-ID"] = op.calculation_id
            await send(message)

        async def reject(code, reason, message, headers=None):
            if op:
                op.reason = reason
            await JSONResponse({"error": message}, code, headers=headers)(scope, receive, respond)

        try:
            origin = request.headers.get("origin")
            post = request.method == "POST"
            mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if (origin and origin != str(request.base_url).rstrip("/")) or (post and mime != "application/json"):
                return await reject(403, "origin_or_type", "Откройте локальную страницу приложения.")
            if op:
                request.state.operation = op
                self.capacity.admit(name)
                if post:
                    try:
                        async with asyncio.timeout(min(READ_SECONDS, op.remaining)):
                            receive = await bounded_body(request.headers, receive, BODY_LIMIT)
                    except TimeoutError:
                        return await reject(408, "read_timeout", "Истекло время приёма запроса.")
            await self.app(scope, receive, respond)
        except Rejected as exc:
            await reject(exc.status, exc.reason, exc.message)
        except Busy as exc:
            await reject(429, exc.reason, "Сервер занят. Повторите запрос позже.",
                         {"Retry-After": str(exc.retry)})
        except Expired:
            if op.reason == "disconnect":
                status = 499
                return
            await reject(504, "deadline", "Операция превысила лимит времени. Сократите объём данных.")
        except asyncio.CancelledError:
            if op:
                op.reason = "cancelled"
            status = 499
            raise
        except Exception:
            if not op or status is not None:
                raise
            await reject(500, "internal", "Не удалось выполнить операцию. Обратитесь к администратору.")
        finally:
            if op:
                op.close_resources()
                if op.reason == "ok" and status is not None and status >= 400:
                    op.reason = "http_error"
                logger.info("request_id=%s calculation_id=%s operation=%s status=%s reason=%s "
                            "duration_ms=%d clients=%d unavailable_acts=%d",
                            op.request_id, op.calculation_id, name, status, op.reason,
                            (monotonic() - op.started) * 1000, op.clients, op.unavailable)
