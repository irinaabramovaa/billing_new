"""Обновление сводной таблицы из исходного шаблона Billing (openpyxl 3.1.5)."""
from collections import defaultdict
from datetime import datetime, time

from openpyxl.pivot.cache import SharedItems
from openpyxl.pivot.fields import Index, Missing, Number, Text, DateTimeField
from openpyxl.pivot.record import Record, RecordList
from openpyxl.pivot.table import RowColItem, FieldItem

from .excel_limits import number, text


def refresh_pivot(ws, data):
    pivot, = ws._pivots
    cache = pivot.cache
    counts = defaultdict(lambda: [0, 0])
    for row in data:
        counts[row[6]][0] += row[8]
        counts[row[6]][1] += row[9]
    for key, totals in counts.items():
        text(key)
        for total in totals:
            number(total)
    for i in (0, 1):
        number(sum(v[i] for v in counts.values()))
    labels = sorted(counts)
    indices = {k: i for i, k in enumerate(labels)}
    cache.cacheSource.worksheetSource.ref = f"A1:K{max(2,len(data)+1)}"
    cache.refreshOnLoad = bool(data)
    cache.saveData = True
    cache.refreshedBy = None
    cache.refreshedDate = None
    cache.missingItemsLimit = 0
    for i, field in enumerate(cache.cacheFields):
        if i == 6:
            field.sharedItems = SharedItems(_fields=[Text(v=k) for k in labels], containsString=True)
        elif i == 0:
            field.sharedItems = SharedItems(containsDate=True, containsNonDate=False,
                                            containsString=False, containsSemiMixedTypes=False)
        elif i in (8,9,10):
            field.sharedItems = SharedItems(containsNumber=True, containsInteger=True,
                                            containsString=False, containsSemiMixedTypes=False)
        else:
            field.sharedItems = SharedItems(containsString=True,
                                            containsBlank=any(row[i] is None for row in data))

    def record(row):
        cells = [DateTimeField(v=datetime.combine(row[0],time()))]
        for i, value in enumerate(row[1:11],1):
            if i == 6:
                cells.append(Index(v=indices[value]))
            elif value is None:
                cells.append(Missing())
            elif i >= 8:
                number(value)
                cells.append(Number(v=value))
            else:
                text(str(value))
                cells.append(Text(v=str(value)))
        return Record(_fields=cells)

    cache.records = RecordList(r=[record(r) for r in data])
    cache.recordCount = len(data)
    pivot.pivotFields[6].items = [FieldItem(x=i) for i in range(len(labels))]
    pivot.rowItems = [RowColItem(x=[Index(v=i)]) for i in range(len(labels))]
    pivot.rowItems.append(RowColItem(t="grand",x=[Index(v=0)]))
    end = 6 + len(labels)
    pivot.location.ref = f"A4:C{end}"
    for i, key in enumerate(labels,6):
        ws.cell(i,1,key).data_type = "s"
        for col, n in enumerate(counts[key],2):
            ws.cell(i,col,n)
    ws.cell(end,1,"Общий итог")
    for col in (2,3):
        ws.cell(end,col,sum(v[col-2] for v in counts.values()))
    return end
