"""Проверка расчёта/выгрузки через API без рабочей БД и клиентских файлов."""
from datetime import date
from decimal import Decimal as D
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from lxml import etree as ET
from openpyxl import load_workbook

from billing.pricing import BillingError, money
from billing.web import build_act, create_app
from billing.word import W, paragraph_text

PARAMS=dict(start=date(2026,6,1),end=date(2026,6,30),vat_percent=D("22"))


def make_bill(code, fmt):
    service=dict(code="ALL",kind="messages",title="Учебная услуга",volume=1000,units=1,
                 rate=D(1),size=1000,parts=[dict(label="пакет",qty=1,price=D(100),amount=D(100))],
                 amount=D(100),smi=[],act_title="Учебная услуга",act_display="single",act_section=None)
    net=D(100);vat=money(net*PARAMS["vat_percent"]/D(100))
    return dict(client=dict(code=code,name=code),services=[service],net=net,vat=vat,
                total=net+vat,traffic=[],lines=[],act_format=fmt)


def fixture(path, marked=True, *, heading="Приложение", columns=4):
    # Минимальное синтетическое приложение: никакие клиентские шаблоны не читаются.
    root=ET.Element(W+"document",nsmap={"w":W[1:-1]})
    body=ET.SubElement(root,W+"body")
    def p(parent,text):
        ET.SubElement(ET.SubElement(ET.SubElement(parent,W+"p"),W+"r"),W+"t").text=text
    p(body,heading+" {{appendix_only}} {{period_end}}" if marked else "Приложение без разметки")
    table=ET.SubElement(body,W+"tbl")
    grid=ET.SubElement(table,W+"tblGrid")
    for _ in range(columns): ET.SubElement(grid,W+"gridCol",{W+"w":"1000"})
    for values in (("Услуга","Кол-во","Без НДС","С НДС"),
                   tuple("{{vvl_row_"+k+"}}" for k in ("title","count","net","gross")) if marked else ("Пример","0","0","0")):
        row=ET.SubElement(table,W+"tr")
        for value in values:p(ET.SubElement(row,W+"tc"),value)
    path.parent.mkdir(parents=True,exist_ok=True)
    with ZipFile(path,"w") as z:
        z.writestr("[Content_Types].xml",'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels",'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml",ET.tostring(root,encoding="utf-8"))


class ActAvailability(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.client=TestClient(create_app("not-a-real-connection",{},True),base_url="http://localhost")
        self.bills=[make_bill("DOC","docx"),make_bill("MISS","docx"),make_bill("XLS","xlsx"),make_bill("RAW","docx")]
        for code in ("DOC","XLS","RAW"):
            fixture(self.root/"templates/demo"/code/"invoice.docx",code!="RAW")
        self.enterContext(patch("billing.word.ROOT",self.root))
        self.enterContext(patch("billing.web.run",side_effect=self.run_stub))
        self.excel=self.enterContext(patch("billing.web.excel",return_value=b"detail fixture"))

    def run_stub(self,ds,rules,req,**kwargs):
        bills=[dict(b) for b in self.bills if b["client"]["code"] in req.clients]
        return dict(request=PARAMS,bills=bills,**{k:sum(b[k] for b in bills) for k in ("net","vat","total")})

    def calc(self,*codes):
        response=self.client.post("/api/calculate",json={"start":"2026-06-01","end":"2026-06-30","clients":list(codes),"vat_percent":"22"})
        self.assertEqual(response.status_code,200)
        return response.json()

    def export(self,snapshot,fmt,client=None):
        return self.client.post("/api/export",json=dict(snapshot=snapshot,format=fmt,client=client))

    def test_available_formats_and_errors(self):
        result=self.calc("DOC","MISS","XLS","RAW")
        bills={b["client"]["code"]:b for b in result["bills"]}
        self.assertEqual([(bills[c]["act_format"],bills[c]["act_available"]) for c in bills],
                         [("docx",True),("docx",False),("xlsx",True),("docx",False)])
        self.assertIn("нет собственного шаблона",bills["MISS"]["act_error"])
        self.assertIn("нет полей шаблона",bills["RAW"]["act_error"])
        self.assertEqual(bills["DOC"]["act_error"],"")
        self.assertEqual(self.export(result["snapshot"],"act","MISS").status_code,422)
        self.assertEqual(self.export(result["snapshot"],"xlsx","MISS").content,b"detail fixture")
        self.assertEqual(self.export(result["snapshot"],"zip").status_code,422)

    def test_act_export_both_formats_and_zip(self):
        result=self.calc("DOC","XLS")
        doc=self.export(result["snapshot"],"act","DOC")
        self.assertEqual(doc.status_code,200)
        self.assertIn("wordprocessingml",doc.headers["content-type"])
        with ZipFile(BytesIO(doc.content)) as z:
            self.assertEqual(z.testzip(),None)
            text=paragraph_text(ET.fromstring(z.read("word/document.xml")))
            self.assertIn("Учебная услуга",text)
            self.assertNotIn("{{",text)
        xls=self.export(result["snapshot"],"act","XLS")
        self.assertEqual(xls.status_code,200)
        self.assertIn("spreadsheetml",xls.headers["content-type"])
        book=load_workbook(BytesIO(xls.content))
        self.assertEqual(book.sheetnames,["Приложение"])
        self.assertTrue(any(c.value==1000 for row in book.active.iter_rows() for c in row))
        archive=self.export(result["snapshot"],"zip")
        self.assertEqual(archive.status_code,200)
        with ZipFile(BytesIO(archive.content)) as z:
            self.assertEqual(set(z.namelist()),{"DOC_2026-06-30.xlsx","DOC_2026-06-30_act.docx","XLS_2026-06-30.xlsx","XLS_2026-06-30_act.xlsx"})

    def test_template_removed_after_calculation(self):
        result=self.calc("DOC")
        self.assertTrue(result["bills"][0]["act_available"])
        (self.root/"templates/demo/DOC/invoice.docx").unlink()
        self.assertEqual(self.export(result["snapshot"],"act","DOC").status_code,422)
        self.assertEqual(self.export(result["snapshot"],"xlsx","DOC").status_code,200)

    def test_lazy_render_shared_between_zip_and_individual_downloads(self):
        with patch("billing.web.build_act", wraps=build_act) as build:
            with patch("billing.word.render_part") as render, patch("billing.excel_act.Workbook") as book:
                token = self.calc("DOC", "XLS")["snapshot"]
                self.assertEqual(self.export(token, "xlsx", "DOC").status_code, 200)
                build.assert_not_called()
                render.assert_not_called()
                book.assert_not_called()

            doc = self.export(token, "act", "DOC")
            self.assertEqual(doc.status_code, 200)
            self.assertEqual(build.call_count, 1)
            with ZipFile(BytesIO(self.export(token, "zip").content)) as archive:
                self.assertEqual(archive.read("DOC_2026-06-30_act.docx"), doc.content)
                xls = archive.read("XLS_2026-06-30_act.xlsx")
            self.assertEqual(self.export(token, "act", "XLS").content, xls)
            self.assertEqual(self.export(token, "zip").status_code, 200)
            self.assertEqual(build.call_count, 2)

            other = self.calc("DOC")["snapshot"]
            self.assertEqual(self.export(other, "act", "DOC").status_code, 200)
            self.assertEqual(build.call_count, 3)

    def test_changed_invalid_and_deleted_template_never_serve_old_act(self):
        path = self.root / "templates/demo/DOC/invoice.docx"
        fixture(path, heading="Приложение А")
        stat = path.stat()
        token = self.calc("DOC")["snapshot"]
        first = self.export(token, "act", "DOC")
        self.assertEqual(first.status_code, 200)
        fixture(path, heading="Приложение Б")
        self.assertEqual(stat.st_size, path.stat().st_size)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with ZipFile(BytesIO(self.export(token, "act", "DOC").content)) as doc:
            self.assertIn("Приложение Б", paragraph_text(ET.fromstring(doc.read("word/document.xml"))))
        fixture(path, marked=False)
        self.assertEqual(self.export(token, "zip").status_code, 422)
        fixture(path)
        self.assertEqual(self.export(token, "act", "DOC").status_code, 200)
        path.unlink()
        self.assertEqual(self.export(token, "act", "DOC").status_code, 422)
        self.assertEqual(self.export(token, "zip").status_code, 422)
        self.assertEqual(self.export(token, "xlsx", "DOC").status_code, 200)

    def test_preflight_validates_fields_and_excel_structure(self):
        path = self.root / "templates/demo/XLS/invoice.docx"
        for options, message in [
            (dict(heading="Приложение {{unknown}}"), "неизвестная переменная"),
            (dict(heading="Отчёт"), "заголовок приложения"),
            (dict(columns=3), "сетка таблицы"),
        ]:
            with self.subTest(options=options):
                fixture(path, **options)
                result = self.calc("XLS")
                bill = result["bills"][0]
                self.assertFalse(bill["act_available"])
                self.assertIn(message, bill["act_error"])
                self.assertEqual(self.export(result["snapshot"], "act", "XLS").status_code, 422)

    def test_failed_render_can_be_retried(self):
        token = self.calc("DOC")["snapshot"]
        with patch("billing.web.build_act", side_effect=BillingError("Ошибка выгрузки")):
            self.assertEqual(self.export(token, "act", "DOC").status_code, 422)
            self.assertEqual(self.export(token, "xlsx", "DOC").status_code, 200)
        self.assertEqual(self.export(token, "act", "DOC").status_code, 200)
