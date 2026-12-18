"""Reconstruct a labelled business workbook without source files or workbook blobs.

Preserve raw numbers, shared vs inline strings, blank cells, order and formats.
Do not fabricate page design, signatures, images or external formula results.
"""
from __future__ import annotations
from functools import lru_cache
import os
from pathlib import Path
from uuid import uuid4
from xml.sax.saxutils import escape,quoteattr
from zipfile import ZipFile,ZIP_DEFLATED

from openpyxl.utils.cell import get_column_letter
from .audit import file_digest,ReviewRequired
from .store import _independent,_check_source
from .storage import require_room,now,json_text

DOC='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG='http://schemas.openxmlformats.org/package/2006/relationships'
MAIN='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
TYPES='http://schemas.openxmlformats.org/package/2006/content-types'
OFFICE='application/vnd.openxmlformats-officedocument.spreadsheetml.'
COLUMN=lru_cache(maxsize=16384)(get_column_letter)


def _attrs(items):
    return ''.join(' '+k+'='+quoteattr(str(v)) for k,v in items.items())


def _text(value):
    return '<t xml:space="preserve">'+escape(value).replace('\r','&#13;')+'</t>'


def _write(book,z,cancel):
    rels=[]
    types=[]
    def member(name,typ,kind):
        types.append(f'<Override PartName="/xl/{name}" ContentType="{OFFICE}{typ}+xml"/>')
        rels.append(f'<Relationship Id="rId{len(rels)+1}" Type="{DOC}/{kind}" Target="{name}"/>')
        return 'xl/'+name
    z.writestr('_rels/.rels',f'<Relationships xmlns="{PKG}"><Relationship Id="rId1" '
               f'Type="{DOC}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    parts=[]
    strings={}
    for s in book.sheets:
        n=s['index']
        name=member(f'worksheets/sheet{n}.xml','worksheet','worksheet')
        parts.append(f'<sheet name={quoteattr(s["name"])} sheetId="{n}" state="{s["state"]}" r:id="rId{n}"/>')
        with z.open(name,'w',force_zip64=True) as file:
            def put(txt):
                file.write(txt.encode('utf-8'))
            put(f'<worksheet xmlns="{MAIN}">')
            if s['columns']:
                put('<cols>'+''.join('<col'+_attrs(c)+'/>' for c in s['columns'])+'</cols>')
            put('<sheetData>')
            for i,hidden,cells in book.rows(n,verify_projection=True,cancel=cancel):
                row=[f'<row r="{i}" hidden="{hidden}">']
                for col,kind,raw,style,fx in cells:
                    if fx:
                        raise ReviewRequired('含公式，保留原件，无法生成可独立使用的复原表')
                    row.append(f'<c r="{COLUMN(col)}{i}" t="{kind}" s="{style}">')
                    if raw is not None:
                        if kind=='inlineStr':
                            row.append('<is>'+_text(raw)+'</is>')
                        elif kind=='s':
                            row.append('<v>'+str(strings.setdefault(raw,len(strings)))+'</v>')
                        else:
                            row.append('<v>'+escape(raw).replace('\r','&#13;')+'</v>')
                    row.append('</c>')
                put(''.join(row)+'</row>')
            put('</sheetData>')
            if s['merges']:
                put(f'<mergeCells count="{len(s["merges"])}">'+''.join(
                    '<mergeCell ref='+quoteattr(k)+'/>' for k in s['merges'])+'</mergeCells>')
            put('</worksheet>')
    if strings:
        with z.open(member('sharedStrings.xml','sharedStrings','sharedStrings'),'w',force_zip64=True) as out:
            out.write(f'<sst xmlns="{MAIN}" uniqueCount="{len(strings)}">'.encode())
            for text in strings:
                out.write(('<si>'+_text(text)+'</si>').encode())
            out.write(b'</sst>')
    fmt,xf={},[]
    for n,mask in book.formats:
        if mask is not None:
            fmt[n]=mask
        xf.append(f'<xf numFmtId="{n}" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>')
    custom=''.join(f'<numFmt numFmtId="{n}" formatCode={quoteattr(v)}/>' for n,v in fmt.items())
    style=(f'<styleSheet xmlns="{MAIN}"><numFmts count="{len(fmt)}">{custom}</numFmts>'
           '<fonts count="1"><font><name val="Calibri"/><sz val="11"/></font></fonts>'
           '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
           '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           f'<cellXfs count="{len(xf)}">{"".join(xf)}</cellXfs>'
           '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    z.writestr(member('styles.xml','styles','styles'),style)
    z.writestr('xl/workbook.xml',f'<workbook xmlns="{MAIN}" xmlns:r="{DOC}"><workbookPr date1904="{int(book.epoch=="1904")}"/>'
               '<sheets>'+''.join(parts)+'</sheets></workbook>')
    z.writestr('xl/_rels/workbook.xml.rels',f'<Relationships xmlns="{PKG}">'+''.join(rels)+'</Relationships>')
    z.writestr('[Content_Types].xml',f'<Types xmlns="{TYPES}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
               '<Default Extension="xml" ContentType="application/xml"/>'
               f'<Override PartName="/xl/workbook.xml" ContentType="{OFFICE}sheet.main+xml"/>'+''.join(types)+'</Types>')


def publish(center,ref,access,folder,progress=lambda _:None,cancel=None,*,original=None):
    """A verified, separate file. Never overwrite a prior delivery."""
    folder=Path(folder).absolute()
    if not folder.is_dir() or folder.resolve()!=folder or folder.is_relative_to(center.root):
        raise ReviewRequired('请选独立的本机导出目录')
    event,d=center.inspect_ref(ref,access,'history')
    label='原件副本' if original else '业务复原表'
    name=label+'_'+event.day+'_'+ref['dataset'][:16]+'_'+uuid4().hex[:8]
    target=folder/(name+'.xlsx')
    note=folder/(name+'.json')
    temp=folder/(name+'.partial')
    require_room(target,event.size*3)
    if target.exists() or note.exists():
        raise ReviewRequired('目标已存在，请更换导出位置')
    if original:
        progress('核对原始回执及文件摘要')
        from .recovery import _copy
        if not Path(original).exists() and not Path(original).is_symlink():
            from .catalog import archived_file
            with archived_file(center,event,cancel) as (saved,_):
                if not saved:
                    raise ReviewRequired('原件缺失，不能以业务复原表替代凭据')
                _copy(_check_source(saved,event),temp,cancel)
        else:
            _copy(_check_source(original,event),temp,cancel)
        if file_digest(temp)!=event.source_sha:
            raise ReviewRequired('原件已变化，不发布副本')
    else:
        progress('按版本复原全部表和原始坐标')
        with center.open(ref,access) as book:
            if any(x!='存在合并区域' for x in book.structure['protected']):
                raise ReviewRequired('涉及复杂内容，须保留原件。当前仅可查看库内值')
            with ZipFile(temp,'x',compression=ZIP_DEFLATED,compresslevel=5) as z:
                _write(book,z,cancel)
            progress('独立逐格核对复原表')
            _independent(book,temp,cancel)
    h=file_digest(temp)
    result=dict(kind=label,dataset=d['id'],created=now(),business_day=event.day,
                observed=event.observed,source_sha=event.source_sha,sha256=h,name=target.name,
                description='原件副本，字节摘要已核对' if original else '仅复原业务内容。原件签章、版式和文件摘要不可替代。')
    with note.open('xb') as f:
        f.write(json_text(result).encode('utf8'))
        f.flush()
        os.fsync(f.fileno())
    temp.rename(target)
    return result
