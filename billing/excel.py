"""Выгрузка на базе очищенного шаблона Excel из проекта Billing."""
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED

from lxml import etree as ET
from openpyxl import load_workbook
from copy import copy

from .excel_pivot import refresh_pivot
from .excel_limits import number, text, value as check_value
from .excel_writer import save_workbook
from .operations import checkpoint
from .pricing import BillingError, ZERO
from .proration import fixed_days
from .report_data import statistics, STAT_HEADERS, mvl_messages
from .repository import ROOT

CASH = '#,##0.00;[Red](#,##0.00);0.00'
INTEGER = '#,##0'


def literal(cell, value):
    check_value(value)
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def serialize(book, values):
    """Пишем вместе с формулами проверенные результаты для просмотра без пересчёта."""
    source, output = BytesIO(), BytesIO()
    save_workbook(book, source)
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with ZipFile(source) as src, ZipFile(output, "w", ZIP_DEFLATED) as dst:
        for name in src.namelist():
            checkpoint()
            if name not in values:
                # Не разворачиваем XML больших листов целиком только ради копирования.
                with src.open(name) as part, dst.open(name, "w") as target:
                    while chunk := part.read(64 * 1024):
                        checkpoint()
                        target.write(chunk)
                continue
            root = ET.fromstring(src.read(name))
            cache = values[name]
            for formula in root.iter(ns+"f"):
                c = formula.getparent()
                value = cache[c.get("r")]
                number(value)
                node = c.find(ns+"v")
                if node is None:
                    node = ET.SubElement(c, ns+"v")
                node.text = str(value)
            dst.writestr(name, ET.tostring(root, encoding="utf-8"))
    return output.getvalue()


def fill_rows(ws, headers, data):
    if len(data) > 1_048_575 or len(headers) > 16_384:
        raise BillingError("Превышен размер листа Excel. Сократите период.")
    for j, title in enumerate(headers, 1):
        cell = ws.cell(1,j)
        literal(cell,title)
        if j>11 or ws.title != "статистика":
            ws.column_dimensions[cell.column_letter].width=max(16,min(42,len(title)+5))
            cell.font=copy(ws.parent["статистика"]["A1"].font)
    ws.freeze_panes = "A2"
    for i, values in enumerate(data, 2):
        for j, value in enumerate(values, 1):
            if value is not None:
                cell = ws.cell(i,j)
                literal(cell,value)
                if cell.is_date:
                    cell.number_format = "dd.mm.yyyy"


