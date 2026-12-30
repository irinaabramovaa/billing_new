"""Заполнение копии клиентского DOCX без переоформления исходных таблиц."""
from copy import deepcopy
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile, BadZipFile

from lxml import etree as ET

from .pricing import BillingError, ZERO
from .money_words import amount_words
from .report_data import act_data
ROOT = Path(__file__).resolve().parents[1]

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
TOKEN = re.compile(r"\{\{\s*([a-zA-Z_]\w*)\s*\}\}|\$\{\s*([a-zA-Z_]\w*)\s*\}")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()


def number(value, digits=2):
    return f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")


def rate_number(value):
    if value is None:
        return "—"
    whole, _, fraction = format(value, ",f").partition(".")
    return whole.replace(",", " ") + "," + fraction.rstrip("0").ljust(2,"0")


def paragraph_text(paragraph):
    return "".join(node.text or "" for node in paragraph.iter(W+"t"))


def substitute(paragraph, context):
    """Переменная может пересекать границы форматирования и проверки орфографии."""
    nodes = list(paragraph.iter(W+"t"))
    text = "".join(n.text or "" for n in nodes)
    matches = list(TOKEN.finditer(text))
    if not matches:
        return
    spans = []
    pos = 0
    for node in nodes:
        end = pos+len(node.text or "")
        spans.append((node,pos,end))
        pos = end
    for m in reversed(matches):
        name = m.group(1) or m.group(2)
        if name not in context:
            raise BillingError(f"В шаблоне Word неизвестная переменная {name}.")
        for node, start, end in spans:
            if start >= m.end() or end <= m.start():
                continue
            original = node.text or ""
            insert = str(context[name]) if start <= m.start() < end else ""
            node.text = original[:max(0,m.start()-start)] + insert + original[m.end()-start:]
            if node.text and node.text.strip() != node.text:
                node.set("{http://www.w3.org/XML/1998/namespace}space","preserve")


ROW_SUFFIXES = {"index", "title", "count", "units", "rate", "net", "gross", "sent"}
ROW_TOKEN = re.compile(r"^(.+)_row_([a-z]+)$")


def tokens_of(node):
    return {m.group(1) or m.group(2) for p in node.iter(W+"p")
            for m in TOKEN.finditer(paragraph_text(p))}


def _merges(row):
    """Ключ объединения = начальный столбец сетки и ширина ячейки."""
    offset = 0
    before = row.find(f"{W}trPr/{W}gridBefore")
    if before is not None:
        offset = int(before.get(W+"val"))
    for cell in row.findall(W+"tc"):
        span = cell.find(f"{W}tcPr/{W}gridSpan")
        width = int(span.get(W+"val")) if span is not None else 1
        merge = cell.find(f"{W}tcPr/{W}vMerge")
        if merge is not None:
            yield (offset,width), merge, cell
        offset += width


def _block_layout(rows, prefix):
    """Проверка прототипа строк без копирования и подстановки значений."""
    for row in rows:
        if any(True for tag in ("bookmarkStart", "bookmarkEnd", "drawing", "tbl")
               for _ in row.iter(W+tag)):
            raise BillingError(f"Прототип {prefix} содержит закладку, рисунок или вложенную таблицу.")
    next_row = rows[-1].getnext()
    following = {key:(merge,cell) for key,merge,cell in _merges(next_row)
                 if merge.get(W+"val","continue")=="continue"} if next_row is not None and next_row.tag==W+"tr" else {}
    starts = {}
    for i,row in enumerate(rows):
        for key,merge,cell in _merges(row):
            if merge.get(W+"val","continue")=="restart":
                starts[key] = (i,cell)
    tail = {key for key,_,_ in _merges(rows[-1])} & following.keys() & starts.keys()
    # Сквозное объединение (например, номер раздела) должно оставаться одним.
    for key in tail:
        if tokens_of(starts[key][1]):
            raise BillingError(f"Прототип {prefix}: динамическое поле в сквозном вертикальном объединении.")
    return starts, following, tail


def _repeat_block(rows, prefix, records, context):
    """Копируем непрерывный блок строк, сохраняя внутренние и сквозные vMerge."""
    starts, following, tail = _block_layout(rows, prefix)
    if not records:
        # Если удалился первый ряд сквозного объединения, переносим его статическую
        # подпись на следующую строку. Следующий блок может тоже оказаться пустым.
        for key in tail:
            merge,cell = following[key]
            merge.set(W+"val","restart")
            for p in cell.findall(W+"p"):
                cell.remove(p)
            for p in starts[key][1].findall(W+"p"):
                cell.append(deepcopy(p))
    for index,line in enumerate(records):
        for i,row in enumerate(rows):
            clone = deepcopy(row)
            for key,merge,cell in _merges(clone):
                if index and key in tail and starts[key][0] == i:
                    merge.set(W+"val","continue")
                    for node in cell.iter(W+"t"):
                        node.text = ""
            for p in clone.iter(W+"p"):
                for name in ("paraId", "textId"):
                    p.attrib.pop(W14+name,None)
                substitute(p,context | line)
            rows[0].addprevious(clone)
    for row in rows:
        row.getparent().remove(row)


