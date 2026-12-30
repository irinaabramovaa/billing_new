"""Ограниченные временные выгрузки с явной передачей владения файлом."""
import asyncio
from tempfile import TemporaryFile
from threading import Lock

from starlette.responses import StreamingResponse
from starlette.requests import ClientDisconnect

from .operations import Expired, checkpoint
from .pricing import BillingError


MIB = 1024 * 1024
CHUNK_SIZE = 256 * 1024


class ExportLimit(BillingError):
    pass


class DownloadInterrupted(Exception):
    """После HTTP-заголовков нельзя заменить неполный файл JSON-ошибкой."""


class ExportStorage:
    """Бюджет логических байтов и числа открытых файлов одного процесса."""

    def __init__(self, *, max_file_bytes=128 * MIB, max_total_bytes=256 * MIB,
                 max_files=4, max_member_bytes=64 * MIB, directory=None):
        if any(type(n) is not int or n <= 0 for n in
               (max_file_bytes, max_total_bytes, max_files, max_member_bytes)):
            raise ValueError("Лимиты временных выгрузок должны быть положительными целыми числами.")
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.max_files = max_files
        self.max_member_bytes = max_member_bytes
        self.directory = directory
        self._files = self._bytes = 0
        self._pending_close = set()
        self._lock = Lock()

    def in_use(self):
        with self._lock:
            return self._files, self._bytes

    def create(self):
        checkpoint()
        # Повторяем только неудачные попытки закрытия, не затрагивая активные файлы.
        with self._lock:
            pending = tuple(self._pending_close)
        for artifact in pending:
            artifact.close()
        with self._lock:
            if self._files >= self.max_files:
                raise ExportLimit("Слишком много временных выгрузок. Повторите запрос позже.")
            self._files += 1
        try:
            stream = TemporaryFile(mode="w+b", dir=self.directory)
        except BaseException:
            self._release(0)
            raise
        return ExportFile(self, stream)

    def check_member(self, content):
        checkpoint()
        if len(content) > self.max_member_bytes:
            raise ExportLimit("Документ превышает допустимый размер. Сократите объём выгрузки.")
        return content

    def _grow(self, previous, size):
        if size > self.max_file_bytes:
            raise ExportLimit("Выгрузка превышает допустимый размер. Сократите объём выгрузки.")
        with self._lock:
            growth = size - previous
            if self._bytes + growth > self.max_total_bytes:
                raise ExportLimit("Исчерпан бюджет временных выгрузок. Повторите запрос позже.")
            self._bytes += growth

    def _release(self, size, artifact=None):
        with self._lock:
            self._files -= 1
            self._bytes -= size
            self._pending_close.discard(artifact)

    def _defer_close(self, artifact):
        with self._lock:
            self._pending_close.add(artifact)


class ExportFile:
    """Seekable file для ZipFile: заголовки могут перезаписываться без роста."""

    def __init__(self, storage, stream):
        self._storage, self._stream = storage, stream
        self.size = 0
        self._closed = False
        self._reading = self._closing = self._close_requested = False
        self._close_lock = Lock()

    def write(self, data):
        checkpoint()
        size = max(self.size, self.tell() + len(data))
        if size > self.size:
            self._storage._grow(self.size, size)
            self.size = size
        # При ошибке записи резерв освобождается только после закрытия файла.
        count = self._stream.write(data)
        if count != len(data):
            raise OSError("Не удалось записать временную выгрузку.")
        return count

    def tell(self):
        return self._stream.tell()

    def seek(self, offset, whence=0):
        return self._stream.seek(offset, whence)

    def flush(self):
        return self._stream.flush()

    def read(self, size):
        return self._stream.read(size)

    async def read_chunk(self, size):
        """Одна операция чтения на файл; квота ограничивает также число worker."""
        with self._close_lock:
            if self._closed or self._close_requested or self._reading:
                raise OSError("Выгрузка недоступна для чтения.")
            self._reading = True
        try:
            work = asyncio.get_running_loop().run_in_executor(None, self._read_worker, size)
        except BaseException:
            self._finish_read()
            raise
        # Отмена await не отменяет поставленную в очередь работу: её finally
        # освобождает владение даже после завершения HTTP-запроса.
        work.add_done_callback(lambda future: None if future.cancelled() else future.exception())
        return await asyncio.shield(work)

    def _read_worker(self, size):
        try:
            return self.read(size)
        finally:
            self._finish_read()

    def _finish_read(self):
        with self._close_lock:
            self._reading = False
            if not self._close_requested:
                return
            self._closing = True
        self._close_stream()

    def finish(self):
        checkpoint()
        self.flush()
        self.seek(0)
        return self

    def close(self):
        with self._close_lock:
            if self._closed or self._closing:
                return True
            self._close_requested = True
            if self._reading:
                # Worker закроет файл после фактического завершения чтения.
                # Не ждём блокирующий I/O и не освобождаем квоту раньше времени.
                return True
            self._closing = True
        return self._close_stream()

    def _close_stream(self):
        try:
            self._stream.close()
        except Exception:
            # Например flush на заполненном диске: close может сообщить
            # ошибку даже после закрытия дескриптора.
            pass
        with self._close_lock:
            self._closing = False
            if self._stream.closed:
                self._closed = True
                self._storage._release(self.size, self)
                return True
            # Не освобождаем квоту фиктивно. Сохраняем ссылку для повтора close.
            self._storage._defer_close(self)
            return False


