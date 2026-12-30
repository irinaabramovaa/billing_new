"""Однократная локальная разметка присланного приложения (три таблицы)."""
import argparse
from copy import deepcopy
from pathlib import Path
import re
from zipfile import ZipFile

from lxml import etree as ET

from .pricing import BillingError
from .word import W, paragraph_text, tokens_of


def set_cell(cell, name):
    nodes = list(cell.iter(W+"t"))
    if not nodes:
        raise BillingError(f"В ячейке {name} отсутствует текст исходного образца.")
    # Не удаляем tcPr / pPr / rPr и не пересобираем таблицу.
    nodes[0].text = "{{ " + name + " }}"
    for node in nodes[1:]:
        node.text = ""


def prepare(source, destination):
    """Исходный файл сохраняется; назначения ячеек относятся к конкретному образцу."""
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve() or destination.exists():
        raise BillingError("Укажите новое имя файла; исходник не перезаписывается.")
    with ZipFile(source) as src:
        root = ET.fromstring(src.read("word/document.xml"),ET.XMLParser(resolve_entities=False,no_network=True))
        if tokens_of(root):
            raise BillingError("Этот DOCX уже содержит поля шаблона.")
        body = root.find(W+"body")
        tables = body.findall(W+"tbl")
        if len(tables) != 3:
            raise BillingError("Ожидаются ровно три таблицы исходного приложения.")
        cells = [[row.findall(W+"tc") for row in t.findall(W+"tr")] for t in tables]
        if [[len(r) for r in table] for table in cells] != [[6,6,2],[4,6,6,5,4,4,3],[4,4,2]]:
            raise BillingError("Структура таблиц не совпадает с исходным приложением.")
        heading = next((p for p in body.findall(W+"p") if paragraph_text(p).strip().startswith("Приложение")),None)
        references = [p for p in body.findall(W+"p") if "к Акту" in paragraph_text(p) and re.search(r"\d{2}\.\d{2}\.\d{4}",paragraph_text(p))]
        if heading is None or len(references) != 1:
            raise BillingError("Не найдено приложение со ссылкой на акт.")
        # Не уничтожаем форматирование заголовка; служебный маркер станет пустым.
        last = list(heading.iter(W+"t"))[-1]
        last.text = (last.text or "") + "{{ appendix_only }}"
        p = references[0]
        # Дата могла быть разделена на несколько runs.
        date = re.search(r"\d{2}\.\d{2}\.\d{4}",paragraph_text(p)).group()
        nodes = list(p.iter(W+"t"))
        start = paragraph_text(p).index(date)
        end = start + len(date)
        pos=0
        for node in nodes:
            t=node.text or ""
            stop=pos+len(t)
            if pos<end and stop>start:
                node.text=t[:max(0,start-pos)]+("{{ period_end }}" if pos<=start<stop else "")+t[max(0,end-pos):]
            pos=stop
        vvl,mvl,support = cells
        for cell,field in zip(vvl[1],("title","count","units","rate","net","gross")):
            set_cell(cell,"vvl_row_"+field)
        set_cell(vvl[2][1],"vvl_amount_nds")
        # Три смежные строки МВЛ повторяются как один блок на услугу.
        for row,col,field in [(1,1,"title"),(1,3,"count"),(2,3,"sent"),(3,3,"net"),(3,4,"gross")]:
            set_cell(mvl[row][col],"mvl_row_"+field)
        for row,prefix in ((4,"address"),(5,"connection")):
            for i,field in enumerate(("title","net","gross"),1):
                set_cell(mvl[row][i],prefix+"_row_"+field)
        set_cell(mvl[6][2],"summ_nds")
        for cell,field in zip(support[1],("index","title","net","gross")):
            set_cell(cell,"support_row_"+field)
        set_cell(support[2][1],"support_amount_nds")
        with destination.open("xb") as stream, ZipFile(stream,"w") as dst:
            for info in src.infolist():
                data=ET.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True) if info.filename=="word/document.xml" else src.read(info)
                dst.writestr(deepcopy(info),data)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("destination",type=Path)
    args=parser.parse_args()
    try:
        prepare(args.source,args.destination)
    except (BillingError, OSError, ET.XMLSyntaxError) as err:
        parser.error(str(err))
    print(f"Создан шаблон: {args.destination}")


if __name__ == "__main__":
    main()