def excel(bill, params):
    wb = load_workbook(ROOT / "templates/invoice.xlsx")
    summary, stats, ref = wb.worksheets
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.calcMode = "auto"
    data = list(statistics(bill))
    fill_rows(stats, STAT_HEADERS, data)
    refresh_pivot(summary,data)
    if "extra" in bill:
        extra = wb.create_sheet("двойная подпись",2)
        fill_rows(extra,bill["extra"]["headers"],bill["extra"]["rows"])
    services = [s for s in bill["services"] if s["kind"] in {"symbols","address","connection"}]
    if not services:
        wb.remove(ref)
        for area in list(summary.merged_cells.ranges):
            if area.min_col >= 5:
                summary.unmerge_cells(str(area))
        summary.delete_cols(5,3)
        return serialize(wb,{})

    values = {}
    def formula(ws, key, expression, value):
        if len(expression) >= 8192:
            raise BillingError(f"Формула {key} превышает ограничение длины в Excel.")
        number(value)
        ws[key] = "=" + expression
        file = f"xl/worksheets/sheet{wb.index(ws)+1}.xml"
        values.setdefault(file,{})[key]=value

    ref["A1"]=f"Курс USD ({params['end']:%d.%m.%Y})"
    literal(ref["B1"], params["usd_rate"])
    ref["B2"]=1000000
    ref.column_dimensions["A"].width=30
    ref.column_dimensions["B"].width=23
    stats.column_dimensions["K"].width=23
    # На справочном листе остаются только три ставки исходной формы.
    rate_cells = {}
    def standard(s):
        return s.get("calculation", {}).get("id") in (None, "tiered", "fixed")

    for kind, cell in {"symbols":"C5", "connection":"C6", "address":"C7"}.items():
        rates = set()
        for s in services:
            if s["kind"] != kind:
                continue
            if not standard(s):
                rates.clear()
                break
            prices = ([z["unit_price"] for z in s["zones"]] if kind == "symbols"
                      else [s["parts"][0]["price"]])
            rates.update((price, s["currency"]) for price in prices)
        if len(rates) == 1:
            price, currency = rates.pop()
            literal(ref[cell], price)
            if currency == "RUB":
                ref[cell].number_format = CASH+' "₽"'
            rate_cells[kind] = f"'справочное'!{cell}"
        else:
            ref[cell] = None

    addresses = [s for s in services if s["kind"] == "symbols"]
    formula(summary,"G4","SUM('статистика'!K:K)",sum(s["volume"] for s in addresses))
    formula(summary,"G5", """SUMIF('статистика'!K:K,">0",'статистика'!I:I)""",
            sum(mvl_messages(bill,s["code"]) for s in addresses))

    # Округление выполняется до сложения, независимо по каждому адресу.
    packets = {}
    last = max(2, len(data)+1)
    for s in addresses:
        if not standard(s):
            number(s["units"])
            packets[s["code"]] = str(s["units"])
            continue
        volume = "G4"
        if len(addresses) > 1:
            key = (s["gateway"].replace("~","~~").replace("*","~*")
                   .replace("?","~?").replace('"','""'))
            text("=" + key, limit=255)
            volume = (f"""SUMIF('статистика'!$D$2:$D${last},"={key}","""
                      f"'статистика'!$K$2:$K${last})")
        packets[s["code"]] = f"ROUNDUP({volume}/'справочное'!$B$2,0)"
    formula(summary,"G7","+".join(packets.values()) or "0",sum(s["units"] for s in addresses))

    def charge(s):
        if not standard(s):
            # Стандартные формулы Excel не описывают произвольный модуль.
            number(s["amount"])
            return format(s["amount"], "f")
        kind = s["kind"]
        fx = "*'справочное'!$B$1" if s["currency"] == "USD" else ""
        if kind != "symbols":
            number(s["parts"][0]["price"])
            price = rate_cells.get(kind, format(s["parts"][0]["price"], "f"))
            days, month_days = fixed_days(s["first"], s["last"], params["start"], params["end"])
            # Ставка в справочнике остаётся месячной. Сначала пропорция
            # по сроку именно этой услуги, затем округление до копеек.
            fraction = "" if days == month_days else f"*{days}/{month_days}"
            return f"ROUND({price}{fx}{fraction},2)"
        units = "G7" if len(addresses) == 1 else packets[s["code"]]
        tiers = []
        for zone in s["zones"]:
            lo, hi = zone["from_units"], zone["to_units"]
            number(lo-1)
            if hi is not None:
                number(hi)
            number(zone["unit_price"])
            price = rate_cells.get(kind, format(zone["unit_price"], "f"))
            top = f"MIN({units},{hi})" if hi is not None else units
            qty = f"MAX(0,{top}-{lo-1})" if lo > 1 else top
            tiers.append(f"ROUND({qty}*{price}{fx},2)")
        amount = "+".join(tiers)
        if s["minimum"]:
            number(s["minimum"])
            amount = f"MAX(ROUND({s['minimum']:f}{fx},2),{amount})"
        return amount

    for cell, kind in [("G6","symbols"),("G8","address"),("G9","connection")]:
        group = [s for s in services if s["kind"] == kind]
        expression = "+".join(charge(s) for s in group) or "0"
        formula(summary,cell,expression,sum((s["amount"] for s in group),ZERO))

    formula(summary,"G10","SUM(G6,G8:G9)",sum(s["amount"] for s in services))
    return serialize(wb, values)