class ExportResponse(StreamingResponse):
    """Файл живёт до завершения отправки или любого пути отмены/ошибки."""

    def __init__(self, artifact, operation, *, media_type, filename):
        self.artifact = artifact
        self.operation = operation
        self.started = False
        super().__init__(self._chunks(), media_type=media_type, headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(artifact.size),
        })

    async def _chunks(self):
        remaining = self.artifact.size
        while remaining:
            self.operation.check()
            size = min(CHUNK_SIZE, remaining)
            chunk = await self.artifact.read_chunk(size)
            self.operation.check()
            if not chunk or len(chunk) > size:
                raise OSError("Неполная временная выгрузка.")
            remaining -= len(chunk)
            yield chunk

    async def stream_response(self, send):
        self.operation.check()
        # С первой попытки отправить заголовки безопаснее не отправлять их ещё раз.
        self.started = True

        async def send_checked(message):
            self.operation.check()
            try:
                await send(message)
            except OSError:
                raise ClientDisconnect from None

        await super().stream_response(send_checked)

    def close(self):
        if not self.artifact.close() and self.operation.reason == "ok":
            self.operation.reason = "cleanup_error"

    async def __call__(self, scope, receive, send):
        work = watch = None
        try:
            work = asyncio.create_task(self.stream_response(send))
            watch = asyncio.create_task(self.listen_for_disconnect(receive))
            done, _ = await asyncio.wait((work, watch), timeout=max(0, self.operation.remaining),
                                         return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                work.result()
            elif watch in done:
                watch.result()
                self.operation.reason = "disconnect"
                self.operation.cancelled.set()
                if not self.started:
                    raise Expired
            else:
                raise Expired
        except Expired:
            if self.operation.reason != "disconnect":
                self.operation.reason = "deadline"
            self.operation.cancelled.set()
            if self.started:
                # Прерываем неполный HTTP-ответ; клиент не должен получить успешный
                # короткий файл. Content-Length также позволяет обнаружить обрыв.
                raise DownloadInterrupted from None
            raise
        except asyncio.CancelledError:
            self.operation.reason = "cancelled"
            self.operation.cancelled.set()
            raise
        except ClientDisconnect:
            self.operation.reason = "disconnect"
            self.operation.cancelled.set()
            if not self.started:
                raise Expired from None
        except Exception:
            # Ошибка чтения/передачи отличается от нормального отключения.
            # После заголовков сервер прерывает ответ, но не выводит наружу
            # исходный traceback с возможными именами файлов или содержимым.
            self.operation.reason = "delivery_error"
            self.operation.cancelled.set()
            raise DownloadInterrupted from None
        finally:
            tasks = [task for task in (work, watch) if task is not None]
            for task in tasks:
                task.cancel()
            # При активном I/O закрытие передаётся worker; HTTP-задача не
            # должна ждать диск, но файловый бюджет сохраняется до close.
            self.close()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
