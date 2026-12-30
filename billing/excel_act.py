"""Печатный акт из заполненного клиентского шаблона, отдельно от детализации."""
from decimal import Decimal
from io import BytesIO
import re
from textwrap import wrap

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins

from .excel import literal, CASH, INTEGER
from .excel_writer import save_workbook
from .pricing import BillingError
from .word import W, paragraph_text, read_template, template_document


def _column_grid(table):
    cols = len(table.findall(f"{W}tblGrid/{W}gridCol"))
    grid = {2: [6, 6], 4: [1, 5, 3, 3], 5: [1, 4, 2, 2, 3], 6: [1, 2, 3, 2, 2, 2]}.get(cols)
    if grid is None:
        raise BillingError("В Excel-акте не поддерживается эта сетка таблицы клиентского шаблона.")
    return grid


def _is_appendix(text):
    return re.match(r"^Приложение\b", text.strip()) is not None


def check_excel_layout(root):
    """Проверка применимости формы клиента без создания книги Excel."""
    body = root.find(W+"body")
    if body is None or not any(_is_appendix(paragraph_text(p)) for p in body.findall(W+"p")):
        raise BillingError("В клиентском шаблоне не найден заголовок приложения.")
    for table in body.findall(W+"tbl"):
        _column_grid(table)


def setup(ws):
    ws.sheet_view.showGridLines = False
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = "portrait"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = ws.page_setup.fitToHeight = 1
    ws.page_margins = PageMargins(left=.65,right=.45,top=.55,bottom=.55,header=.2,footer=.2)
    ws.print_options.horizontalCentered = True
    for i in range(1,13):
        ws.column_dimensions[get_column_letter(i)].width = 9.5


def write_box(ws,row,start,end,text,*,bold=False,align="left",grid=False,number=False,height=1):
    cell=ws.cell(row,start)
    if number and re.fullmatch(r"\d[\d \u00a0]*(?:,\d{2})?",text):
        literal(cell, Decimal(text.replace(" ","").replace("\u00a0","").replace(",",".")))
        cell.number_format=CASH if "," in text else INTEGER
    else:
        literal(cell,text)
    cell.font=Font(name="Times New Roman", size=11 if grid else 12, bold=bold)
    cell.alignment=Alignment(wrap_text=True, horizontal=align, vertical="center")
    if grid:
        edge=Side(style="thin",color="000000")
        cell.border=Border(left=edge,right=edge,top=edge,bottom=edge)
    if start!=end or height>1:
        ws.merge_cells(start_row=row,end_row=row+height-1,start_column=start,end_column=end)
    lines=sum(max(1,len(wrap(part, max(5,(end-start+1)*9-2)))) for part in text.split("\n"))
    row_height = (lines*17+10)/height
    if row_height > 409.5:
        raise BillingError("Текст акта превышает высоту строки Excel.")
    return row_height


def write_table(ws,node,row,appendix):
    grid = _column_grid(node)
    groups=[]
    pending={}
    rows=node.findall(W+"tr")
    for pos,tr in enumerate(rows):
        offset=0
        for tc in tr.findall(W+"tc"):
            span=tc.find(f"{W}tcPr/{W}gridSpan")
            width=int(span.get(W+"val")) if span is not None else 1
            merge=tc.find(f"{W}tcPr/{W}vMerge")
            if merge is not None and merge.get(W+"val","continue")=="continue":
                pending[offset]["height"]+=1
            else:
                value="\n".join(paragraph_text(p) for p in tc.findall(W+"p")).strip()
                item=dict(row=row+pos,start=1+sum(grid[:offset]),end=sum(grid[:offset+width]),
                          text=value,height=1)
                groups.append(item)
                pending[offset]=item
            offset+=width
        ws.row_dimensions[row+pos].height=32 if appendix else 78
    for g in groups:
        r=g["row"]
        header=appendix and r==row
        total=appendix and r==row+len(rows)-1
        h=write_box(ws,**g,bold=header or total,grid=appendix,
                    align="left" if not appendix or (g["start"]==2 and not header) else "center",
                    number=appendix and not header)
        ws.row_dimensions[r].height=max(ws.row_dimensions[r].height,h)
    return row+len(rows)+1


def excel_act(bill, params, demo=False, *, template=None):
    if template is None:
        template = read_template(bill["client"]["code"], demo)
    root = template_document(bill, params, template, render=True)
    check_excel_layout(root)
    wb=Workbook()
    ws=wb.active
    ws.title="Акт"
    setup(ws)
    row=1
    appendix=False
    for node in root.find(W+"body"):
        if node.tag==W+"tbl":
            row=write_table(ws,node,row,appendix)
        elif node.tag==W+"p":
            text=re.sub(r"[ \t]{2,}"," ",paragraph_text(node)).strip()
            if not text:
                continue
            if _is_appendix(text) and not appendix:
                if row == 1:  # исходник содержит только приложение
                    ws.title="Приложение"
                else:
                    ws.print_area=f"A1:L{row-1}"
                    ws=wb.create_sheet("Приложение")
                    setup(ws)
                row=1
                appendix=True
            if text.startswith("г. Москва "):
                write_box(ws,row,1,6,"г. Москва")
                h=write_box(ws,row,7,12,text[len("г. Москва "):],align="right")
            else:
                heading=row<=2 or text.startswith("Подписи")
                alignment="right" if appendix else "center" if heading else "left"
                h=write_box(ws,row,1,12,text,bold=(heading and row!=2) or (not appendix and row==2),
                            align=alignment)
            ws.row_dimensions[row].height=h
            row+=1
    if not appendix:
        raise BillingError("В клиентском шаблоне не найден заголовок приложения.")
    ws.print_area=f"A1:L{row-1}"
    output=BytesIO()
    save_workbook(wb, output)
    return output.getvalue()
