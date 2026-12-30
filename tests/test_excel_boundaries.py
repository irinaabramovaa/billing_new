"""Данные, формулы, pivot и Excel-акт должны отказывать вместо потери точности."""
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from lxml import etree as ET
from openpyxl import Workbook, load_workbook

from billing.demo import ROOT, sandbox
from billing.engine import run
from billing.export_storage import ExportStorage
from billing.excel import excel, literal, serialize
from billing.excel_act import excel_act, write_box
from billing.excel_limits import number
from billing.models import profiles
from billing.pricing import BillingError
from billing.report_data import by_client
from billing.repository import transaction
from billing.web import create_app
from billing.word import W
from tests.test_calculation import request
from tests.test_excel_temp import appendix


class ExcelLiteralBoundaries(TestCase):
    def test_numeric_safe_roundtrip_and_reject_loss(self):
        for v in (999_999_999_999_999, Decimal("9999999999999.99"), Decimal("92.123456"),
                  Decimal("0.000000001"), Decimal("0.100000000000000000"), 0):
            with self.subTest(value=v):
                wb = Workbook()
                literal(wb.active["A1"], v)
                actual = load_workbook(BytesIO(serialize(wb, {}))).active["A1"].value
                self.assertEqual(Decimal(str(actual)), Decimal(v))
        for v in (1_000_000_000_000_000, Decimal("12345678901234.56"),
                  Decimal("901234559999997.30"), Decimal("0.1234567890123456"),
                  Decimal("NaN"), Decimal("Infinity"), Decimal("1E-309")):
            with self.subTest(value=v), self.assertRaisesRegex(BillingError, "Excel"):
                number(v)

    def test_text_boundary_preserves_exact_content(self):
        for value in ("=" + "а" * 32766, "🙂" * 16383 + "а"):
            with self.subTest(length=len(value)):
                wb = Workbook()
                literal(wb.active["A1"], value)
                cell = load_workbook(BytesIO(serialize(wb, {}))).active["A1"]
                self.assertEqual(cell.value, value)
                self.assertEqual(cell.data_type, "s")
        for value in ("а" * 32768, "🙂" * 16384, "а\x00", "а\ud800", "\n" * 254):
            with self.assertRaisesRegex(BillingError, "Excel"):
                literal(Workbook().active["A1"], value)

    def test_binary_and_unsupported_cell_values_are_rejected_before_assignment(self):
        for value in (b"=1+1", b"a"*32768, bytearray(b"=1+1"), memoryview(b"=1+1"),
                      ["a"], {"a": 1}, object()):
            cell = Workbook().active["A1"]
            cell.value = "Исходное значение"
            with self.subTest(value_type=type(value).__name__), self.assertRaisesRegex(BillingError, "тип данных для Excel"):
                literal(cell, value)
            self.assertEqual(cell.value, "Исходное значение")
            self.assertEqual(cell.data_type, "s")
        # Штатные даты, время, длительности, логическое значение и пустая
        # ячейка по-прежнему проходят обычную запись XLSX.
        book = Workbook()
        for row, value in enumerate((date(2026, 6, 1), datetime(2026, 6, 1, 15, 30),
                                     time(15, 30), timedelta(hours=2), True, None), 1):
            literal(book.active.cell(row, 1), value)
        loaded = load_workbook(BytesIO(serialize(book, {}))).active
        self.assertEqual([loaded.cell(r, 1).value for r in range(1, 7)],
                         [datetime(2026, 6, 1), datetime(2026, 6, 1, 15, 30),
                          time(15, 30), timedelta(hours=2), True, None])

    def test_formula_cache_checked_even_in_direct_serialize(self):
        wb = Workbook()
        wb.active["A1"] = "=1+2"
        with self.assertRaisesRegex(BillingError, "точность Excel"):
            serialize(wb, {"xl/worksheets/sheet1.xml": {"A1": Decimal("901234559999997.30")}})
        xl = serialize(wb, {"xl/worksheets/sheet1.xml": {"A1": Decimal("9999999999999.99")}})
        self.assertEqual(Decimal(str(load_workbook(BytesIO(xl), data_only=True).active["A1"].value)),
                         Decimal("9999999999999.99"))

    def test_excel_act_numeric_and_text_limits(self):
        root = appendix()
        body = root.find(W+"body")
        table = ET.SubElement(body, W+"tbl")
        grid = ET.SubElement(table, W+"tblGrid")
        for _ in range(2):
            ET.SubElement(grid, W+"gridCol")
        values = (("Услуга", "Сумма"), ("Тест", "9 999 999 999 999,99"))
        for row in values:
            tr = ET.SubElement(table, W+"tr")
            for val in row:
                p = ET.SubElement(ET.SubElement(tr, W+"tc"), W+"p")
                ET.SubElement(ET.SubElement(p, W+"r"), W+"t").text = val
        with patch("billing.excel_act.template_document", return_value=root):
            content = excel_act({}, {}, template=b"synthetic")
            cell = load_workbook(BytesIO(content)).active["G3"]
            self.assertEqual(Decimal(str(cell.value)), Decimal("9999999999999.99"))
            root.findall(".//"+W+"t")[-1].text = "901 234 559 999 997,30"
            with self.assertRaisesRegex(BillingError, "точность Excel"):
                excel_act({}, {}, template=b"synthetic")
            root.findall(".//"+W+"t")[-1].text = "а" * 32768
            with self.assertRaisesRegex(BillingError, "длину Excel"):
                excel_act({}, {}, template=b"synthetic")
        with self.assertRaisesRegex(BillingError, "высоту строки Excel"):
            write_box(Workbook().active, 1, 1, 2, "а"*2000)


