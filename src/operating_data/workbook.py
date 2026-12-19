"""Stream native automated XLSX records. Numbers never pass through float here.

Wire v1: [physical_row, hidden_0_1, [[column, OOXML_type, raw, style, formula], ...]]
The absence of a cell, a present blank and an empty string are distinct. The
stored business layer uses no workbook bytes or serialized Python objects.
"""
from __future__ import annotations

from collections import deque
from functools import lru_cache
import posixpath
import re
from xml.parsers import expat
from zipfile import ZipFile

from .audit import ReviewRequired


CODEC = 'ooxml-text-v1'
PARSER = '1.0'
MAX_TEXT = 1024*1024
TYPES = frozenset(('s','inlineStr','n','b','d','str','e'))
ADDRESS = re.compile(r"([A-Z]{1,3})([1-9]\d{0,6})$")
NUMERIC = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$")


def _leading_columns():
    alphabet='ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    return ('',*alphabet,*(p+q for p in alphabet for q in alphabet))


_LABELS=_leading_columns()


def _yes(v):
    return v in ('true','1','True')


def _blocked(*_):
    raise ReviewRequired("工作簿含不支持的外部声明，须保留原件")


def _stream(z, name, start, end=None, chars=None):
    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.StartDoctypeDeclHandler = _blocked
    parser.ExternalEntityRefHandler = _blocked
    depth = 0
    def enter(tag, attrs):
        nonlocal depth
        depth += 1
        if depth>128:
            _blocked()
        start(tag if ':' not in tag else tag.rsplit(':',1)[-1],attrs)
    def leave(tag):
        nonlocal depth
        if end:
            end(tag if ':' not in tag else tag.rsplit(':',1)[-1])
        depth -= 1
    parser.StartElementHandler = enter
    parser.EndElementHandler = leave
    with z.open(name) as source:
        while data := source.read(256*1024):
            parser.Parse(data,False)
            yield None
    parser.Parse(b'',True)
    yield None


def _parse(*args):
    for _ in _stream(*args):
        pass


@lru_cache(maxsize=16384)
def _column(label):
    pos = 0
    for char in label:
        pos = pos*26+ord(char)-64
    return pos


