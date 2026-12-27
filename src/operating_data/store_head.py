"""Sealed preview of one unambiguous store. Never a replacement for the rows.

This optional index comes from the same vectors checked by the independent
reader. It contains no second copy of sales or stock. At dispatch the actual
source rows, duplicate destinations, store, headers and SKU order must agree.
"""
from __future__ import annotations

from copy import deepcopy
import json

from runtime_support import checkpoint
from .audit import token,stable_bytes,ReviewRequired

FEATURE='store_scope_v1'
PLACEHOLDER='@source'
NEEDS_SCAN=object()


def project(builder,event,sheet,cancel):
    """Conservative opt-in. The ordinary adapter handles harder cases."""
    from batch_service import group_sales
    from file_intake import stage
    import engine
    sf=engine.config()['sales_fields']
    required=[sf[k] for k in ('store_code','sku','daily14','sales7','sales30','stock','inbound','stockout_days')]
    checkpoint(cancel)
    try:
        values=[json.loads(b) for b in builder.index]
        data=(values[i] for i in builder.refs)
        header=next(data,())
        # Repeated unused columns (e.g. channel margins) are legal. The
        # adapter and staging step still reject repetitions of mapped fields.
        if not header or any(not isinstance(h,str) or not h for h in header):
            return None
        rows,info=engine.adapter.read_table(None,sheet,required,_cells=(header,data))
        if len(rows)!=event.expected_rows:
            return None
        report=dict(path=PLACEHOLDER,rows=0,stores=0,error='')
        access=dict(ref=dict(access=dict(scope=event.access.scope)),mode='active')
        item=stage(0,PLACEHOLDER,report,event.source_sha,access,sheet,set(info['headers']),
                   rows,info,sf,None,{},True)
        grouped=group_sales([item],{},True)
        checkpoint(cancel)
        return make(grouped,event.access.scope,sf)
    except (ValueError,TypeError,KeyError,OverflowError):
        return None


def _origin(merged,original,path):
    from .compare import _ranges_digest
    key='origins' if 'format' in merged else 'sources'
    for row in merged[key]:
        if row[1]!=original:
            raise ReviewRequired('重复行指向其他文件，请重新核对来源')
        row[1]=path
    if key=='origins':
        merged['sha256']=_ranges_digest(merged['count'],merged['origins'],merged['ranges'])


def make(grouped,code,sf):
    if (len(grouped['files'])!=1 or set(grouped['stores'])!={code}
            or grouped['conflicts'] or not grouped['selected']):
        return None
    ids=[]
    for item in grouped['selected']:
        values=item['values']
        sku=values.get(sf['sku'])
        if (not isinstance(sku,str) or not sku.strip() or len(sku)>256 or sku.startswith('=')
                or values.get(sf['store_code'])!=code):
            return None
        ids.append(sku)
    if len(set(ids))!=len(ids):
        return None
    report=grouped['files'][0]
    proof={k:deepcopy(report[k]) for k in ('rows','stores','verified_stores','merged') if k in report}
    if 'merged' in proof:
        _origin(proof['merged'],report['path'],PLACEHOLDER)
    first=token([(v['row'],v['sheet']) for v in grouped['selected']])
    summary=dict(store=code,name=grouped['stores'][code],headers=grouped['headers'],
                 report=proof,skus=ids,positions=first,duplicates=grouped['duplicates'],mapping=token(sf))
    if len(stable_bytes(summary))<=2<<20:
        return summary
    return None


def report(head,path,choice):
    value=dict(deepcopy(head['report']),path=path,error='',operating=deepcopy(choice))
    if 'merged' in value:
        _origin(value['merged'],PLACEHOLDER,path)
    return value


def allocation_rows(center,ref,access,use,event):
    """A size hint for one store. Never use this to accept a source or drop rows.

    Reader validates the structure against the adopted dataset. The worker
    verifies the streams and checks the actual grouped count before expanding.
    An old/unavailable index has no right to reduce the raw reservation.
    """
    import engine
    import sqlite3
    try:
        with center.open(ref,access,use) as book:
            if not book.structure.get('payload_sha256_v1'):
                return None
            head=book.structure.get(FEATURE)
            if (not head or head['store']!=access.scope or head['mapping']!=token(engine.config()['sales_fields'])
                    or head['report']['stores']!=1 or head['report']['rows']!=event.expected_rows
                    or not isinstance(head['skus'],list) or type(head['duplicates']) is not int):
                return None
            count=len(head['skus'])
            if (0<count<event.expected_rows and count+head['duplicates']==event.expected_rows
                    and len(set(head['skus']))==count):
                return count
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        # A failed sizing hint does not authorize any fallback to another
        # file. The full reader still enforces the original version.
        return None


def checked(center,ref,access,use,event,cancel):
    """No version, no preview. Older or non-scalar files use full validation."""
    import engine
    with center.open(ref,access,use) as book:
        if FEATURE not in book.structure:
            # Absence is not a successful check. A full read of this same
            # version is required before its item set can be used.
            return NEEDS_SCAN
        head=book.structure.get(FEATURE)
        if not head or head.get('mapping')!=token(engine.config()['sales_fields']):
            return None
        if not book.sealed(cancel):
            return None
        book.check_count()
        return verify_scope(head,access.scope,event.expected_rows)


def verify_scope(head,code,rows):
    if (head['store']!=code or head['report']['rows']!=rows or head['report']['stores']!=1
            or set(head['report']['verified_stores'])!={code}
            or head['report']['verified_stores'][code]['rows']!=rows
            or not head['skus'] or len(head['skus'])+head['duplicates']!=rows):
        raise ReviewRequired('预检店品清单与冻结凭据不符，请沿原记录核查')
    return head
