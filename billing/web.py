from decimal import Decimal
from datetime import date
from secrets import token_urlsafe
from typing import Literal
from zipfile import ZipFile, ZIP_STORED

import psycopg2
from fastapi import FastAPI, Request as HttpRequest
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ConfigDict, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import repository as db
from .calculators.registry import resolve
from .engine import run
from .cbr import usd_on
from .api_guard import ApiGuard
from .models import MAX_CLIENTS, ClientCode, Request, Strict
from .operations import Capacity, Expired, checkpoint
from .export_storage import ExportLimit, ExportResponse, ExportStorage
from .pricing import BillingError, ProfileError
from .snapshots import Snapshots, preview, statistics_page
from .excel import excel
from .excel_act import check_excel_layout, excel_act
from .word import read_template, template_document, word
from .report_data import by_client, file_stem


class Download(Strict):
    snapshot: str = Field(min_length=32, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    format: Literal["xlsx", "act", "zip"]
    client: ClientCode | None = None

    @model_validator(mode="after")
    def require_client(self):
        if self.format != "zip" and not self.client:
            raise ValueError("Для отдельного документа требуется код клиента.")
        return self


class Statistics(Strict):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    snapshot: str = Field(strict=True, min_length=32, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    client: ClientCode = Field(strict=True)
    page: int = Field(strict=True, ge=1)
    page_size: int = Field(default=100, strict=True, ge=1, le=200)


def build_act(bill, params, demo, *, template=None):
    render = excel_act if bill["act_format"] == "xlsx" else word
    return render(bill, params, demo, template=template)


def check_act(bill, params, demo):
    """Проверяем поля и структуру шаблона, не создавая готовый акт."""
    try:
        template = read_template(bill["client"]["code"], demo)
        root = template_document(bill, params, template)
        if bill["act_format"] == "xlsx":
            check_excel_layout(root)
    except BillingError as exc:
        return dict(act_available=False, act_error=str(exc))
    except Exception:
        # Ошибка конкретного акта не должна блокировать детализацию Excel.
        return dict(act_available=False, act_error="Не удалось проверить формирование акта. Проверьте шаблон и журнал сервера.")
    return dict(act_available=True, act_error="")


MIME = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "zip": "application/zip"}


def create_app(dsn, rules, demo, *, capacity=None, snapshots=None, export_storage=None):
    app = FastAPI(title="Биллинг", docs_url=None, redoc_url=None, openapi_url=None)
    snapshots = Snapshots() if snapshots is None else snapshots
    export_storage = ExportStorage() if export_storage is None else export_storage
    app.add_middleware(ApiGuard, capacity=capacity or Capacity())
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/assets", StaticFiles(directory=db.ROOT / "static"))

    @app.exception_handler(BillingError)
    def business_error(request, exc):
        op = request.state.operation
        if op.reason == "ok":
            op.reason = "profile" if isinstance(exc, ProfileError) else "business"
        return JSONResponse({"error": str(exc)}, 422)

    @app.exception_handler(RequestValidationError)
    def invalid_request(request, exc):
        op = request.state.operation
        op.reason = "validation"
        if op.name == "export":
            return JSONResponse({"error": "Проверьте код клиента, формат и идентификатор расчёта."}, 422)
        if op.name == "statistics":
            return JSONResponse({"error": "Проверьте код клиента, идентификатор расчёта и номер страницы статистики."}, 422)
        if op.name == "rate":
            return JSONResponse({"error": "Проверьте дату запроса курса."}, 422)
        if any("clients" in error["loc"] for error in exc.errors()):
            return JSONResponse({"error": f"Выберите от 1 до {MAX_CLIENTS} разных клиентов. "
                                  "Код клиента содержит до 10 латинских букв, цифр, дефисов или подчёркиваний."}, 422)
        return JSONResponse({"error": "Проверьте даты, клиентов, курс и НДС. Курс — до 6 знаков после запятой."}, 422)

    @app.exception_handler(psycopg2.Error)
    def database_error(request, exc):
        request.state.operation.reason = "database_timeout" if exc.pgcode == "57014" else "database"
        message = {
            "42P01": "В схеме billing отсутствует таблица. Проверьте имена и регистр.",
            "42703": "Столбцы базы не совпадают с моделью. Проверьте SQL и схему.",
            "42501": "Не хватает прав на таблицы схемы billing.",
            "57014": "Запрос к базе прерван. Сократите период или число клиентов.",
            "40001": "Параллельное изменение данных. Повторите расчёт."
        }.get(exc.pgcode, "Не удалось выполнить запрос к PostgreSQL. Проверьте подключение и схему.")
        return JSONResponse({"error": message}, 503)

    @app.get("/")
    @app.get("/messages")
    @app.get("/flights")
    @app.get("/mixed")
    @app.get("/clients")
    def index():
        return FileResponse(db.ROOT / "static/index.html")

    def catalog():
        with db.transaction(dsn) as cur:
            data = db.clients(cur)
        return {"demo": demo, "clients": [
            dict(client, configured=code in rules, contract=rules[code].contract if code in rules else "")
            for code, client in data.items()]}

    def directory():
        with db.transaction(dsn) as cur:
            clients = db.client_directory(cur)
        for client in clients:
            profile = rules.get(client["code"])
            client["configured"] = profile is not None
            for service in client["services"]:
                rule = profile.rules.get(service["code"]) if profile else None
                if rule:
                    module, _ = resolve(profile, rule)
                    service["calculation"] = dict(id=module.id, title=module.title, version=module.version)
                    service["gateway"] = rule.gateway
                    service["smi"] = rule.smi
        return {"demo": demo, "clients": clients}

    @app.get("/api/clients")
    async def get_catalog(request: HttpRequest):
        return await request.state.operation.run(request, catalog)

    @app.get("/api/directory")
    async def get_directory(request: HttpRequest):
        return await request.state.operation.run(request, directory)

    @app.get("/api/rate")
    async def rate(request: HttpRequest, day: date):
        return await request.state.operation.run(request, usd_on, day)

    def prepare(req, op):
        result = run(dsn, rules, req, demo=demo)
        for bill in result["bills"]:
            checkpoint()
            bill.update(check_act(bill, result["request"], demo))
            if not bill["act_available"]:
                op.unavailable += 1
        checkpoint()
        token = token_urlsafe(24)
        prepared = snapshots.prepare(result, calculation_id=op.request_id, token=token)
        public = jsonable_encoder(preview(prepared.result, token), custom_encoder={Decimal: str})
        return prepared, JSONResponse(public)

    @app.post("/api/calculate")
    async def calculate(request: HttpRequest, req: Request):
        op = request.state.operation
        op.clients = len(req.clients)
        prepared, response = await op.run(request, prepare, req, op)
        op.check()
        op.calculation_id = op.request_id
        snapshots.publish(prepared, check=op.check)
        return response

    def load_statistics(req, op):
        with snapshots.borrow(req.snapshot) as snapshot:
            op.calculation_id = snapshot.calculation_id or "-"
            op.clients = 1
            bill = by_client(snapshot.result, req.client)
            checkpoint()
            page = statistics_page(bill, req.page, req.page_size)
            response = JSONResponse(jsonable_encoder(page, custom_encoder={Decimal: str}))
            checkpoint()
            return response

    @app.post("/api/statistics")
    async def statistics(request: HttpRequest, req: Statistics):
        op = request.state.operation
        return await op.run(request, load_statistics, req, op)

    @app.post("/api/export")
    async def export(request: HttpRequest, req: Download):
        op = request.state.operation
        return await op.run(request, make_download, req, op, discard=lambda response: response.close())

    def make_download(req, op):
        response = None
        try:
            with snapshots.borrow(req.snapshot) as snapshot:
                op.calculation_id = snapshot.calculation_id or "-"
                op.clients = len(snapshot.result["bills"]) if req.format == "zip" else 1
                response = render_download(req, snapshot, op)
            return response
        except BaseException as exc:
            if response is not None:
                response.close()
            if isinstance(exc, ExportLimit):
                op.reason = "export_limit"
            raise

    def render_download(req, snapshot, op):
        result = snapshot.result
        params = result["request"]

        def act(bill):
            checkpoint()
            code = bill["client"]["code"]
            try:
                return snapshot.acts.get_or_build(
                    (code, bill["act_format"]),
                    lambda: read_template(code, demo),
                    lambda template: build_act(bill, params, demo, template=template),
                )
            except Expired:
                raise
            except BillingError:
                op.reason = "template"
                raise
            except Exception as exc:
                op.reason = "template"
                raise BillingError(f"{code} — не удалось сформировать акт. Проверьте шаблон и журнал сервера.") from exc

        extension = req.format
        artifact = export_storage.create()
        try:
            if req.format == "zip":
                used = set()
                with ZipFile(artifact, "w", ZIP_STORED) as archive:
                    for bill in result["bills"]:
                        checkpoint()
                        stem = file_stem(bill, params)
                        if stem.lower() in used:
                            raise BillingError("Совпали имена файлов клиентов.")
                        used.add(stem.lower())
                        archive.writestr(stem+".xlsx", export_storage.check_member(excel(bill, params)))
                        archive.writestr(stem+"_act."+bill["act_format"], export_storage.check_member(act(bill)))
                filename = f"Billing_{params['end']}.zip"
            else:
                bill = by_client(result, req.client)
                stem = file_stem(bill, params)
                if req.format == "act":
                    content = act(bill)
                    extension = bill["act_format"]
                    stem += "_act"
                else:
                    content = excel(bill, params)
                artifact.write(export_storage.check_member(content))
                filename = stem+"."+extension
            return ExportResponse(artifact.finish(), op, media_type=MIME[extension], filename=filename)
        except BaseException:
            if not artifact.close() and op.reason == "ok":
                op.reason = "cleanup_error"
            raise

    return app
