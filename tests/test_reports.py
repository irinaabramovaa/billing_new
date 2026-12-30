from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from fastapi.testclient import TestClient
from fastapi.encoders import jsonable_encoder
from lxml import etree as ET
from openpyxl import load_workbook

from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.excel import excel
from billing.excel_act import excel_act
from billing.models import profiles
from billing.pricing import BillingError
from billing.report_data import act_data, by_client
from billing.snapshots import Snapshots, preview
from billing.web import create_app
from billing.word import W, word, fields, paragraph_text
from tests.test_calculation import request
from tests.demo_word_fixture import demo_word_fixtures


def book(content, values=False):
    return load_workbook(BytesIO(content), data_only=values)


class Reports(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(demo_word_fixtures())
        cls.dsn=cls.enterClassContext(sandbox())
        cls.rules=profiles(ROOT/"profiles.demo.json")
        cls.result=run(cls.dsn,cls.rules,request(*cls.rules),demo=True)
        cls.params=cls.result["request"]

    def bill(self,code):
        return deepcopy(by_client(self.result,code))

    def test_only_two_sheets_without_mvl(self):
        for code in ("A1","B2","D4"):
            wb=book(excel(self.bill(code),self.params))
            self.assertEqual(wb.sheetnames,["Итог","статистика"])
            self.assertIsNone(wb.active["G10"].value)
            self.assertEqual(len(wb.active._pivots),1)
            self.assertEqual(wb.active._pivots[0].cache.recordCount,3)

    def test_extra_is_separate(self):
        bill=self.bill("C3")
        data=excel(bill,self.params)
        wb=book(data)
        self.assertEqual(wb.sheetnames,["Итог","статистика","двойная подпись","справочное"])
        ref=wb["справочное"]
        self.assertEqual((ref.max_row,ref.max_column),(7,3))
        self.assertEqual([ref[f"C{i}"].value for i in (5,6,7)],[None,50,None])
        pivot=wb.active._pivots[0]
        self.assertEqual(pivot.cache.cacheSource.worksheetSource.sheet,"статистика")
        self.assertEqual(pivot.cache.cacheSource.worksheetSource.ref,"A1:K7")
        self.assertEqual(len(pivot.cache.records.r),6)
        self.assertEqual(wb.worksheets[2].max_row,3)
        self.assertEqual(wb.active["G10"].value,"=SUM(G6,G8:G9)")
        cached=book(data,True).active
        self.assertEqual([cached[f"G{r}"].value for r in range(4,11)],
                         [1499001,10,35100,3,3150,4500,42750])
        self.assertEqual(bill["net"],55675)
        self.assertNotIn("extra", preview(self.result,"id")["bills"][2])

    def test_single_address_original_cells(self):
        b=self.bill("C3")
        b.pop("extra")
        b["services"]=[s for s in b["services"] if s["gateway"]!="DEMO002"]
        b["traffic"]=[r for r in b["traffic"] if r["gateway"]!="DEMO002"]
        data=excel(b,self.params)
        wb=book(data,True)
        self.assertEqual(wb.sheetnames,["Итог","статистика","справочное"])
        self.assertEqual([wb["справочное"][f"C{r}"].value for r in (5,6,7)],[120,50,15])
        self.assertEqual(wb.active["G10"].value,27450)
        self.assertEqual(wb.active["G7"].value,2)

    def test_baggage_and_totals(self):
        b=self.bill("C3")
        context, rows = fields(b,self.params)
        self.assertIn("Сообщения BSM",[r["vvl_row_title"] for r in rows])
        self.assertIn("Сообщения BTM",[r["vvl_row_title"] for r in rows])
        self.assertEqual(context["vvl_amount_nds"],"15 510,00")
        self.assertEqual(context["summ_nds"],"51 300,00")
        self.assertEqual(context["total_amount_nds"],"66 810,00")
        self.assertEqual(context["mvl_source_count"],"1 499 001")

    def test_independent_act_and_display(self):
        b=self.bill("D4")
        self.assertEqual(len(b["lines"]),4)
        self.assertEqual(len(act_data(b,self.params)["vvl"]),3)
        b["services"][1]["act_display"]="tiers"
        rows=act_data(b,self.params)["vvl"]
        self.assertEqual(len(rows),4)
        self.assertEqual([r["count"] for r in rows],[100000,10000,33000,None])
        self.assertEqual(sum(r["gross"] for r in rows),b["total"])

    def test_variable_rows_and_partial_package(self):
        b=self.bill("B2")
        # Отдельный сценарий с разбивкой по ступеням независимо от демо-профиля.
        b["services"][0]["act_display"]="tiers"
        b["services"][0]["volume"]=142300
        rows=act_data(b,self.params)["vvl"]
        self.assertEqual([r["count"] for r in rows],[100000,42300])
        self.assertEqual(sum(r["net"] for r in rows),13870)
        b["services"][0]["act_display"]="single"
        self.assertEqual(act_data(b,self.params)["vvl"][0]["count"],142300)

    def test_b2_demo_word_single_and_screen_tiers(self):
        b=self.bill("B2")
        self.assertEqual(b["act_format"], "docx")
        self.assertEqual([line["qty"] for line in b["lines"]], [100, 43])
        rows = act_data(b, self.params)["vvl"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["units"], rows[0]["rate"], rows[0]["net"], rows[0]["gross"]),
                         (143, None, 13870, 16644))
        self.assertTrue(word(b, self.params, True))

    def test_demo_zip_contains_all_clients_and_gross_amounts(self):
        app = create_app(self.dsn, self.rules, True)
        with TestClient(app, base_url="http://localhost") as client:
            response = client.post("/api/calculate", json=request(*self.rules).model_dump(mode="json"))
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(all(b["act_available"] for b in data["bills"]))
            self.assertEqual(Decimal(data["total"]), 116334)
            archive = client.post("/api/export", json=dict(snapshot=data["snapshot"], format="zip"))
            self.assertEqual(archive.status_code, 200)
            self.assertEqual(response.headers["x-request-id"], archive.headers["x-calculation-id"])
        with ZipFile(BytesIO(archive.content)) as files:
            self.assertEqual(len(files.namelist()), 8)
            # В форме C3 вместо общей суммы напечатаны итоги ВВЛ, МВЛ и поддержки.
            totals = {"A1": (16644,), "B2": (16644,), "C3": (15510, 51300, 0), "D4": (16236,)}
            for code, amounts in totals.items():
                with self.subTest(client=code):
                    stem = f"{code}_2026-06-30"
                    self.assertIn("статистика", book(files.read(stem + ".xlsx")).sheetnames)
                    with ZipFile(BytesIO(files.read(stem + "_act.docx"))) as doc:
                        self.assertIsNone(doc.testzip())
                        xml = ET.fromstring(doc.read("word/document.xml"))
                        text = paragraph_text(xml)
                        self.assertEqual(paragraph_text(ET.fromstring(doc.read("word/header1.xml"))),
                                         "Учебный заголовок 30.06.2026")
                        gross = f"{int(self.bill(code)['total']):,}".replace(",", " ") + ",00"
                        self.assertEqual(paragraph_text(ET.fromstring(doc.read("word/footer1.xml"))),
                                         "Учебный итог " + gross)
                        # One or multiple unrelated client service tables, and
                        # C3's explicit two 3-row blocks with internal merges.
                        tables = list(xml.iter(W+"tbl"))
                        expected_rows = {"A1": [2], "B2": [2], "C3": [4,7,3,2], "D4": [2,2,2]}
                        self.assertEqual([len(t.findall(W+"tr")) for t in tables], expected_rows[code])
                        if code == "C3":
                            merges = list(tables[1].iter(W+"vMerge"))
                            self.assertEqual([m.get(W+"val", "continue") for m in merges],
                                             ["restart", "continue", "continue"] * 2)
                    self.assertEqual(sum(amounts), self.bill(code)["total"])
                    for amount in amounts:
                        self.assertIn(f"{amount:,}".replace(",", " ") + ",00", text)
                    self.assertNotIn("{{", text)
                    self.assertNotIn("${", text)

    def test_excel_act_requires_own_template(self):
        b = self.bill("B2")
        b["act_format"] = "xlsx"
        with TemporaryDirectory() as tmp, patch("billing.word.ROOT", Path(tmp)):
            with self.assertRaisesRegex(BillingError, "нет собственного шаблона"):
                excel_act(b, self.params, True)

    def test_snapshot_and_cross_client_errors(self):
        cache=Snapshots(limit=1)
        token=cache.put(self.result)
        self.assertIsNot(cache.get(token),self.result)
        encoded=jsonable_encoder(cache.get(token))
        # The snapshot now also stores a derived daily index. Prove that all
        # original fields remain identical, and independently reconcile the index.
        for bill in encoded["bills"]:
            daily=bill.pop("daily_traffic")
            symbol_sent=bill.pop("symbol_sent")
            self.assertEqual(sum(r["source_groups"] for r in daily),len(bill["traffic"]))
            for metric in ("paid","written","symbols"):
                self.assertEqual(sum(r[metric] for r in daily),sum(r[metric] for r in bill["traffic"]))
            expected={s["code"]:sum(r["paid"] for r in bill["traffic"] if r["included"] and r["service"]==s["code"])
                      for s in bill["services"] if s["kind"]=="symbols"}
            self.assertEqual(symbol_sent,expected)
        self.assertEqual(encoded,jsonable_encoder(self.result))
        cache.put(self.result)
        with self.assertRaises(BillingError):
            cache.get(token)
        with self.assertRaises(BillingError):
            by_client(self.result,"X9")
        with self.assertRaises(BillingError):
            word(self.bill("A1"),self.params,False)

    def test_support_section(self):
        b=self.bill("D4")
        b["services"][-1]["act_section"]="support"
        self.assertEqual(fields(b,self.params)[0]["support_amount_nds"],"960,00")

    def test_no_traffic_no_stale_records(self):
        b=run(self.dsn,self.rules,request("C3",start="2026-08-01",end="2026-08-31"),demo=True)["bills"][0]
        w=book(excel(b,self.params),True)
        self.assertEqual(w.active._pivots[0].cache.recordCount,0)
        self.assertEqual(w["статистика"].max_row,1)
        self.assertEqual(w["двойная подпись"].max_row,1)
        self.assertEqual(w.active["G10"].value,7650)

    def test_special_characters(self):
        b=self.bill("A1")
        b["services"][0]["act_title"]="Пример & <A>"
        b["traffic"][0]["sender"]="=1+1"
        self.assertEqual(fields(b,self.params)[1][0]["vvl_row_title"],"Пример & <A>")
        w=book(excel(b,self.params))
        self.assertEqual(w["статистика"]["B2"].data_type,"s")
