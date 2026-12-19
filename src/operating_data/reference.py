"""Independent OOXML reader for intake reconciliation.

Uses ElementTree over ZIP entries, with no call to the production parser,
business adapter or openpyxl value conversion. Never trusts dimension/@ref.
Coordinates and raw numeric text survive. Differences exclude cell values.
"""
from __future__ import annotations

from contextlib import closing
from itertools import zip_longest
from pathlib import PurePosixPath
import posixpath
import re
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from .audit import ReviewRequired


S = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
V, F, C, T, ROW = (S+x for x in ('v','f','c','t','row'))
ADDR = re.compile(r'([A-Z]{1,3})([0-9]+)$')


def _columns():
    data = {}
    for i in range(1,16385):
        code,n = '',i
        while n:
            n,a = divmod(n-1,26)
            code = chr(65+a)+code
        data[code]=i
    return data


COLS = _columns()
INLINE = S+'is'


def _text(el):
    if el is None:
        return None
    if len(el)==1 and el[0].tag==T and not len(el[0]):
        return el[0].text or ''
    return ''.join(t.text or '' for t in el.iter(T))


def _truth(text):
    return text in ('1','true','True')


def _read_xml(z,name):
    with z.open(name) as src:
        return ET.parse(src).getroot()


class Reference:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        z = self.zip = ZipFile(self.path)
        try:
            self._setup(z)
            return self
        except BaseException:
            z.close()
            raise

    def __exit__(self, *exc):
        self.zip.close()

    def _setup(self,z):
        parts = set(z.namelist())
        if len(parts) != len(z.infolist()):
            raise ReviewRequired('原表文件包存在重名项')
        book = _read_xml(z,'xl/workbook.xml')
        props = book.find(S+'workbookPr')
        self.epoch = '1904' if props is not None and _truth(props.get('date1904')) else '1900'
        rels = _read_xml(z,'xl/_rels/workbook.xml.rels')
        rel = {r.get('Id'):r for r in rels if r.get('TargetMode') != 'External'}
        self.sheets = []
        self.parts = []
        for n, sheet in enumerate(book.find(S+'sheets'),1):
            link = rel[sheet.get(R+'id')]
            if not link.get('Type','').endswith('/worksheet'):
                raise ReviewRequired('需保留和核对非标准工作表')
            name = posixpath.normpath(posixpath.join('xl',link.get('Target'))).lstrip('/')
            if name not in parts or not name.startswith('xl/'):
                raise ReviewRequired('工作表结构不完整')
            self.parts.append(name)
            self.sheets.append(dict(index=n, name=sheet.get('name'), state=sheet.get('state','visible'),
                                    max_row=0, max_col=0, merges=[], columns=[]))
        self.shared = []
        if 'xl/sharedStrings.xml' in parts:
            with z.open('xl/sharedStrings.xml') as src:
                for _,el in ET.iterparse(src,events=('end',)):
                    if el.tag == S+'si':
                        self.shared.append(_text(el))
                        el.clear()
        self.formats = []
        if 'xl/styles.xml' in parts:
            style = _read_xml(z,'xl/styles.xml')
            custom = {int(el.get('numFmtId')):el.get('formatCode') for el in style.iter(S+'numFmt')}
            xfs = style.find(S+'cellXfs')
            if xfs is not None:
                for xf in xfs:
                    nf = int(xf.get('numFmtId', '0'))
                    self.formats.append([nf,custom.get(nf)])
        if not self.formats:
            self.formats = [[0,None]]

    def rows(self,sheet):
        """Yield a list for each physical row, including explicitly empty rows."""
        info = self.sheets[sheet-1]
        info.update(max_col=0,max_row=0,merges=[],columns=[])
        shared = self.shared
        with self.zip.open(self.parts[sheet-1]) as src:
            for _,row in ET.iterparse(src,events=('end',)):
                tag = row.tag
                if tag != ROW:
                    if tag == S+'mergeCell':
                        info['merges'].append(row.attrib['ref'])
                    elif tag == S+'col':
                        info['columns'].append(dict(row.attrib))
                    continue
                number = int(row.get('r',info['max_row']+1))
                if not info['max_row'] < number <= 1048576:
                    raise ReviewRequired(f'原表行号无效，表 {sheet} 行 {number}')
                cells = []
                last = 0
                for cell in row:
                    if cell.tag!=C:
                        continue
                    addr = cell.get('r')
                    if addr:
                        m = ADDR.fullmatch(addr)
                        if not m or int(m[2]) != number:
                            raise ReviewRequired(f'原表行列坐标无效，表 {sheet} 行 {number}')
                        col = COLS[m[1]]
                    else:
                        col = last+1
                    if not last < col <= 16384:
                        raise ReviewRequired(f'原表坐标重复或越界，表 {sheet} 行 {number} 列 {col}')
                    last = col
                    t = cell.get('t','n')
                    raw = cell.find(V)
                    v = None if raw is None else raw.text
                    if t == 'inlineStr':
                        v = _text(cell.find(INLINE))
                    elif t == 's' and v is not None:
                        idx = int(v)
                        if idx < 0 or idx >= len(shared):
                            raise ReviewRequired('原表共享文本索引异常')
                        v = shared[idx]
                    elif t == 'str' and raw is not None and v is None:
                        v = ''
                    fx = cell.find(F)
                    formula = [fx.text or '',dict(fx.attrib)] if fx is not None else None
                    style=cell.get('s')
                    cells.append([col,t,v,int(style) if style is not None else 0,formula])
                info['max_col'] = max(info['max_col'],last)
                info['max_row'] = number
                yield [number,int(_truth(row.get('hidden'))),cells]
                row.clear()


def _difference(sheet,row,column,reason):
    return dict(sheet=sheet,row=row,column=column,reason=reason)


def compare_rows(sheet, expected, actual, *, max_errors=100, observe=None):
    errors = []
    count = cells = 0
    for original,stored in zip_longest(expected,actual):
        row = (original or stored)[0]
        count += 1
        if observe is not None:
            observe(sheet,original,stored)
        if original is not None:
            cells += len(original[2])
        if original == stored:
            continue
        if original is None or stored is None or original[0] != stored[0]:
            errors.append(_difference(sheet,row,None,'多行、漏行或错行'))
        elif original[1] != stored[1]:
            errors.append(_difference(sheet,row,None,'行可见性不同'))
        else:
            for a,b in zip_longest(original[2],stored[2]):
                if a != b:
                    if a is None or b is None:
                        reason = '单元格缺失或多余'
                    else:
                        names = ('列坐标','类型','原值','格式索引','公式或参数')
                        reason = '、'.join(k for k,x,y in zip(names,a,b) if x!=y)+'不同'
                    errors.append(_difference(sheet,row,(a or b)[0],reason))
                    if len(errors)>=max_errors:
                        break
        if len(errors)>=max_errors:
            break
    return dict(rows=count,cells=cells,differences=errors)


def compare_files(path, other, *, observe=None):
    result = dict(rows=0,cells=0,differences=[])
    with Reference(path) as first, Reference(other) as second:
        if first.epoch != second.epoch or first.formats != second.formats:
            result['differences'].append(_difference(0,None,None,'日期系统或格式不同'))
        for n, (x,y) in enumerate(zip_longest(first.sheets,second.sheets),1):
            if x and y:
                part = compare_rows(n,first.rows(n),second.rows(n),observe=observe)
                result['rows'] += part['rows']
                result['cells'] += part['cells']
                result['differences'].extend(part['differences'])
            if x!=y:
                result['differences'].append(_difference(n,None,None,'表名、顺序、范围、合并或可见性不同'))
    return result