class Workbook:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.zip = ZipFile(self.path)
        try:
            self._workbook()
            return self
        except BaseException:
            self.zip.close()
            raise

    def __exit__(self,*exc):
        self.zip.close()

    def _workbook(self):
        z = self.zip
        files = z.infolist()
        parts = {s.filename for s in files}
        if (len(parts)!=len(files) or len(files)>100000 or sum(t.file_size for t in files)>16*1024**3
                or any(s.flag_bits & 1 for s in files)):
            raise ReviewRequired("文件包重复、加密或超出解析上限")
        self.evidence = set()
        self.issues = []
        if any(k.startswith(('xl/externalLinks/','xl/vba','xl/embeddings/','xl/drawings/',
                             'xl/media/','_xmlsignatures/','xl/macrosheets/','xl/activeX/')) for k in parts):
            self.evidence.add("外链、宏、图片或签章须保留原件")
        relations = {}
        self.sheets, self.members = [],[]
        self.epoch = '1900'
        def relation(tag,a):
            if tag=='Relationship':
                if a.get('TargetMode')=='External':
                    self.evidence.add('外部引用')
                    return
                if a['Id'] in relations:
                    raise ReviewRequired("工作簿关联项重复")
                relations[a['Id']]=(a['Target'],a['Type'].split('/')[-1])
        _parse(z,'xl/_rels/workbook.xml.rels',relation)
        def book(tag,a):
            if tag=='workbookPr' and _yes(a.get('date1904')):
                self.epoch = '1904'
            if tag=='sheet':
                path, kind = relations[a['r:id']]
                member = posixpath.normpath(posixpath.join('xl',path)).lstrip('/')
                state = a.get('state','visible')
                if (kind!='worksheet' or not member.startswith('xl/') or member not in parts
                        or member in self.members or state not in ('visible','hidden','veryHidden')
                        or any(s['name'].casefold()==a['name'].casefold() for s in self.sheets)):
                    raise ReviewRequired("工作表缺失、重名或不受支持，请保留原件")
                self.members.append(member)
                self.sheets.append(dict(index=len(self.members),name=a['name'],state=state,
                                        max_row=0,max_col=0,merges=[],columns=[]))
        _parse(z,'xl/workbook.xml',book)
        if not self.sheets:
            raise ReviewRequired('工作簿没有明细页')
        self.formats = []
        if 'xl/styles.xml' in parts:
            current, numbers, ids = False,{},[]
            def style(tag,a):
                nonlocal current
                if tag=='cellXfs':
                    current=True
                elif tag=='numFmt':
                    numbers[int(a['numFmtId'])]=a['formatCode']
                elif tag=='xf' and current:
                    ids.append(int(a.get('numFmtId','0')))
            def end(tag):
                nonlocal current
                if tag=='cellXfs':
                    current=False
            _parse(z,'xl/styles.xml',style,end)
            self.formats=[[i,numbers.get(i)] for i in ids]
        if not self.formats:
            self.formats=[[0,None]]
        self.shared = []
        if 'xl/sharedStrings.xml' in parts:
            fragments = []
            taking = False
            def first(tag,a):
                nonlocal taking
                if tag=='si':
                    fragments.clear()
                elif tag=='t':
                    taking=True
                elif tag=='rPh':
                    self.issue('共享文本含注音标记，请核实编码')
            def last(tag):
                nonlocal taking
                if tag=='t':
                    taking=False
                elif tag=='si':
                    s=''.join(fragments)
                    if len(s)>MAX_TEXT:
                        raise ReviewRequired('共享文本过长')
                    self.shared.append(s)
            def text(x):
                if taking:
                    fragments.append(x)
            _parse(z,'xl/sharedStrings.xml',first,last,text)

    def issue(self,reason):
        if len(self.issues)<20 and reason not in self.issues:
            self.issues.append(reason)

    def rows(self,n):
        info = self.sheets[n-1]
        ready = deque()
        number = last = hidden = 0
        row_suffix = ''
        cells = None
        cell = None
        key = None
        fragments = []
        inline = []
        def start(tag,a):
            nonlocal number,row_suffix,last,hidden,cells,cell,key
            if tag=='c':
                if cells is None or cell is not None:
                    raise ReviewRequired("工作表行结构不完整")
                addr = a.get('r')
                if addr and last+1<len(_LABELS) and addr==_LABELS[last+1]+row_suffix:
                    pos = last+1
                elif addr:
                    m = ADDRESS.fullmatch(addr)
                    if not m or int(m[2])!=number:
                        raise ReviewRequired(f'工作表 {n} 第 {number} 行单元格地址异常')
                    pos = _column(m[1])
                else:
                    pos = last+1
                kind = a.get('t','n')
                index = int(a['s']) if 's' in a else 0
                if not last<pos<=16384 or not 0<=index<len(self.formats) or kind not in TYPES:
                    raise ReviewRequired(f'工作表 {n} 行 {number} 列 {pos} 重复、越界或类型异常')
                last = pos
                cell = [pos,kind,None,index,None]
                inline.clear()
            elif tag=='row':
                number = int(a.get('r',number+1))
                row_suffix = str(number)
                if cells is not None or not info['max_row']<number<=1048576:
                    raise ReviewRequired(f'工作表 {n} 物理行号不递增或越界')
                hidden = int(_yes(a.get('hidden')))
                last,cells = 0,[]
            elif cell is not None:
                if tag in ('v','t','f'):
                    if key is not None:
                        raise ReviewRequired('单元格嵌套异常')
                    key = tag
                    fragments.clear()
                    if tag=='f':
                        self.evidence.add('含公式，保留原件并核实缓存')
                        cell[4] = ['',dict(a)]
                elif tag=='is':
                    cell[2]=''
                elif tag=='rPh':
                    self.issue('内联注音需核对')
            elif tag=='mergeCell':
                info['merges'].append(a['ref'])
                self.evidence.add('存在合并区域')
            elif tag=='col':
                info['columns'].append(dict(a))
            elif tag in ('hyperlink','drawing','oleObject','legacyDrawing','picture'):
                self.evidence.add('存在链接、批注或嵌入对象')
        def end(tag):
            nonlocal cells,cell,key
            if tag=='c':
                if cell is None:
                    raise ReviewRequired("单元格结构异常")
                col,kind,value,style,formula=cell
                if kind=='inlineStr' and inline:
                    cell[2]=''.join(inline)
                elif kind=='s' and value is not None:
                    index=int(value)
                    if not 0<=index<len(self.shared):
                        raise ReviewRequired('无法解析共享文本')
                    cell[2]=self.shared[index]
                elif kind=='n' and value is not None and (len(value)>256 or not NUMERIC.fullmatch(value)):
                    raise ReviewRequired(f'表 {n} 第 {number} 行第 {col} 列数值不能精确解释')
                elif kind=='b' and value not in ('0','1',None):
                    self.issue(f'表 {n} 行 {number} 列 {col} 布尔值异常')
                if formula is not None:
                    if cell[2] is None or '[' in formula[0] or formula[1]:
                        self.issue(f'表 {n} 行 {number} 列 {col} 公式结果须核实')
                cells.append(cell)
                cell=None
            elif tag=='row':
                info['max_row']=number
                info['max_col']=max(info['max_col'],last)
                ready.append([number,hidden,cells])
                cells=None
            elif tag==key:
                val=''.join(fragments)
                if len(val)>MAX_TEXT:
                    raise ReviewRequired("原值过长，请核对文件格式")
                if tag=='t':
                    inline.append(val)
                elif tag=='v':
                    cell[2] = val if val or cell[1]=='str' else None
                else:
                    cell[4][0]=val
                key=None
        def text(x):
            if key is not None:
                fragments.append(x)
        for _ in _stream(self.zip,self.members[n-1],start,end,text):
            while ready:
                yield ready.popleft()


