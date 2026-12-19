"""Read fields from one signed catalog. Never synthesize an original attachment.

Callers needing native bytes must keep using source_archive.read. The secondary
path below exposes only rows from the exact adopted version and only to a
history-enabled scope. It never follows source_path or consults today's master.
"""
from __future__ import annotations

from contextlib import contextmanager
import io
from pathlib import Path

from .audit import ReviewRequired
from .catalog_proof import check_projection
from .identity import Access
from .store import Center
from .workbook import values


def root_of(db):
    path=next((row[2] for row in db.execute('PRAGMA database_list') if row[1]=='main'),None)
    if not path:
        raise ReviewRequired('无法确定签发资料所属的业务库')
    return Path(path).parent


def _formulas(rows):
    """The reference table historically shows formulas, not cached results."""
    for n,hidden,cells in rows:
        row=[]
        for c in cells:
            if c[4] is not None:
                text,attrs=c[4]
                if attrs or not text:
                    raise ReviewRequired('公式需原件复核，请使用资料详情核对原行')
                c=[c[0],'str','='+text,c[3],None]
            row.append(c)
        yield n,hidden,row


@contextmanager
def fields(root,catalog,warehouse,retained,cancel=None,*,formulas=False):
    sheet=catalog.get('sheet')
    if retained:
        import openpyxl
        book=openpyxl.load_workbook(io.BytesIO(retained[1]),read_only=True,
                                    data_only=not formulas,keep_links=False)
        try:
            if sheet not in book.sheetnames:
                raise ReviewRequired('当时仓资料工作表不一致')
            ws=book[sheet]
            ws.reset_dimensions()
            yield ws.iter_rows(values_only=True)
        finally:
            book.close()
        return
    choice=catalog.get('operating')
    if not choice or choice.get('mode')!='active':
        yield None
        return
    ref=choice['ref']
    access=Access(**ref['access'])
    if (access.platform!='jst' or access.scope!=warehouse or warehouse!=catalog.get('warehouse')
            or ref['source_sha']!=catalog.get('source_sha256')):
        raise ReviewRequired('签发依据与本仓、来源或原始摘要不一致')
    center=Center(root)
    if 'history' not in center.features(access):
        yield None
        return
    if 'items' in catalog:
        check_projection(center,ref,catalog)
    with center.open(ref,access,'history') as book:
        book.verify(cancel)
        n=next(m['sheet'] for m in book.structure['maps'] if m['active'])
        if book.sheets[n-1]['name']!=sheet:
            raise ReviewRequired('当时仓资料工作表不一致')
        rows=book.rows(n,cancel=cancel)
        yield values(_formulas(rows) if formulas else rows,book.formats,book.epoch)
