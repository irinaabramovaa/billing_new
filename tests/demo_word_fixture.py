"""Independent, code-generated OOXML fixtures for the public demo test suite.

These are deliberately plain synthetic forms, not copies of client documents.
Every invocation uses a fresh temporary Word-template root; it never consults
or overwrites templates in the checkout (or any working client's files).
"""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree as ET

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
NS = {'w': W[1:-1], 'r': R[1:-1]}
PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'
OFFICE = R[1:-1]
CT = 'http://schemas.openxmlformats.org/package/2006/content-types'
DOC_TYPES = 'application/vnd.openxmlformats-officedocument.wordprocessingml.'


def _p(parent, *texts):
    p = ET.SubElement(parent, W+'p')
    for text in texts:
        ET.SubElement(ET.SubElement(p, W+'r'), W+'t').text = text
    return p


def _table(parent, label, headers, rows, merge_column=None):
    _p(parent, label)
    table = ET.SubElement(parent, W+'tbl')
    grid = ET.SubElement(table, W+'tblGrid')
    for _ in headers:
        ET.SubElement(grid, W+'gridCol', {W+'w': '1200'})
    for i, values in enumerate((headers, *rows)):
        if len(values) != len(headers):
            raise ValueError('Synthetic row must match table grid')
        tr = ET.SubElement(table, W+'tr')
        for j, value in enumerate(values):
            cell = ET.SubElement(tr, W+'tc')
            if merge_column is not None and i > 0 and j == merge_column:
                prop = ET.SubElement(cell, W+'tcPr')
                ET.SubElement(prop, W+'vMerge', {W+'val': 'restart'} if i == 1 else {})
            _p(cell, *(value if isinstance(value, tuple) else (value,)))
    return table


def _field(prefix, suffix):
    return '{{'+prefix+'_row_'+suffix+'}}'


def _dynamic(parent, prefix, label, columns):
    _table(parent, label, tuple(title for _, title in columns),
           [tuple(_field(prefix, field) for field, _ in columns)])


def _relationships(records):
    root = ET.Element('{'+PKG+'}Relationships', nsmap={None: PKG})
    for rid, kind, target in records:
        ET.SubElement(root, '{'+PKG+'}Relationship',
                      Id=rid, Type=OFFICE+'/'+kind, Target=target)
    return root


def _xml(node):
    return ET.tostring(node, encoding='UTF-8', xml_declaration=True, standalone=True)


def _write_fixture(path, code):
    document = ET.Element(W+'document', nsmap=NS)
    body = ET.SubElement(document, W+'body')
    _p(body, 'СИНТЕТИЧЕСКАЯ ФОРМА ТЕСТА '+code)
    if code in ('A1', 'D4'):
        _p(body, 'Период {{period_start}} — {{period_end}}; НДС {{vat_percent}}%')
        _p(body, 'Итого: {{total_rub}} рублей {{total_kop}} копеек')
        _p(body, 'Всего {{total_amount_nds}}')
        _p(body, 'Прописью: ', '{{total_', 'amount_words}}')
        page = ET.SubElement(body, W+'p')
        ET.SubElement(ET.SubElement(page, W+'r'), W+'br', {W+'type': 'page'})
    else:
        _p(body, 'Тестовое приложение {{appendix_only}} {{period_end}}')

    columns = [('title','Услуга'), ('count','Объём'), ('units','Единиц')]
    if code == 'C3':
        columns.append(('rate','Цена'))
    columns += [('net','Без НДС'), ('gross','С НДС')]
    if code == 'D4':
        # Distinct service-code blocks, including one fixed service with no
        # fictitious message volume/package column.
        _dynamic(body, 'service_vvl', 'Тестовое ВВЛ', columns)
        _dynamic(body, 'service_bag', 'Тестовый багаж', columns)
        _dynamic(body, 'service_month', 'Тестовая месячная плата',
                 [('title','Услуга'), ('net','Без НДС'), ('gross','С НДС')])
    else:
        _dynamic(body, 'vvl', 'Тестовые сообщения', columns)
    _p(body, 'Сумма сообщений {{vvl_amount_nds}}')

    if code == 'C3':
        # One three-row prototype for two distinct symbol services. The title
        # spans each 3-row block vertically; per-service index is repeated.
        _table(body, 'Тестовые символы', ('Услуга','Номер/счётчик','Объём/сумма','С НДС'), [
            (_field('mvl','title'), _field('mvl','index'), _field('mvl','count'), ''),
            ('', 'Сообщений', _field('mvl','sent'), ''),
            ('', 'Сумма', _field('mvl','net'), _field('mvl','gross')),
        ], merge_column=0)
        _dynamic(body, 'address', 'Тестовые адреса',
                 [('title','Услуга'), ('net','Без НДС'), ('gross','С НДС')])
        _dynamic(body, 'connection', 'Тестовое подключение',
                 [('title','Услуга'), ('net','Без НДС'), ('gross','С НДС')])
        _p(body, 'Международные услуги {{summ_nds}}; поддержка {{support_amount_nds}}')
    else:
        _p(body, 'Всего {{total_amount_nds}}')

    # Include actual relationship-backed header/footer parts in every archive.
    section = ET.SubElement(body, W+'sectPr')
    ET.SubElement(section, W+'headerReference', {W+'type': 'default', R+'id': 'h1'})
    ET.SubElement(section, W+'footerReference', {W+'type': 'default', R+'id': 'f1'})
    header = ET.Element(W+'hdr', nsmap=NS)
    _p(header, 'Учебный заголовок {{period_end}}')
    footer = ET.Element(W+'ftr', nsmap=NS)
    _p(footer, 'Учебный итог {{total_amount_nds}}')
    types = ET.Element('{'+CT+'}Types', nsmap={None: CT})
    ET.SubElement(types, '{'+CT+'}Default', Extension='rels',
                  ContentType='application/vnd.openxmlformats-package.relationships+xml')
    ET.SubElement(types, '{'+CT+'}Default', Extension='xml', ContentType='application/xml')
    for part, kind in [('document','document.main'), ('header1','header'), ('footer1','footer')]:
        ET.SubElement(types, '{'+CT+'}Override', PartName='/word/'+part+'.xml',
                      ContentType=DOC_TYPES+kind+'+xml')
    parts = {
        '[Content_Types].xml': types,
        '_rels/.rels': _relationships([('d1','officeDocument','word/document.xml')]),
        'word/document.xml': document,
        'word/_rels/document.xml.rels': _relationships([('h1','header','header1.xml'), ('f1','footer','footer1.xml')]),
        'word/header1.xml': header,
        'word/footer1.xml': footer,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as archive:
        for name, element in parts.items():
            archive.writestr(name, _xml(element))


@contextmanager
def demo_word_fixtures():
    with TemporaryDirectory(prefix='billing-demo-word-') as tmp:
        root = Path(tmp)
        for code in ('A1', 'B2', 'C3', 'D4'):
            _write_fixture(root/'templates'/'demo'/code/'invoice.docx', code)
        with patch('billing.word.ROOT', root):
            yield root
