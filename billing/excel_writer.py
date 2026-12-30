"""Запись обычных XLSX без промежуточных файлов WorksheetWriter.

В openpyxl 3.1.5 штатный ExcelWriter выгружает каждый лист во временный
XML-файл, очищаемый только при успехе записи. Здесь XML сразу попадает в
ZIP; нет глобального состояния или внешних временных файлов между потоками.
"""
from datetime import datetime, timezone
from zipfile import ZipFile, ZIP_DEFLATED

from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.worksheet._writer import WorksheetWriter
from openpyxl.writer.excel import ExcelWriter

from .operations import checkpoint


class _CancellableWorksheetWriter(WorksheetWriter):
    def write_row(self, xf, row, row_idx):
        checkpoint()
        super().write_row(xf, row, row_idx)


class _DirectExcelWriter(ExcelWriter):
    def write_worksheet(self, ws):
        checkpoint()
        # Повторяем настройку openpyxl 3.1.5: отношения, сводные, рисунки
        # и остальные части пакета ExcelWriter продолжает записывать сам.
        ws._drawing = SpreadsheetDrawing()
        ws._drawing.charts = ws._charts
        ws._drawing.images = ws._images
        # Обычный ZIP-заголовок; чрезмерно большой неподдерживаемый лист
        # отклоняется вместо создания нестандартного для нашей выгрузки member.
        with self._archive.open(ws.path[1:], "w") as member:
            writer = _CancellableWorksheetWriter(ws, out=member)
            try:
                writer.write()
            finally:
                writer.close()
        ws._rels = writer._rels
        self.manifest.append(ws)
        checkpoint()


def save_workbook(book, output):
    """Записываем обычную книгу в ZIP (файловый объект остаётся у вызывающего)."""
    if book.write_only or book.read_only:
        raise ValueError("Для выгрузки нужна обычная книга Excel.")
    book.properties.modified = datetime.now(tz=timezone.utc).replace(tzinfo=None)
    with ZipFile(output, "w", ZIP_DEFLATED, allowZip64=True) as archive:
        _DirectExcelWriter(book, archive).write_data()