class ExcelDetailBoundaries(TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = cls.enterClassContext(sandbox())
        rules = profiles(ROOT/"profiles.demo.json")
        cls.result = run(dsn, rules, request(*rules), demo=True)
        cls.params = cls.result["request"]

    def bill(self, code="A1"):
        return deepcopy(by_client(self.result, code))

    def test_detail_and_pivot_preserve_max_safe_count(self):
        b = self.bill()
        b["traffic"] = [dict(b["traffic"][0], paid=999_999_999_999_999, written=999_999_999_999_999)]
        book = load_workbook(BytesIO(excel(b, self.params)), data_only=True)
        self.assertEqual(book["статистика"]["I2"].value, 999_999_999_999_999)
        self.assertEqual(book.active["B7"].value, 999_999_999_999_999)
        self.assertEqual(book.active._pivots[0].cache.records.r[0]._fields[8].v,
                         999_999_999_999_999)

    def test_unsafe_traffic_and_pivot_category_or_grand_total(self):
        for field in ("paid", "written", "symbols"):
            b = self.bill()
            b["traffic"][0][field] = 1_000_000_000_000_001
            with self.subTest(field=field), self.assertRaisesRegex(BillingError, "точность Excel"):
                excel(b, self.params)
        for same_label in (True, False):
            b = self.bill()
            row = dict(b["traffic"][0], paid=500_000_000_000_000)
            b["traffic"] = [row, dict(row, smi=row["smi"] if same_label else "ZZ")]
            with self.subTest(same_label=same_label), self.assertRaisesRegex(BillingError, "точность Excel"):
                excel(b, self.params)

    def test_unsafe_text_in_detail_or_extra(self):
        for field in ("sender", "smi"):
            b = self.bill()
            b["traffic"][0][field] = "а"*32768
            with self.subTest(field=field), self.assertRaisesRegex(BillingError, "длину Excel"):
                excel(b, self.params)
        for invalid in ("🙂"*16384, 1_000_000_000_000_001, b"=1+1", b"a"*32768,
                        bytearray(b"=1+1"), memoryview(b"=1+1"), ["unsupported"]):
            b = self.bill("C3")
            b["extra"] = dict(headers=["Значение"], rows=[[invalid]])
            with self.assertRaisesRegex(BillingError, "Excel"):
                excel(b, self.params)

    def test_mvl_formula_literals_and_aggregates_checked(self):
        # Два отличающихся тарифа → ставка встроена прямо в формулу.
        b = self.bill("C3")
        s = next(s for s in b["services"] if s["kind"] == "address")
        s["parts"][0]["price"] = Decimal("15.123456789012345")
        with self.assertRaisesRegex(BillingError, "точность Excel"):
            excel(b, self.params)
        b = self.bill("C3")
        s = next(s for s in b["services"] if s["kind"] == "symbols")
        s["zones"][0]["to_units"] = 1_000_000_000_000_001
        with self.assertRaisesRegex(BillingError, "точность Excel"):
            excel(b, self.params)
        for field in ("volume", "units", "amount"):
            b = self.bill("C3")
            candidates = [s for s in b["services"] if s["kind"] == "symbols"]
            for s in candidates:
                s[field] = 500_000_000_000_000
            with self.subTest(field=field), self.assertRaisesRegex(BillingError, "точность Excel"):
                excel(b, self.params)
        b = self.bill("C3")
        params = dict(self.params, usd_rate=Decimal("90.123456789012345"))
        with self.assertRaisesRegex(BillingError, "точность Excel"):
            excel(b, params)

    def test_api_refuses_partial_xlsx_and_zip_with_unsafe_count(self):
        with sandbox() as dsn:
            with transaction(dsn, write=True) as cur:
                cur.execute("""UPDATE billing.stat_enriched
                    SET paid_count_resolved = 1000000000000001
                    WHERE payer_resolved = 'TEST Авиа (A1)' AND received_date = '2026-06-01'""")
            storage = ExportStorage()
            rules = profiles(ROOT/"profiles.demo.json")
            with TestClient(create_app(dsn, rules, True, export_storage=storage),
                            base_url="http://localhost") as client:
                calc = client.post("/api/calculate", json=request("A1").model_dump(mode="json"))
                self.assertEqual(calc.status_code, 200, calc.text)
                token = calc.json()["snapshot"]
                for output in ("xlsx", "zip"):
                    response = client.post("/api/export", json=dict(snapshot=token, format=output, client="A1"))
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn("точность Excel", response.json()["error"])
                    self.assertNotIn("content-disposition", response.headers)
                    self.assertEqual(storage.in_use(), (0, 0))
