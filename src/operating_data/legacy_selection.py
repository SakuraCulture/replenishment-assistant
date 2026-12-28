"""Recheck an old, already approved single-store version after a full preflight.

The transient index travels with this preparation only. It carries coordinates
and digests, never values. Every dispatched read authenticates the whole
payload, including all omitted duplicates and the typed index, in the same
read transaction that supplies the selected rows. Recovery without this
index uses the original full reader.
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
import json
from pathlib import Path

from runtime_support import checkpoint
from . import blocks, store_head
from .activity import record
from .audit import ReviewRequired, token
from .workbook import values


@dataclass(frozen=True)
class Selection:
    payload: str
    positions: tuple[int,...]
    binding: str
    rows: str


def _binding(request,head,payload,positions):
    ((path,sha,allowed,description),)=request.sources
    return token('legacy-positions-v1',request.root,request.store,path,sha,
                 sorted(allowed),json.loads(description),head,payload,positions)


def index(request,grouped,head,verified):
    """Only a strict, high-duplication, scalar result benefits from an index."""
    payload=verified.get('payload')
    if not payload or not head or len(head['skus'])>head['duplicates']:
        return None
    positions=tuple(r['row'] for r in grouped['selected'])
    if (not positions or len(positions)>10000 or positions[0]<2 or positions[-1]>100000
            or any(x>=y for x,y in zip(positions,positions[1:]))):
        return None
    try:
        proof=token(grouped['selected'])
    except (TypeError,ValueError,UnicodeError):
        # Date objects and other non-scalar cells stay on the original path.
        return None
    return Selection(payload,positions,_binding(request,head,payload,positions),proof)


def _selected(book,n,positions,cancel):
    """Only after verifying ALL blocks in this snapshot, decode the ones used."""
    required=(1,)+positions
    cursor=0
    for block,_ in book._parts(n,False,cancel):
        if cursor==len(required):
            break
        if block['last_row']<required[cursor]:
            continue
        rows=blocks.decode(block)
        end=bisect_left(required,block['last_row']+1,cursor)
        for row in rows:
            if cursor>=end:
                break
            if row[0]==required[cursor]:
                yield row
                cursor+=1
        if cursor!=end:
            raise ReviewRequired('经营版本的原始行号已改变，未采用')
    if cursor!=len(required):
        raise ReviewRequired('经营版本缺少原始行，未采用')


def replay(request,cancel):
    """Return an ordinary staged item, with the original physical coordinates."""
    import engine
    from file_intake import stage
    from .readers import _scope,check_ax_path
    scope=request.manual
    proof=request.selection
    if not scope or len(request.sources)!=1 or not isinstance(proof,Selection):
        raise ReviewRequired('本次门店核对范围不完整')
    ((path,sha,allowed,description),)=request.sources
    choice=json.loads(description)
    code=request.store
    head=scope['head']
    sf=engine.config()['sales_fields']
    if (scope['path']!=path or scope['choice']!=choice or choice['mode']!='active'
            or choice['use']!='daily' or allowed!={code} or head['mapping']!=token(sf)
            or proof.binding!=_binding(request,head,proof.payload,proof.positions)):
        raise ReviewRequired(code+' · 资料用途、门店、表头或预检索引已变化，请重新核对')
    center,ref,access,use,event=_scope(choice,Path(request.root),'ax',sha)
    check_ax_path(center,event,path)
    store_head.verify_scope(head,code,event.expected_rows)
    if access.scope!=code:
        raise ReviewRequired('门店与原采集记录不一致')
    with center.open(ref,access,use) as book:
        payload=(book.structure['payload_sha256_v1'] if book.sealed(cancel)
                 else blocks.payload_digest(book.db,book.seq,cancel))
        if payload!=proof.payload:
            raise ReviewRequired('本版完整内容或行索引与本次预检不同，请核对原月库')
        book.check_count()
        n=next(m['sheet'] for m in book.structure['maps'] if m['active'])
        sheet=book.sheets[n-1]['name']
        it=values(_selected(book,n,proof.positions,cancel),book.formats,book.epoch)
        header=next(it)
        fields=[sf[k] for k in ('store_code','sku','daily14','sales7','sales30','stock','inbound','stockout_days')]
        rows,info=engine.adapter.read_table(None,sheet,fields,_cells=(header,it))
        size=sum(b[7] for b in book.structure['blocks'])
    checkpoint(cancel)
    report=dict(path=path,rows=0,stores=0,error='')
    item=stage(0,path,report,sha,choice,sheet,{str(x).strip() for x in header if x is not None},
               rows,info,sf,code,{code:len(rows)},True)
    record('formal_read',root=request.root,ref=ref['dataset'],use=use,rows=len(rows),size=size)
    return item


def reconcile(request,grouped):
    """Reattach the full duplicate ledger only to an exact ordered match."""
    import engine
    code=request.store
    head=request.manual['head']
    report=grouped['files'][0]
    if (grouped['conflicts'] or grouped['duplicates'] or grouped['stores']!={code:head['name']}
            or token(grouped['selected'])!=request.selection.rows):
        raise ReviewRequired(code+' · 原行、商品或明细与预检不一致，未采用')
    report.update(store_head.report(head,report['path'],report['operating']))
    report['rows_by_store']={code:report['rows']}
    grouped['duplicates']=head['duplicates']
    if store_head.make(grouped,code,engine.config()['sales_fields'])!=head:
        raise ReviewRequired(code+' · 合并依据与门店预检不符，未采用')
    choice=report['operating']
    record('legacy_selection_read',root=request.root,ref=choice['ref']['dataset'],
           use=choice['use'],rows=len(grouped['selected']))
