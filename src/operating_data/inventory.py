"""Bind stock publications and allocation batches without changing allocation math."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import json

from . import bindings
from .audit import ReviewRequired,token
from .publication import Publication,verify_receipt
from .store import Center


def manifest(mark):
    return [[i.id,i.digest] for i,_ in mark.entries] if mark else []


def check_applied(path,row):
    data=json.loads(row['payload'])
    for key,digest in data.get('operating',[]):
        item=verify_receipt(path,key,deep=True)
        if (item.digest!=digest or item.job!='catalog:'+row['id'] or item.scope!=row['warehouse']
                or item.revision!=data['ack']['revision'] or len(item.refs)!=1 or
                item.refs[0]['event']!=token('jst',row['batch_id'],row['item_id']) or
                item.refs[0]['source_sha']!=row['source_sha']):
            raise ReviewRequired('仓资料已发布，原采用回执有冲突，不能重做')
    return data['ack']


@contextmanager
def adopting(path,ident,data,progress,cancel):
    """Reserve before locks. If the first COMMIT happened but the JSON
    replace or the second COMMIT did not, the intent stays recoverable.
    """
    choice=data.get('operating')
    if not choice:
        yield None
        return
    ref=choice['ref']
    wh=data['warehouse']
    if (ref['source_sha']!=data['source_sha256'] or ref['access']['platform']!='jst'
            or ref['access']['scope']!=wh):
        raise ReviewRequired('仓资料、用途或版本不符')
    mark=Publication(path,progress=progress,cancel=cancel)
    mark.reserve('catalog:'+ident,data['revision'],wh,data['source_sha256'],[choice],op=ident)
    yield mark
    mark.acknowledge()


def recover(path,row):
    pointers=json.loads(row['payload']).get('operating',[])
    if not pointers:
        return None
    if len(pointers)!=1:
        raise ReviewRequired('原仓采用回执数异常')
    ref,digest=pointers[0]
    center=Center(Path(path).parent)
    item=bindings.load(center,ref)
    if (item.digest!=digest or item.job!='catalog:'+row['id'] or item.scope!=row['warehouse']
            or len(item.refs)!=1 or item.refs[0]['event']!=token('jst',row['batch_id'],row['item_id'])
            or item.refs[0]['source_sha']!=row['source_sha']):
        raise ReviewRequired('原仓采用凭据不一致，未更改发布状态')
    mark=Publication(path)
    mark.center=center
    mark.entries.append((item,row['id']))
    return mark


def apply(db,ident,mark):
    row=db.execute('SELECT state,payload FROM catalog_sync_applies WHERE id=?',(ident,)).fetchone()
    if not row or json.loads(row[1]).get('operating',[])!=manifest(mark):
        raise ReviewRequired('仓资料原发布意图已变化，请核对原采用清单')
    if mark and row[0]!='APPLIED':
        mark.attach(db)


def _identity(stock,wh):
    catalog=stock['catalog']
    choice=catalog.get('operating')
    if not choice:
        return None
    ref=choice['ref']
    if (choice['use']!='allocation' or choice['mode']!='active' or stock['warehouse']!=wh
            or ref['access']['scope']!=wh or ref['access']['platform']!='jst'
            or ref['access']['purpose']!='allocation_baseline' or catalog['warehouse']!=wh
            or ref['source_sha']!=catalog['source_sha256']):
        raise ReviewRequired(wh+' 分配必须使用本次已验收的库存')
    return choice


def batch(path,header,stocks,progress,cancel):
    mark=Publication(path,progress=progress,cancel=cancel)
    for wh,b in stocks.items():
        choice=_identity(b,wh)
        if not choice:
            continue
        if not b.get('stock_apply_id') or b.get('batch_id')!=header['batch_id']:
            raise ReviewRequired(wh+' 缺少本轮独立库存刷新依据')
        mark.reserve('allocation:'+header['batch_id'],b['bid'],wh,header['preview_digest'],[choice])
    if mark.entries:
        header['operating']=manifest(mark)
    return mark


def verify_batch(path,spec,*,deep=True):
    data={}
    for key,digest in spec.get('operating',[]):
        i=verify_receipt(path,key,deep=deep)
        if (i.job!='allocation:'+spec['batch_id'] or i.digest!=digest
                or i.params_sha!=token(spec['preview_digest']) or i.scope in data
                or i.purpose!='allocation' or len(i.refs)!=1
                or i.revision!=spec['states'][i.scope][0]):
            raise ReviewRequired('原库存引用或分配批次摘要不符，请核实本批')
        data[i.scope]=i.refs[0]
    for wh,b in spec.get('stocks',{}).items():
        value=_identity(b,wh)
        if data.get(wh)!=(value or {}).get('ref'):
            raise ReviewRequired(wh+' 采用库存或回执缺失，不能另取最新库存')
    return data