def _row_blocks(root, groups):
    seen = set()
    for table in list(root.iter(W+"tbl")):
        blocks = []
        for row in table.findall(W+"tr"):
            names = {m.groups() for t in tokens_of(row) if (m := ROW_TOKEN.fullmatch(t))}
            if not names:
                continue
            prefixes = {prefix for prefix, _ in names}
            if len(prefixes) != 1:
                raise BillingError("Строка-прототип Word должна относиться к одной услуге или группе.")
            prefix = next(iter(prefixes))
            if prefix not in groups or any(suffix not in ROW_SUFFIXES for _,suffix in names):
                raise BillingError(f"Неизвестный динамический блок Word: {prefix}.")
            if blocks and blocks[-1][0] == prefix and blocks[-1][1][-1].getnext() is row:
                blocks[-1][1].append(row)
            else:
                if prefix in seen:
                    raise BillingError(f"В шаблоне Word несмежные прототипы для {prefix}.")
                seen.add(prefix)
                blocks.append((prefix,[row]))
        yield from blocks


def _validate_part(root, context, groups):
    prototypes = set()
    for prefix, rows in _row_blocks(root, groups):
        _block_layout(rows, prefix)
        for row in rows:
            prototypes.update(row.iter(W+"p"))
    for paragraph in root.iter(W+"p"):
        text = paragraph_text(paragraph)
        for match in TOKEN.finditer(text):
            name = match.group(1) or match.group(2)
            if name in context or (paragraph in prototypes and ROW_TOKEN.fullmatch(name)):
                continue
            raise BillingError(f"В шаблоне Word неизвестная переменная {name}.")
        rest = TOKEN.sub("", text)
        if "{{" in rest or "${" in rest:
            raise BillingError("В шаблоне Word есть незаполненная переменная.")


def render_part(root, context, groups):
    """Повторяем отдельную строку или непрерывный блок строк одной таблицы."""
    if isinstance(groups, list):  # совместимость со старым рендерером ВВЛ
        groups = {"vvl": groups}
    for prefix, rows in _row_blocks(root, groups):
        _repeat_block(rows, prefix, groups[prefix], context)
    for p in root.iter(W+"p"):
        substitute(p,context)
        if "{{" in paragraph_text(p) or "${" in paragraph_text(p):
            raise BillingError("В шаблоне Word есть незаполненная переменная.")


def template_path(code, demo):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", code):
        raise BillingError("Некорректный код клиента для шаблона Word.")
    folder = ROOT/"templates"/("demo" if demo else "clients")
    path = folder/code/"invoice.docx"
    if not path.is_file():
        raise BillingError(f"{code} — нет собственного шаблона Word в templates/{folder.name}/{code}/invoice.docx.")
    return path


def render_fields(bill, params):
    data = act_data(bill,params)
    end = params["end"]
    total = number(bill["total"]).split(",")
    vat = format(params["vat_percent"],"f")
    if "." in vat:
        vat = vat.rstrip("0").rstrip(".")
    context = dict(appendix_only="",
        period_start=params["start"].strftime("%d.%m.%Y"),
        period_end=end.strftime("%d.%m.%Y"), act_date=end.strftime("%d.%m.%Y"),
        act_date_long=f"«{end.day:02d}» {MONTHS[end.month-1]} {end.year} г.",
        total_rub=total[0], total_kop=total[1], vat_percent=vat.replace(".",","),
        total_amount=number(bill["net"]), total_amount_nds=number(bill["total"]),
        total_amount_words=amount_words(bill["total"]),
        vat_amount=number(bill["vat"]), vvl_amount_nds=number(data["vvl_gross"]),
        vvl_source_count=number(sum(row["count"] or 0 for row in data["vvl"]),0),
        vvl_amount=number(sum((row["net"] for row in data["vvl"]), ZERO)),
        mvl_source_count=number(data["symbols"],0), mvl_message_count=number(data["sent"],0),
        summ_nds=number(data["mvl_gross"]))
    for key, tag in [("symbols","mvl_amount"),("address","abonent_paid"),
                     ("connection","mq_paid"),("support","support_amount")]:
        context[tag] = number(data["totals"][key]["net"])
        context[tag+"_nds"] = number(data["totals"][key]["gross"])
    def textnum(value, digits=2):
        return number(value, digits) if value is not None else "—"

    groups = {}
    def add_group(prefix, lines):
        groups[prefix] = []
        for i, row in enumerate(lines,1):
            values = dict(index=i, title=row["title"], count=textnum(row["count"],0),
                          units=textnum(row["units"],0), rate=rate_number(row["rate"]),
                          net=number(row["net"]), gross=number(row["gross"]),
                          sent=textnum(row["sent"],0))
            groups[prefix].append({f"{prefix}_row_{key}": value for key,value in values.items()})
        context[f"{prefix}_amount"] = number(sum((r["net"] for r in lines), ZERO))
        context[f"{prefix}_amount_nds"] = number(sum((r["gross"] for r in lines), ZERO))

    for kind, lines in data["groups"].items():
        add_group("mvl" if kind == "symbols" else kind, lines)
    for code, lines in data["services"].items():
        prefix = service_prefix(code)
        if prefix in groups:
            raise BillingError(f"Неоднозначный код услуги для Word: {code}.")
        add_group(prefix, lines)
    return context, groups


