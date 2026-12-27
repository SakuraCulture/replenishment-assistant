"""Read current lifecycle facts without preparing or saving documents.

Callers own any supplied database connection and snapshot. Read proofs only
reuse an already decoded projection after authenticating the current row.
"""
import hashlib
from decimal import Decimal

import archive_orders as ao
import jst_order_store as jst_orders
import lifecycle_routes as flow
import lifecycle_rules as rules
import lifecycle_store as store
import merchant_feedback
import result_semantics as sem
import warehouse_execution as execution
import work_repository as wr
from lifecycle_store import decode, exists
from normal_orders import read_repository as repository
from order_keys import warehouse_revision as key

SCHEMA = rules.DOCUMENT_SCHEMA


def current(db, head, stage, version=None,*,as_of=None,_proofs=None,_verified=None,include_superseded=False):
    if not exists(db): return None
    row=store.version_row(db, head, stage, version, as_of=as_of)
    if (row and version is None and not as_of and not include_superseded
            and not store.version_is_current(db,head,stage,row[0])):
        return None
    if type(_verified) is dict and row:
        from lifecycle_read_proofs import reuse
        reused=reuse(head,stage,row,_verified.get(stage))
        if reused is not None:
            if _proofs is not None:_proofs[stage]=_verified[stage]
            return reused
    if stage == 'payment' and not as_of and version is None and not include_superseded:
        from preview_read_scope import payment
        document = payment(db, head, row, decode)
    else:
        document=decode(row)
    if document and stage=='payment' and not as_of:
        from payment_facts import project
        document=project(db,head,document)
    if stage==rules.JST_ORDER and document and not as_of:
        if document['payload']['reference']['gid']!=jst_orders.active(db,head):
            return None
    if _proofs is not None and document and not document.get('payment_projection'):
        from lifecycle_read_proofs import make
        proof=make(head,stage,row,document)
        if proof is not None:_proofs[stage]=proof
    return document


def _ready(document, tokens):
    if not document:
        return False
    payload=document['payload']
    from payment_facts import effective_pending
    return (payload.get('schema')!=SCHEMA
            or not effective_pending(document) and payload.get('basis',{}).get('dependencies')==tokens)


def upstream(db, head, stage, staged=None,*,receipt_payment_only=False,_proofs=None,_verified=None,
             confirmed_zeros=None):
    """Freeze every dependency; absence is also a token checked at commit."""
    if stage == 'receipt' and receipt_payment_only:
        from aoxiang_payment_preflight import payment_row_status, provided_rows
        payment = (staged or {}).get((*key(head),'payment')) or current(db,head,'payment')
        ready = bool(payment and not payment_row_status(payment)[0])
        return {'stage':'payment', 'dependencies':{'payment':rules.basis_token(payment)},
                'signed_digest':head['digest'], 'ready':ready, 'payment_only':True,
                'products':rules.positive(provided_rows(payment)) if ready else {}}
    if stage=='payment' and not staged:
        from lifecycle_read_proofs import payment_upstream
        _proofs, _verified = payment_upstream(db,head,_proofs,_verified)
    route=flow.stages(db,head,staged,including=stage)
    index=route.index(stage); tokens={}; previous=None; valid=True
    for s in route[:index]:
        doc=(staged or {}).get((*key(head),s)) or current(db,head,s,_proofs=_proofs,_verified=_verified)
        if doc is None and s=='return':
            legacy=legacy_return(db,head,head['products'])
            if legacy and legacy['complete']:
                doc={'version':legacy['version'],'digest':legacy['digest'],'payload':{'schema':1,'rows':[{'sku':k,'name':head['products'][k].get('name'),'base_quantity':str(v)} for k,v in legacy['values'].items()]}}
        if s=='payment' and stage=='receipt' and valid:
            if not _ready(doc,tokens) or not any(
                    r.get('base_quantity') is not None and Decimal(str(r['base_quantity']))>0
                    for r in doc['payload']['rows']):
                order=current(db,head,rules.JST_ORDER)
                if _ready(order,tokens):
                    doc,s=order,rules.JST_ORDER
        valid=valid and _ready(doc,tokens)
        tokens[s]=rules.basis_token(doc)
        previous=doc
    # A confirmed zero is a member of the return, not a stock request.
    # Keep products and the persisted dependency token positive-only. Neither
    # allocation nor an older unmodified document gets a different basis.
    if stage == 'operations' and previous and valid and confirmed_zeros is not None:
        confirmed_zeros.update(r['sku'] for r in previous['payload']['rows']
                               if r.get('base_quantity') is not None and Decimal(str(r['base_quantity'])) == 0)
    products=head['products'] if stage=='return' else rules.positive(previous['payload']['rows']) if previous and valid else {}
    return {'stage':next(reversed(tokens)) if tokens else 'signed', 'dependencies':tokens, 'signed_digest':head['digest'], 'ready':stage=='return' or valid, 'products':products}


