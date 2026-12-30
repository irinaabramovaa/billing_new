"""Регрессии прямой записи XLSX, без рабочей БД и клиентских шаблонов."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree as ET
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.worksheet._writer import ALL_TEMP_FILES, WorksheetWriter
from openpyxl.worksheet.table import Table

from billing.excel import serialize
from billing.excel_act import excel_act
from billing.excel_writer import save_workbook
from billing.operations import Expired
from billing.word import W


def workbook(label="Синтетика"):
    book = Workbook()
    book.properties.created = datetime(2026, 6, 1)
    ws = book.active
    ws.append(["Тип", "Число"])
    ws.append([label, 11])
    ws.append(["Вторая строка", 13])
    ws["B4"] = "=SUM(B2:B3)"
    ws["A2"].comment = Comment("Учебный комментарий", "Тест")
    ws["A3"].hyperlink = "#A1"
    ws.add_table(Table(displayName="Demo", ref="A1:B3"))
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    ws.add_chart(chart, "D1")
    ws.merge_cells("D10:E10")
    ws["D10"] = "Объединённая ячейка"
    ws.print_area = "A1:E10"
    book.create_sheet("Другой лист")["A1"] = label
    return book


def appendix():
    root = ET.Element(W+"document")
    body = ET.SubElement(root, W+"body")
    p = ET.SubElement(body, W+"p")
    ET.SubElement(ET.SubElement(p, W+"r"), W+"t").text = "Приложение"
    return root


class ExcelTempTests(TestCase):
    def test_direct_zip_matches_stock_openpyxl_parts(self):
        """Сохраняются стили, формулы, таблицы, комментарии, связи и рисунки."""
        base, direct = BytesIO(), BytesIO()
        workbook().save(base)
        before = list(ALL_TEMP_FILES)
        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")):
            save_workbook(workbook(), direct)
        self.assertEqual(list(ALL_TEMP_FILES), before)
        with ZipFile(base) as expected, ZipFile(direct) as actual:
            self.assertIsNone(actual.testzip())
            self.assertEqual(set(actual.namelist()), set(expected.namelist()))
            for name in expected.namelist():
                with self.subTest(part=name):
                    if name == "docProps/core.xml":
                        # Сохранение обновляет дату modified, как штатный save_workbook.
                        left, right = ET.fromstring(expected.read(name)), ET.fromstring(actual.read(name))
                        for root in (left, right):
                            root.find("{http://purl.org/dc/terms/}modified").text = "modified"
                        self.assertEqual(ET.tostring(left), ET.tostring(right))
                    else:
                        self.assertEqual(actual.read(name), expected.read(name))
        self.assertEqual(load_workbook(direct).active["B4"].value, "=SUM(B2:B3)")

    def test_cached_formula_and_excel_act_use_no_worksheet_temp(self):
        before = list(ALL_TEMP_FILES)
        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")):
            data = serialize(workbook(), {"xl/worksheets/sheet1.xml": {"B4": Decimal(24)}})
            with patch("billing.excel_act.template_document", return_value=appendix()):
                act = excel_act({}, {}, template=b"synthetic")
        self.assertEqual(list(ALL_TEMP_FILES), before)
        self.assertEqual(load_workbook(BytesIO(data), data_only=True).active["B4"].value, 24)
        self.assertEqual(load_workbook(BytesIO(data)).active["B4"].value, "=SUM(B2:B3)")
        self.assertEqual(load_workbook(BytesIO(act)).active["A1"].value, "Приложение")

    def test_writer_failure_closes_zip_member_without_leaking_xml(self):
        before = list(ALL_TEMP_FILES)
        target = BytesIO()
        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")), \
             patch.object(WorksheetWriter, "write_rows", side_effect=OSError("synthetic write failure")):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                save_workbook(workbook(), target)
        self.assertEqual(list(ALL_TEMP_FILES), before)
        # В файле незавершённая книга, но дескриптор ZIP корректно закрыт;
        # вызывающий обработчик удаляет/отбрасывает частичный результат.
        self.assertFalse(target.closed)
        with ZipFile(target) as partial:
            self.assertIsNone(partial.testzip())
            self.assertNotIn("[Content_Types].xml", partial.namelist())
        # Ошибка не оставляет глобального состояния для следующей выгрузки.
        good = BytesIO()
        save_workbook(workbook(), good)
        self.assertEqual(load_workbook(good).active["B2"].value, 11)

    def test_cancel_during_worksheet_write_and_zip_copy(self):
        before = list(ALL_TEMP_FILES)
        target = BytesIO()
        # Первая проверка до листа, вторая при первой строке, отмена при второй.
        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")), \
             patch("billing.excel_writer.checkpoint", side_effect=[None, None, Expired]):
            with self.assertRaises(Expired):
                save_workbook(workbook(), target)
        self.assertEqual(list(ALL_TEMP_FILES), before)
        with ZipFile(target) as partial:
            self.assertIsNone(partial.testzip())
        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")), \
             patch("billing.excel.checkpoint", side_effect=[None, Expired]):
            with self.assertRaises(Expired):
                serialize(workbook(), {})
        self.assertEqual(list(ALL_TEMP_FILES), before)

    def test_parallel_books_keep_own_data_and_no_global_temp(self):
        labels = ("Проверка A", "Проверка B")
        before = list(ALL_TEMP_FILES)

        def render(label):
            target = BytesIO()
            save_workbook(workbook(label), target)
            return load_workbook(target).active["A2"].value

        with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("temporary XML")):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(tuple(pool.map(render, labels)), labels)
        self.assertEqual(list(ALL_TEMP_FILES), before)