def service_prefix(code):
    return "service_" + re.sub(r"[^a-zA-Z0-9_]", "_", code).lower()


def fields(bill, params):
    """Старый интерфейс для тестов/потребителей ВВЛ."""
    context, groups = render_fields(bill, params)
    return context, groups["vvl"]


def check_template(root, bill, groups):
    tokens = tokens_of(root)
    if not tokens:
        raise BillingError("В файле Word нет полей шаблона. Разметьте исходный пример перед формированием акта.")
    needed = {"period_end"} if "appendix_only" in tokens else {"period_start","period_end","total_rub","total_kop","vat_percent"}
    # Проверяем, что сумма каждой начисленной услуги представлена ровно одним
    # динамическим блоком или существующим фиксированным разделом.
    legacy = {
        "vvl": {"vvl_row_count","vvl_row_net","vvl_row_gross","vvl_row_title","vvl_amount_nds"},
        "mvl": {"mvl_amount","mvl_amount_nds","mvl_source_count","mvl_message_count","summ_nds"},
        "address": {"abonent_paid","abonent_paid_nds","summ_nds"},
        "connection": {"mq_paid","mq_paid_nds","summ_nds"},
        "support": {"support_amount","support_amount_nds"},
    }
    dynamic = {m.group(1) for t in tokens if (m := ROW_TOKEN.fullmatch(t))}
    for prefix in dynamic:
        if prefix not in groups:
            raise BillingError(f"В шаблоне Word неизвестная группа {prefix}.")
        needed.update(f"{prefix}_row_{k}" for k in ("title", "net", "gross"))
    for s in bill["services"]:
        kind = s["act_section"] or s["kind"]
        group = {"symbols":"mvl","messages":"vvl"}.get(kind,kind)
        section, specific = group in dynamic, service_prefix(s["code"]) in dynamic
        if section and specific:
            raise BillingError(f"{s['code']} — начисление дублируется в двух таблицах Word.")
        if section or specific:
            prefix = group if section else service_prefix(s["code"])
            if s["volume"] is not None:
                needed.add(f"{prefix}_row_count")
            if kind == "symbols" and s["act_display"] == "tiers" and f"{prefix}_row_sent" in tokens:
                raise BillingError(f"{s['code']} — число сообщений МВЛ по тарифным ступеням неизвестно; задайте act_display=single или уберите поле _row_sent.")
        else:
            needed.update(legacy.get(group,set()))
    if needed - tokens:
        raise BillingError(f"{bill['client']['code']} — в шаблоне Word нет полей " +
                           ", ".join(sorted(needed - tokens)))


def read_template(code, demo):
    try:
        return template_path(code, demo).read_bytes()
    except OSError as exc:
        raise BillingError(f"Не удалось прочитать шаблон Word для {code}.") from exc


_TEXT_PART = re.compile(r"word/(document|header[0-9]+|footer[0-9]+|footnotes|endnotes)\.xml")


def template_document(bill, params, template, *, render=False, destination=None):
    """Проверяем разметку или заполняем её. Только для DOCX пишем архив целиком."""
    context, groups = render_fields(bill, params)
    document = None
    try:
        with ZipFile(BytesIO(template)) as src:
            if "word/document.xml" not in src.namelist():
                raise BillingError("В шаблоне отсутствует основная часть DOCX.")
            for part in src.infolist():
                is_text = _TEXT_PART.fullmatch(part.filename)
                if not is_text and destination is None:
                    continue
                content = src.read(part)
                if is_text:
                    root = ET.fromstring(content, ET.XMLParser(resolve_entities=False, no_network=True))
                    if part.filename == "word/document.xml":
                        document = root
                        check_template(root, bill, groups)
                    if not render:
                        _validate_part(root, context, groups)
                    elif any("{{" in paragraph_text(p) or "${" in paragraph_text(p) for p in root.iter(W+"p")):
                        render_part(root, context, groups)
                        if destination is not None:
                            content = ET.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True)
                if destination is not None:
                    destination.writestr(deepcopy(part), content)
    except (BadZipFile, ET.XMLSyntaxError, OSError, RuntimeError) as exc:
        raise BillingError(f"Не удалось прочитать шаблон Word для {bill['client']['code']}.") from exc
    return document


def word(bill, params, demo=False, *, template=None):
    if template is None:
        template = read_template(bill["client"]["code"], demo)
    output = BytesIO()
    with ZipFile(output, "w") as dst:
        template_document(bill, params, template, render=True, destination=dst)
    return output.getvalue()