@lru_cache(maxsize=4096)
def _date_style(nf,custom):
    from openpyxl.styles.numbers import BUILTIN_FORMATS,is_date_format,is_timedelta_format
    mask=custom or BUILTIN_FORMATS.get(nf,'')
    return is_date_format(mask),is_timedelta_format(mask)


def business_cell(c, formats, epoch):
    """Apply the legacy openpyxl conversion only at the model boundary."""
    _,kind,raw,index,_ = c
    if raw is None:
        return None
    if kind=='n':
        val = float(raw) if '.' in raw or 'e' in raw.lower() else int(raw)
        date_style,duration=_date_style(*formats[index])
        if date_style:
            from openpyxl.utils.datetime import from_excel,MAC_EPOCH,WINDOWS_EPOCH
            try:
                return from_excel(val,MAC_EPOCH if epoch=='1904' else WINDOWS_EPOCH,timedelta=duration)
            except (ValueError,OverflowError):
                return '#VALUE!'
        return val
    if kind=='b':
        return bool(int(raw))
    if kind=='d':
        from openpyxl.utils.datetime import from_ISO8601
        return from_ISO8601(raw)
    if kind=='s':
        return raw.replace('x005F_','')
    return raw


def values(rows, formats, epoch):
    """Same shape as reset_dimensions().iter_rows(values_only=True)."""
    expected=1
    for n,hidden,cells in rows:
        while expected<n:
            yield ()
            expected+=1
        data=[None]*(cells[-1][0] if cells else 0)
        for c in cells:
            data[c[0]-1]=business_cell(c,formats,epoch)
        yield tuple(data)
        expected=n+1
