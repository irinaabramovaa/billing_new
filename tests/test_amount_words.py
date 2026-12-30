"""Independent checks of rubles in words in synthetic two-page demo acts."""
from decimal import Decimal as D, localcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from lxml import etree as ET
from openpyxl import load_workbook

from billing.demo import ROOT, sandbox
from billing.models import profiles
from billing.money_words import amount_words
from billing.pricing import BillingError
from billing.web import create_app
from billing.word import W, paragraph_text


class AmountWords(TestCase):
    def test_ruble_declension(self):
        expected = {
            "0": "Ноль рублей", "1": "Один рубль", "2": "Два рубля",
            "3": "Три рубля", "4": "Четыре рубля", "5": "Пять рублей",
            "11": "Одиннадцать рублей", "12": "Двенадцать рублей",
            "13": "Тринадцать рублей", "14": "Четырнадцать рублей",
            "21": "Двадцать один рубль", "22": "Двадцать два рубля",
            "25": "Двадцать пять рублей", "101": "Сто один рубль",
            "112": "Сто двенадцать рублей", "124": "Сто двадцать четыре рубля",
        }
        for amount, words in expected.items():
            with self.subTest(amount=amount):
                self.assertEqual(amount_words(D(amount)), words + " 00 копеек")

    def test_thousands_use_feminine_forms(self):
        expected = {
            "1000": "Одна тысяча рублей", "2000": "Две тысячи рублей",
            "3000": "Три тысячи рублей", "4000": "Четыре тысячи рублей",
            "5000": "Пять тысяч рублей", "11000": "Одиннадцать тысяч рублей",
            "12000": "Двенадцать тысяч рублей", "13000": "Тринадцать тысяч рублей",
            "14000": "Четырнадцать тысяч рублей", "21000": "Двадцать одна тысяча рублей",
            "22000": "Двадцать две тысячи рублей", "25000": "Двадцать пять тысяч рублей",
            "1001": "Одна тысяча один рубль", "1002": "Одна тысяча два рубля",
        }
        for amount, words in expected.items():
            with self.subTest(amount=amount):
                self.assertEqual(amount_words(D(amount)), words + " 00 копеек")

    def test_large_numbers_and_skipped_zero_groups(self):
        cases = {
            "1000001.00": "Один миллион один рубль 00 копеек",
            "2000000.00": "Два миллиона рублей 00 копеек",
            "11000000.00": "Одиннадцать миллионов рублей 00 копеек",
            "1000000000.00": "Один миллиард рублей 00 копеек",
            "1E33": "Один дециллион рублей 00 копеек",
            "1234567890123.45": ("Один триллион двести тридцать четыре миллиарда пятьсот шестьдесят семь "
                                  "миллионов восемьсот девяносто тысяч сто двадцать три рубля 45 копеек"),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(amount_words(D(value)), expected)

    def test_kopeck_declension_and_negative_zero(self):
        for fraction, word in (("00", "копеек"), ("01", "копейка"), ("02", "копейки"),
                               ("04", "копейки"), ("05", "копеек"), ("11", "копеек"),
                               ("12", "копеек"), ("13", "копеек"), ("14", "копеек"),
                               ("21", "копейка"), ("22", "копейки"), ("25", "копеек")):
            with self.subTest(fraction=fraction):
                self.assertEqual(amount_words(D("0." + fraction)), f"Ноль рублей {fraction} {word}")
        self.assertEqual(amount_words(D("-0.00")), "Ноль рублей 00 копеек")

    def test_already_exact_decimal_is_not_rounded_again(self):
        self.assertEqual(amount_words(D("16644.000")), "Шестнадцать тысяч шестьсот сорок четыре рубля 00 копеек")
        self.assertEqual(amount_words(D("1.0100")), "Один рубль 01 копейка")
        for value in ("1.001", "1.005", "1.009", "NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value):
                with self.assertRaises(BillingError):
                    amount_words(D(value))

    def test_exact_input_under_low_decimal_precision_and_supported_range(self):
        with localcontext() as ctx:
            ctx.prec = 5
            self.assertEqual(amount_words(D("1234567890123.45")),
                             "Один триллион двести тридцать четыре миллиарда пятьсот шестьдесят семь "
                             "миллионов восемьсот девяносто тысяч сто двадцать три рубля 45 копеек")
        self.assertEqual(amount_words(D("-1234.21")),
                         "Минус одна тысяча двести тридцать четыре рубля 21 копейка")
        for value in (D("1E36"), D("-1E36"), 1.01, "1.01"):
            with self.subTest(value=value):
                with self.assertRaises(BillingError):
                    amount_words(value)


A1_WORDS = "Шестнадцать тысяч шестьсот сорок четыре рубля 00 копеек"
C3_WORDS = "Шестьдесят шесть тысяч восемьсот десять рублей 00 копеек"


def fixture(path, prefixes):
    """Minimal non-client Word package: static table and explicit page break before appendix."""
    root = ET.Element(W + "document", nsmap={"w": W[1:-1]})
    body = ET.SubElement(root, W + "body")

    def paragraph(parent, *texts):
        p = ET.SubElement(parent, W + "p")
        for text in texts:
            ET.SubElement(ET.SubElement(p, W + "r"), W + "t").text = text
        return p

    def table(columns, rows):
        tbl = ET.SubElement(body, W + "tbl")
        grid = ET.SubElement(tbl, W + "tblGrid")
        for _ in range(columns):
            ET.SubElement(grid, W + "gridCol", {W + "w": "1500"})
        for values in rows:
            tr = ET.SubElement(tbl, W + "tr")
            for value in values:
                paragraph(ET.SubElement(tr, W + "tc"), *(value if isinstance(value, tuple) else (value,)))

    # The new token is split across different Word runs in a normal (non-repeating) cell.
    paragraph(body, "Акт {{period_start}} — {{period_end}}")
    paragraph(body, "{{total_rub}} рублей {{total_kop}} коп., НДС {{vat_percent}}%")
    table(2, [("Сумма с НДС прописью", ("{{ total_", "amount_words }}")),
              ("Сумма с НДС", "{{total_amount_nds}}"),
              ("Без НДС", "{{total_amount}}"), ("НДС", "{{vat_amount}}")])
    page_break = ET.SubElement(body, W + "p")
    ET.SubElement(ET.SubElement(page_break, W + "r"), W + "br", {W + "type": "page"})
    paragraph(body, "Приложение {{period_end}}")
    for prefix in prefixes:
        table(4, [("Услуга", "Количество", "Без НДС", "С НДС"),
                  tuple("{{" + prefix + "_row_" + key + "}}" for key in ("title", "count", "net", "gross"))])
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", ET.tostring(root, encoding="UTF-8"))


def table_rows(table):
    return [[paragraph_text(cell) for cell in row.findall(W + "tc")] for row in table.findall(W + "tr")]


class AmountWordsAPI(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = cls.enterClassContext(sandbox())

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fixtures = {"A1": ["vvl"], "B2": ["vvl"], "C3": ["vvl", "mvl", "address", "connection"]}
        for code, prefixes in fixtures.items():
            fixture(root / "templates" / "demo" / code / "invoice.docx", prefixes)
        self.enterContext(patch("billing.word.ROOT", root))
        rules = profiles(ROOT / "profiles.demo.json")
        rules["B2"] = rules["B2"].model_copy(update={"act_format": "xlsx"})
        app = create_app(self.dsn, rules, True)
        self.client = self.enterContext(TestClient(app, base_url="http://localhost"))

    def calculate(self, *codes):
        r = self.client.post("/api/calculate", json={"start": "2026-06-01", "end": "2026-06-30",
                              "clients": list(codes), "usd_rate": "90", "vat_percent": "20"})
        self.assertEqual(r.status_code, 200)
        result = r.json()
        for bill in result["bills"]:
            self.assertTrue(bill["act_available"], bill["act_error"])
        return result

    def export(self, result, code):
        r = self.client.post("/api/export", json={"snapshot": result["snapshot"], "format": "act", "client": code})
        self.assertEqual(r.status_code, 200)
        return r

    def test_docx_static_table_on_other_page_and_financial_totals(self):
        result = self.calculate("A1", "C3")
        bills = {b["client"]["code"]: b for b in result["bills"]}
        self.assertEqual((D(result["net"]), D(result["total"])), (69545, 83454))
        expected = {
            "A1": (13870, 2774, 16644, A1_WORDS, "13 870,00", "2 774,00", "16 644,00"),
            "C3": (55675, 11135, 66810, C3_WORDS, "55 675,00", "11 135,00", "66 810,00"),
        }
        for code, (net, tax, gross, words, net_text, tax_text, gross_text) in expected.items():
            with self.subTest(client=code):
                bill = bills[code]
                self.assertEqual(tuple(D(bill[k]) for k in ("net", "vat", "total")), (net, tax, gross))
                self.assertEqual(sum(D(line["amount"]) for line in bill["lines"]), net)
                r = self.export(result, code)
                self.assertIn("wordprocessingml", r.headers["content-type"])
                with ZipFile(BytesIO(r.content)) as z:
                    self.assertIsNone(z.testzip())
                    root = ET.fromstring(z.read("word/document.xml"))
                body = root.find(W + "body")
                text = paragraph_text(root)
                self.assertIn("01.06.2026 — 30.06.2026", text)
                self.assertIn(gross_text.split(",")[0] + " рублей 00 коп., НДС 20%", text)
                self.assertNotIn("{{", text)
                tables = body.findall(W + "tbl")
                self.assertEqual(table_rows(tables[0]), [["Сумма с НДС прописью", words],
                                 ["Сумма с НДС", gross_text], ["Без НДС", net_text], ["НДС", tax_text]])
                positions = list(body)
                page_break = next(node for node in positions if any(br.get(W + "type") == "page" for br in node.iter(W + "br")))
                self.assertLess(positions.index(tables[0]), positions.index(page_break))
                self.assertLess(positions.index(page_break), positions.index(tables[1]))
                if code == "A1":
                    self.assertEqual(len(tables), 2)
                    self.assertEqual(table_rows(tables[1])[1:][0][1:], ["143 000", net_text, gross_text])
                    self.assertEqual(len(table_rows(tables[1])), 2)
                else:
                    self.assertEqual([len(table_rows(t)) - 1 for t in tables[1:]], [3, 2, 2, 1])
                    charges = [[row[2:] for row in table_rows(t)[1:]] for t in tables[1:]]
                    self.assertEqual(charges, [
                        [["10 000,00", "12 000,00"], ["2 015,00", "2 418,00"], ["910,00", "1 092,00"]],
                        [["21 600,00", "25 920,00"], ["13 500,00", "16 200,00"]],
                        [["1 350,00", "1 620,00"], ["1 800,00", "2 160,00"]],
                        [["4 500,00", "5 400,00"]],
                    ])

    def test_same_token_in_xlsx_act_not_affecting_appendix(self):
        result = self.calculate("B2")
        self.assertEqual((D(result["net"]), D(result["total"])), (13870, 16644))
        r = self.export(result, "B2")
        self.assertIn("spreadsheetml", r.headers["content-type"])
        wb = load_workbook(BytesIO(r.content), data_only=True)
        self.assertEqual(wb.sheetnames, ["Акт", "Приложение"])
        values = [cell.value for row in wb["Акт"] for cell in row]
        self.assertIn(A1_WORDS, values)
        self.assertIn("16 644,00", values)
        self.assertIn("13 870,00", values)
        self.assertIn("2 774,00", values)
        appendix = [cell.value for row in wb["Приложение"] for cell in row]
        self.assertIn(143000, appendix)
        self.assertIn(13870, appendix)
        self.assertIn(16644, appendix)
        self.assertFalse(any("{{" in str(value) for value in values + appendix))