def legacy_return(db, head, products,*,as_of=None):
    return legacy_return_record(merchant_feedback.current(db,head['oid'],head['revision'],as_of=as_of),products)


def legacy_return_record(old, products):
    if not old: return None
    values = old['payload'].get('values', {}); required = [s for s, p in products.items() if p['quantity'] > 0]
    supplied = {s: q for s, q in values.items() if s in products}
    complete = bool(supplied) and all(s in supplied for s in required)
    return {'version': old['version'], 'saved': old['saved'], 'complete': complete, 'values': supplied, 'legacy': True,'digest':hashlib.sha256(wr.dumps(supplied).encode()).hexdigest()}


def full_head(path,head,*,product_details=False):
    if 'products' in head and not product_details:
        return head
    if not product_details:
        from signed_product_index import lookup
        return {**head, **lookup(repository(path), head)}
    order=execution.get_order(repository(path),head,view='export')
    if order['digest']!=head['digest']:raise wr.Conflict('签发快照已变化')
    return {**head, **product_columns(order, head['warehouse'], True)}


def product_columns(order, warehouse, product_details):
    result=order['payload']['result']
    products, details = {}, {}
    from store_consumables import is_row as is_consumable
    consumables = []
    for rows in sem.signed_groups(result, order['payload'].get('new_focus')).values():
        for row in rows:
            if ao.warehouse(row) != warehouse:
                continue
            sku = row['E']
            if is_consumable(row):
                consumables.append(sku)
            products[sku] = dict(sku=sku, name=row.get('D'), quantity=sem.order_quantity(row),
                                 unit=row.get('G'), price=row.get('V'))
            if product_details:
                details[sku] = {'条码': row.get('F'), '必采状态': {True:'必采',False:'非必采'}.get(row.get('_must_sell')),
                                '单位': row.get('G'), '周销': row.get('I'), '月销': row.get('J'),
                                '可用库存': row.get('K'), '在途': row.get('L'), '签发时基本售价': row.get('V')}
    return {'products':products, **({'product_details': details} if product_details else {}),
            **({'store_consumable_skus': consumables} if consumables else {})}


def match_payment_rows(path, head, rows):
    if not any(r.get('adapter')=='paid_order' for r in rows):return
    identities={tuple(str(r['source_order'].get(k) or '') for k in ('内部订单号','线上订单号','店铺名称','买家账号','平台站点')) for r in rows if r.get('adapter')=='paid_order'}
    if len(identities)!=1:raise ValueError('付款文件含多个来源订单/店铺，请分别导入，不自动合并')
    order=execution.get_order(repository(path),head,view='export')
    if order['digest']!=head['digest']:raise wr.Conflict('签发快照已变化')
    for row in rows:
        if row.get('adapter')!='paid_order':continue
        original=row['sku']
        if original in head['products']:
            row['matching_basis']='商品编码精确匹配'
        else:row['matching_basis']='清单外商品，需确认'
