"""Projection of warehouse-order rows. This module never acquires a platform client."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

from joined_filter import Field,Plan,Rule,Group,Outcome,pack,unpack
from joined_fields import cell_value
from order_keys import execution_reference
from runtime_support import checkpoint

SCOPES=('row','item','each')
ITEMS=(
    Field('item_sku','明细 · 商品编码','code'),Field('item_title','明细 · 商品名称'),
    Field('item_qty','明细 · 签发量','number'),Field('item_available','明细 · 签发时可用库存','number'),
    Field('item_out','明细 · 签发时缺货','flag'),Field('item_inbound','明细 · 签发时在途','number'),
    Field('item_must','明细 · 必卖','flag'),Field('item_price','明细 · 基本售价','money'),
    Field('item_class','明细 · 商品类目','enum'),Field('item_barcode','明细 · 条码','code'),
)
ITEM_KEYS={f.key for f in ITEMS}
COLUMNS=(
    ('day','业务日期','date'),('store','门店名称','text'),('shop','门店编码','code'),
    ('warehouse','供货仓','enum'),('number','补货单号','code'),('status','当前进度','enum'),
    ('revision','签发版本','number'),('signed_at','签发日期','date'),('online','聚水潭内部单号','code'),
    ('purchase','翱象采购单号','code'),('linked','已关联采购单','flag'),
    ('type','单据类型','enum'),('attention','异常待核','flag'),('recheck','需重新核对','flag'),
    ('generated','导入单','enum'),('locked','已锁定','flag'),('note','资料提示','text'),
    ('payment_state','付款状态','enum'),('purchase_state','采购状态','enum'),
    ('receipt_state','收货状态','text'),('next','下一步','text'),
    ('signed_value','签发货值','money'),('signed_qty','签发数量','number'),
    ('stage_value','阶段货值','money'),('return_qty','回传数量','number'),
    ('return_value','回传货值','money'),('return_rate','回传率 %','number'),
    ('return_delta','回传差额','money'),('return_skus','回传款次','number'),
    ('ops_qty','运营数量','number'),('ops_value','运营货值','money'),
    ('ops_rate','运营转化率 %','number'),('ops_version','运营版本','number'),
    ('ops_delta','修正差额','money'),('allocated','分配数量','number'),
    ('trade','原单金额','money'),('paid','实付金额','money'),('purchase_qty','采购数量','number'),
    ('receipt_qty','已入库数量','number'),('receipt_skus','实收款次','number'),
    ('receipt_value','平台入库金额','money'),('receipt_at','收货日期','date'),
    ('receipt_gap','最终少收数量','number'),('receipt_rate','收货进度 %','number'),
    ('receipt_remaining','待入库数量','number'),('receipt_sync','最近同步时间','date'),
)


def fields(view,definitions=()):
    from fulfillment_data import GROUPS
    headers={d[0]:i for i,d in enumerate(definitions)}
    choices={'warehouse':('山东仓','河北仓'),'type':('补货单','政策订单','新店开业','物料单'),
             'generated':('已生成','未生成'),'payment_state':('已核对','未留存','待核对','取消待重核','人工已重核')}
    stage=tuple(Field('group.'+k,t,'flag',aliases='进度 分组') for k,t in GROUPS.get(view,())
                if k not in ('preview','all'))
    return (*(Field(k,title,kind,column=headers.get(k),choices=choices.get(k,())) for k,title,kind in COLUMNS),*stage,*ITEMS)


def header_fact(head,view,plan,today):
    from fulfillment_data import display_group,facts,needs_recheck
    tr=head.get('platform_tracking') or {}
    ax=tr.get('ax_numbers') or ()
    if not ax and (old:=(head.get('purchase_history') or {}).get('order_id')): ax=[old]
    row=dict(day=head.get('day'),warehouse=head.get('warehouse'),store=head.get('name'),shop=head.get('store'),
        number=head.get('number'),revision=head.get('child_revision') or head.get('revision'),
        status=head.get('status'),note=head.get('note') or '',online=tr.get('jst_numbers'),purchase=ax or None,
        linked=tr.get('linked_purchase') if 'linked_purchase' in tr else None,locked=head.get('locked'),
        generated='已生成' if head.get('gid') else '未生成',signed_at=head.get('saved'),
        type={'material':'物料单','policy':'政策订单','opening':'新店开业'}.get(head.get('kind'),'补货单'))
    for key in plan.used:
        if key.startswith('group.'): row[key]=display_group(head,view,key[6:],today)
    if 'attention' in plan.used: row['attention']=display_group(head,view,'attention',today)
    if 'recheck' in plan.used: row['recheck']=needs_recheck(head,view)
    for key,stage,metric in (
        ('signed_qty','signed','quantity'),('signed_value','signed','value'),
        ('return_qty','return','quantity'),('return_value','return','value'),('return_skus','return','skus'),
        ('ops_qty','operations','quantity'),('ops_value','operations','value'),('ops_version','operations','version'),
        ('trade','jst_order','value'),('paid','payment','value'),('allocated','allocation','quantity'),
        ('purchase_qty','purchase','quantity'),('receipt_at','receipt','completed'),
        ('receipt_qty','receipt','quantity'),('receipt_value','receipt','value'),('receipt_skus','receipt','skus')):
        if key in plan.used:
            data=facts(head,stage)
            row[key]=None if metric=='value' and data.get('unpriced') else data.get(metric)
    import receipt_progress as rp
    if plan.used & rp.METRICS.keys() and (obs:=rp.view(head)):
        row.update({key:obs[field] for key,field in rp.METRICS.items() if key in plan.used})
    extra=plan.used-row.keys()-ITEM_KEYS
    if head.get('purchase_preview_ready') and 'status' in plan.used: extra.add('status')
    if extra:
        from fulfillment_layout import display_values
        shown=display_values(head,view)
        for key in extra: row[key]=cell_value(plan.fields[key],shown.get(key))
    return row


def item_facts(order,head,base,cancel):
    """Exactly the products of this signing revision, partitioned by the original warehouse."""
    from archive_orders import warehouse
    from normal_exports import groups
    from result_semantics import numeric,order_quantity
    data=order['payload']
    for lines in groups(data['result'],data.get('new_focus')).values():
        for row in lines:
            checkpoint(cancel)
            if warehouse(row)!=head['warehouse']: continue
            qty=row.get('K')
            yield dict(base,item_sku=row.get('E'),item_title=row.get('D'),item_price=row.get('V'),
                item_available=qty,item_inbound=row.get('L'),item_out=(qty<=0 if numeric(qty) else None),
                item_must=row.get('_must_sell'),item_class=row.get('_category'),item_qty=order_quantity(row),
                item_barcode=row.get('F'))


def match(path,rows,request,cancel,progress):
    """Recheck versioned identities before reading order contents. No cross-warehouse joins."""
    view=request.get('fulfillment_view') or request.get('stage_view')
    as_of=request.get('_joined_day')
    plan=Plan(fields(view),unpack(request['_joined_filter']),as_of=as_of,scopes=SCOPES)
    hits=[]; pending=[]; skipped={}
    def accept(head,ok):
        if ok is True:
            hits.append(head)
        else:
            key=head['oid'],head['warehouse']
            if ok is None:pending.append(key)
            skipped[key]='组合条件有资料待核' if ok is None else '不符合当前组合筛选'
    if not ITEM_KEYS.intersection(plan.used):
        for h in rows:
            checkpoint(cancel)
            accept(h,plan.test(header_fact(h,view,plan,as_of)))
    else:
        from history_read import repository
        from work_repository import read_connection
        import warehouse_execution as execution
        import purchases
        orders=OrderedDict()
        with closing(read_connection(path)) as db:
            db.execute('BEGIN')
            repo=repository(path)
            for i,h in enumerate(rows):
                checkpoint(cancel)
                purchases.validate_head(db,h)
                managed=execution.has_parent(db,h['oid'])
                key=(h['oid'],h['revision'],h.get('digest'),h['warehouse'] if managed else None)
                if key not in orders:
                    order=(execution.get_order(repo,h,view='export',db=db) if managed
                           else repo.get(h['day'],h['store'],h['revision'],view='export'))
                    if not order or any(order.get(k)!=h.get(k) for k in ('oid','revision','digest','day','store')):
                        raise ValueError('原签发依据已变，请先刷新仓单。')
                    orders[key]=order
                    if len(orders)>2: orders.popitem(last=False)
                base=header_fact(h,view,plan,as_of)
                pool=tuple(item_facts(orders[key],h,base,cancel))
                accept(h,plan.related(pool or (base,)))
                if i%10==0 or i+1==len(rows):
                    # History reader messages cross a process boundary and expect done / total.
                    progress({'text':'查原签发明细','done':i+1,'total':len(rows)})
    return hits,dict(total=len(rows),pending=pending),skipped


def bind(page,layout,definitions=None,detail=None):
    from joined_filter_ui import FilterBar,table_titles
    if definitions is None:
        cols={'业务日期':'day','门店':'store','仓':'warehouse','补货单号':'number','聚水潭内部订单号':'online',
              '翱象采购单号':'purchase','收货状态':'receipt_state','当前进度':'status','订单类型':'type','资料提示':'note'}
        definitions=[(cols.get(t),t,0) for t in table_titles(page.table)]
    bar=FilterBar('orders.'+(page.view or 'tracking'),fields(page.view,definitions),page,table=page.table,
                  scopes=SCOPES,pins=('warehouse','status','item_sku'),detail=detail,
                  scope_note='按原仓单去重 · 卡片统计原范围，核对仍按整单',deferred=True,compact=True)
    page.joined=bar
    bar.changed.connect(lambda:page.query(reuse=True))
    pos=layout.indexOf(page.table)
    if pos>=0: layout.insertWidget(pos,bar)
    else: layout.addWidget(bar)
    return bar


def complete(page,data):
    stats=data.get('joined_stats')
    page.joined.accept(Outcome(tuple(map(tuple,data.get('matched_keys',()))),tuple(map(tuple,stats['pending'])),
                               stats['total']) if stats else None)
